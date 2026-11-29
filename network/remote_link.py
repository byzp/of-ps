import hashlib
import socket
import threading
import logging
import time
import uuid
import os
import json
import random
import secrets
import struct
from config import Config
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from network.msg_id import MsgId
from network.game_session import GameSession, snappy
from network.secure_channel import SecureChannel
from proto.net_pb2 import (
    LinkNegotiate,
    LinkPacket,
    LinkMessage,
    SendActionNotice,
    SceneActionType,
    ServerSceneSyncDataNotice,
    ChatMsgNotice,
    PlayerSceneSyncDataNotice,
    PlayerInfo,
    PopEmojiNotice,
    ScenePlayer,
)
from server import lobby_state, link_identity, replicated_roster, shared_projection
from server.channel_identity import canonical_json
from utils import event_trace
from utils import metrics as metrics_registry
from server.scene_data import (
    get_session,
    up_action,
    up_scene_action,
    up_chat_msg,
    up_recorder,
    _session_list as session_list,
    lock_session,
    remove_recorder,
)

logger = logging.getLogger(__name__)

PACKET_NEGOTIATE = 0x01
PACKET_KCP = 0x02

HEARTBEAT_INTERVAL = 3.0
PEER_TIMEOUT = 9.0  # 须小于KCP层的10s死亡判定
NEGOTIATE_INTERVAL = 1.0
NEGOTIATE_MAX_TRIES = 5
RECONNECT_MIN = 5.0
RECONNECT_MAX = 60.0
SEEN_MSG_TTL = 60.0
MAX_QUEUED_MSGS = 256
MAX_QUEUED_BYTES = 1024 * 1024
MAX_SEEN_MSGS = 10000
MAX_LINK_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_SERVER_NAME_BYTES = 256

DISCONNECTED = 0
CONNECTING = 1
CONNECTED = 2

REMOTE_PLAYER_ID_BASE = Config.REMOTE_PLAYER_ID_BASE
REMOTE_PLAYER_ID_STRIDE = Config.REMOTE_PLAYER_ID_STRIDE


def is_remote_player_id(player_id):
    return int(player_id) >= REMOTE_PLAYER_ID_BASE


class _Link:
    """一个对端地址的连接状态机, 所有字段仅在持有 _lock 时读写"""

    __slots__ = (
        "addr",
        "state",
        "conv",
        "server_name",
        "last_seen",
        "queued",
        "queued_bytes",
        "next_try",
        "tries",
        "reconnect_delay",
        "ever_connected",
        "is_public",
        "peer_names",
        "subs",
        "subs_valid",
        "local_ephemeral",
        "remote_ephemeral",
        "pending_propose",
        "remote_node_id",
        "secure_send",
        "secure_receive",
    )

    def __init__(self, addr):
        self.addr = addr
        self.state = DISCONNECTED
        self.conv = 0
        self.server_name = ""
        self.last_seen = 0.0
        self.queued = []
        self.queued_bytes = 0
        self.next_try = 0.0
        self.tries = 0
        self.reconnect_delay = RECONNECT_MIN
        self.ever_connected = False
        self.is_public = False  # 对端声明其地址可被直连
        self.peer_names = set()  # 对端心跳上报的直连服务器名(用于二跳路由)
        self.subs = set()  # 对端订阅的场景 (scene_id<<32|channel_id)
        self.subs_valid = False  # 未收到订阅上报时按"全订阅"处理
        self.local_ephemeral = None
        self.remote_ephemeral = None
        self.pending_propose = None
        self.remote_node_id = ""
        self.secure_send = None
        self.secure_receive = None


# _lock 保护以下所有状态。
# 加锁纪律: 持有 _lock 期间禁止调用 _kcp 的任何方法、socket 收发、
_links = {}  # addr -> _Link
_conv_to_addr = {}  # conv -> addr (含握手中预留的conv)
_server_ids = {}  # server_name -> 玩家id偏移
_seen_msgs = {}  # msg.id -> time (广播去重)
_seen_nonces = {}  # negotiation nonce -> monotonic expiry
_remote_authority_epochs = {}  # origin -> 最近接受的位置代次
_remote_position_versions = {}  # (origin, epoch, source_player_id) -> version
_identity_private = None
_node_id = ""
_lock = threading.Lock()
_cache_dirty = False
_socket = None
_kcp = None
_stopped = threading.Event()
_lifecycle_lock = threading.Lock()
_listen_thread = None
_maintenance_thread = None
_name = Config.SERVER_NAME

try:
    KCP_IMPORT_FAILED = False
    from utils.kcp import KCPManager, get_conv, OVERHEAD
except Exception:
    KCP_IMPORT_FAILED = True


def _trans_id(server, pid):
    with _lock:
        if server not in _server_ids:
            index = len(_server_ids) + 1
            player_id = REMOTE_PLAYER_ID_BASE + index * REMOTE_PLAYER_ID_STRIDE + int(pid)
            if player_id > 0xFFFFFFFF:
                raise ValueError("remote player id space exhausted")
            _server_ids[server] = player_id - int(pid)
        player_id = _server_ids[server] + int(pid)
        if player_id > 0xFFFFFFFF:
            raise ValueError("remote player id space exhausted")
        return player_id


def _send_raw(data, addr):
    # UDP发送失败不能把异常抛给调用线程(心跳/监听/KCP更新线程)
    try:
        sock = _socket
        if not _stopped.is_set() and sock is not None:
            sock.sendto(data, addr)
    except OSError as e:
        logger.debug(f"sendto {addr} failed: {e}")


def _proposal_fingerprint(proposal, local_ephemeral_public):
    payload = link_identity.negotiation_payload(proposal)
    payload["local_ephemeral_public"] = local_ephemeral_public.hex()
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def _remember_pending_propose_locked(link, proposal, now):
    if link.local_ephemeral is None:
        return
    snapshot = LinkNegotiate()
    snapshot.CopyFrom(proposal)
    snapshot.signature = b""
    snapshot.reply_to_nonce = 0
    local_public = link.local_ephemeral.public_key().public_bytes_raw()
    link.pending_propose = {
        "proposal": snapshot,
        "local_ephemeral_public": local_public,
        "fingerprint": _proposal_fingerprint(snapshot, local_public),
        "expires_at": now + Config.LINK_NEGOTIATION_MAX_SKEW_SEC * 2,
    }


def _accept_matches_pending_locked(link, accept, peer_node_id, now):
    pending = link.pending_propose
    if pending is None or now >= pending["expires_at"]:
        return False
    proposal = pending["proposal"]
    local_public = pending["local_ephemeral_public"]
    if (
        link.state != CONNECTING
        or link.conv != proposal.conv
        or link.local_ephemeral is None
        or link.local_ephemeral.public_key().public_bytes_raw() != local_public
        or _node_id != proposal.node_id
        or _proposal_fingerprint(proposal, local_public) != pending["fingerprint"]
        or accept.reply_to_nonce != proposal.nonce
        or accept.conv != proposal.conv
    ):
        return False
    # A simultaneous peer PROPOSE may already have authenticated these values.
    if link.remote_node_id and peer_node_id != link.remote_node_id:
        return False
    if link.remote_ephemeral and accept.ephemeral_public != link.remote_ephemeral:
        return False
    expected_node = pending.get("peer_node_id")
    expected_ephemeral = pending.get("peer_ephemeral_public")
    if expected_node is not None and peer_node_id != expected_node:
        return False
    if expected_ephemeral is not None and accept.ephemeral_public != expected_ephemeral:
        return False
    return True


def _send_neg(addr, ntype, conv, reply_to_nonce=0):
    if _identity_private is None:
        raise RuntimeError("authenticated link identity is not initialized")
    addr = tuple(addr)
    with _lock:
        link = _links.get(addr)
        if link is None:
            link = _Link(addr)
            _links[addr] = link
        if link.local_ephemeral is None:
            link.local_ephemeral = X25519PrivateKey.generate()
        ephemeral_public = link.local_ephemeral.public_key().public_bytes_raw()
    neg = LinkNegotiate(
        type=ntype,
        conv=conv,
        server_name=_name,
        is_public=bool(Config.SELF_ADDR_IS_PUBLIC),
        node_id=_node_id,
        public_key=link_identity.public_key_bytes(_identity_private),
        channel_id=Config.LINK_CHANNEL_ID,
        nonce=secrets.randbits(63) or 1,
        issued_at_us=time.time_ns() // 1000,
        ephemeral_public=ephemeral_public,
        reply_to_nonce=reply_to_nonce,
    )
    link_identity.sign_negotiation(neg, _identity_private)
    if ntype == LinkNegotiate.PROPOSE:
        with _lock:
            current = _links.get(tuple(addr))
            if (
                current is link
                and current.state == CONNECTING
                and current.conv == conv
                and current.local_ephemeral is link.local_ephemeral
            ):
                _remember_pending_propose_locked(current, neg, time.monotonic())
    logger.debug("Sending link negotiation type=%s conv=%s to %s", ntype, conv, addr)
    _send_raw(struct.pack("!B", PACKET_NEGOTIATE) + neg.SerializeToString(), addr)


def _alloc_conv_locked():
    while True:
        conv = random.randint(1, 0x7FFFFFFF)
        if conv not in _conv_to_addr:
            return conv


def _release_conv_locked(link):
    old = link.conv
    if old and _conv_to_addr.get(old) == link.addr:
        del _conv_to_addr[old]
    link.conv = 0
    return old or None


def _begin_connect_locked(link, now, preferred_conv=None):
    """进入握手状态并预留conv, 返回应发送PROPOSE的conv"""
    _release_conv_locked(link)
    link.local_ephemeral = None
    link.remote_ephemeral = None
    link.pending_propose = None
    link.remote_node_id = ""
    link.secure_send = None
    link.secure_receive = None
    link.state = CONNECTING
    if preferred_conv is not None and not (
        1 <= int(preferred_conv) <= 0x7FFFFFFF
        and int(preferred_conv) not in _conv_to_addr
    ):
        preferred_conv = None
    link.conv = (
        int(preferred_conv)
        if preferred_conv is not None
        else _alloc_conv_locked()
    )
    _conv_to_addr[link.conv] = link.addr
    link.tries = 1
    link.next_try = now + NEGOTIATE_INTERVAL
    return link.conv


def _derive_secure_channels(link, conv):
    if (
        link.local_ephemeral is None
        or not link.remote_ephemeral
        or not link.remote_node_id
        or not _node_id
    ):
        raise link_identity.LinkIdentityError("missing authenticated key exchange")
    shared = link.local_ephemeral.exchange(
        X25519PublicKey.from_public_bytes(link.remote_ephemeral)
    )
    transcript = canonical_json(
        {
            "channel_id": Config.LINK_CHANNEL_ID,
            "conv": int(conv),
            "node_ids": sorted([_node_id, link.remote_node_id]),
            "ephemeral_public_keys": sorted(
                [
                    link.local_ephemeral.public_key().public_bytes_raw().hex(),
                    link.remote_ephemeral.hex(),
                ]
            ),
        }
    )
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=None,
        info=b"ofps-link-channel-v1\0" + transcript,
    ).derive(shared)
    if _node_id < link.remote_node_id:
        link.secure_send = SecureChannel(material[:32], material[32:])
        link.secure_receive = SecureChannel(material[:32], material[32:])
    else:
        link.secure_send = SecureChannel(material[32:], material[:32])
        link.secure_receive = SecureChannel(material[32:], material[:32])


def _establish_locked(link, conv, server_name, now, is_public):
    """置为已连接, 返回交给 _after_connected 在锁外执行的上下文"""
    global _cache_dirty
    _derive_secure_channels(link, conv)
    link.pending_propose = None
    prev_name = link.server_name if link.state == CONNECTED else ""
    old_conv = _release_conv_locked(link)
    link.state = CONNECTED
    link.conv = conv
    link.server_name = server_name
    link.last_seen = now
    link.tries = 0
    link.reconnect_delay = RECONNECT_MIN
    link.is_public = is_public
    # 每次建立连接都是新的会话, 路由/订阅信息等对方心跳重新上报
    link.peer_names = set()
    link.subs = set()
    link.subs_valid = False
    if not link.ever_connected:
        link.ever_connected = True
        _cache_dirty = True
    _conv_to_addr[conv] = link.addr
    queued, link.queued = link.queued, []
    link.queued_bytes = 0
    return (link.addr, conv, server_name, queued, old_conv, prev_name)


def _after_connected(ctx):
    addr, conv, server_name, queued, old_conv, prev_name = ctx
    with _lifecycle_lock:
        kcp = _kcp
        if _stopped.is_set():
            logger.debug("Connection established after link shutdown: %s", addr)
            return
        if kcp is None:
            logger.error("Connection established without KCP manager: %s", addr)
            return
        if old_conv and old_conv != conv:
            kcp.remove(old_conv)
        session = kcp.get_or_create(conv)
        for data in queued:
            session.send(_encrypt_packed(data, conv))
    if prev_name and not _stopped.is_set():
        # 已连接状态下对方提议了新conv => 对端重启过, 旧远程会话作废等待重新同步
        _drop_remote_sessions(prev_name)
    logger.info(f"Server connected: {server_name} at {addr}")
    if not _stopped.is_set():
        threading.Thread(
            target=_on_new_server, args=(server_name, addr), daemon=True
        ).start()


def _kcp_send(conv, data):
    with _lifecycle_lock:
        kcp = _kcp
        if _stopped.is_set() or kcp is None:
            return False
        return kcp.send(conv, data)


def _kcp_remove(conv):
    with _lifecycle_lock:
        kcp = _kcp
        if _stopped.is_set() or kcp is None:
            return False
        return kcp.remove(conv)


def _kcp_input(data):
    with _lifecycle_lock:
        kcp = _kcp
        if _stopped.is_set() or kcp is None:
            return None
        return kcp.input(data)


def _connect(addr, force=False):
    """确保与addr建立连接; 已在握手/已连接时为空操作, force=True忽略重连退避"""
    if _stopped.is_set():
        return
    addr = tuple(addr)
    if addr == tuple(Config.SELF_ADDR):
        return
    now = time.monotonic()
    with _lock:
        link = _links.get(addr)
        if link is None:
            link = _Link(addr)
            _links[addr] = link
        if link.state != DISCONNECTED:
            return
        if not force and now < link.next_try:
            return
        conv = _begin_connect_locked(link, now)
    _send_neg(addr, LinkNegotiate.PROPOSE, conv)


def _disconnect(addr, reason):
    now = time.monotonic()
    with _lock:
        link = _links.get(addr)
        if link is None or link.state == DISCONNECTED:
            return
        old_conv = _release_conv_locked(link)
        name = link.server_name
        link.state = DISCONNECTED
        link.local_ephemeral = None
        link.remote_ephemeral = None
        link.pending_propose = None
        link.remote_node_id = ""
        link.secure_send = None
        link.secure_receive = None
        link.queued.clear()
        link.queued_bytes = 0
        link.tries = 0
        link.next_try = now + link.reconnect_delay
        link.reconnect_delay = min(link.reconnect_delay * 2, RECONNECT_MAX)
    logger.warning(f"Server disconnected: {name or addr} ({reason})")
    if old_conv:
        _kcp_remove(old_conv)
    if name:
        _drop_remote_sessions(name)


def _remove_remote_session_locked(session):
    if session in session_list:
        session_list.remove(session)
    session.close()
    shared_projection.store.remove(session.player_id)
    remove_recorder(session.scene_id, session.channel_id, session.player_id)


def _drop_remote_sessions(name):
    with lock_session:
        for session in list(session_list):
            if getattr(session, "remote", False) and getattr(session, "server_name", "") == name:
                _remove_remote_session_locked(session)


def _prune_seen_nonces_locked(now):
    for nonce, expires_at in list(_seen_nonces.items()):
        if expires_at <= now:
            del _seen_nonces[nonce]


def _remember_seen_nonce_locked(nonce, now):
    expires_at = _seen_nonces.get(nonce)
    if expires_at is not None:
        if expires_at > now:
            return False
        del _seen_nonces[nonce]
    if len(_seen_nonces) >= MAX_SEEN_MSGS:
        _prune_seen_nonces_locked(now)
    if len(_seen_nonces) >= MAX_SEEN_MSGS:
        logger.warning("Link negotiation replay cache full; rejecting nonce %s", nonce)
        return False
    _seen_nonces[nonce] = now + Config.LINK_NEGOTIATION_MAX_SKEW_SEC * 2
    return True


def _on_negotiate(payload, addr):
    addr = tuple(addr)
    neg = LinkNegotiate()
    neg.ParseFromString(payload)
    logger.debug(
        "Received link negotiation type=%s conv=%s from %s",
        neg.type,
        neg.conv,
        addr,
    )
    if _stopped.is_set():
        return
    if not 1 <= neg.conv <= 0x7FFFFFFF or len(neg.server_name.encode("utf-8")) > MAX_SERVER_NAME_BYTES:
        return
    try:
        peer_node_id = link_identity.verify_negotiation(
            neg,
            Config.LINK_TRUSTED_NODE_IDS,
            Config.LINK_CHANNEL_ID,
            max_skew_us=int(Config.LINK_NEGOTIATION_MAX_SKEW_SEC * 1_000_000),
        )
    except link_identity.LinkIdentityError as error:
        logger.warning("Rejecting unauthenticated link negotiation from %s: %s", addr, error)
        from utils import metrics as metrics_registry

        metrics_registry.metrics.inc("ofps.link.auth_rejections_total")
        return
    now = time.monotonic()
    with _lock:
        if not _remember_seen_nonce_locked(neg.nonce, now):
            logger.warning("Rejecting duplicate or capacity-limited link negotiation from %s", addr)
            return

    if neg.type == LinkNegotiate.PROPOSE:
        reply = None
        established = None
        with _lock:
            other = _conv_to_addr.get(neg.conv)
            if other is not None and other != addr:
                # conv已被其他对端占用
                reply = (LinkNegotiate.CONFLICT, neg.conv)
            else:
                link = _links.get(addr)
                if link is None:
                    link = _Link(addr)
                    _links[addr] = link
                link.remote_ephemeral = neg.ephemeral_public
                link.remote_node_id = peer_node_id
                if link.state == CONNECTED and link.conv == neg.conv:
                    # 对方没收到ACCEPT重发了PROPOSE, 幂等应答；密钥变化则重新派生。
                    if link.remote_ephemeral != neg.ephemeral_public:
                        link.remote_ephemeral = neg.ephemeral_public
                        link.remote_node_id = peer_node_id
                        _derive_secure_channels(link, neg.conv)
                    reply = (LinkNegotiate.ACCEPT, neg.conv)
                elif link.state == CONNECTED:
                    # 已连接时只接受更大的conv；旧提案要求对端用当前conv重新握手。
                    if neg.conv > link.conv:
                        link.local_ephemeral = X25519PrivateKey.generate()
                        link.remote_ephemeral = neg.ephemeral_public
                        link.remote_node_id = peer_node_id
                        established = _establish_locked(
                            link, neg.conv, neg.server_name, now, neg.is_public
                        )
                        reply = (LinkNegotiate.ACCEPT, link.conv)
                    else:
                        reply = (LinkNegotiate.CONFLICT, link.conv)
                elif link.state == CONNECTING and neg.conv < link.conv:
                    # 双方同时PROPOSE: 统一采用较大的conv, 对方会接受我们的提议
                    if link.pending_propose is not None:
                        link.pending_propose["peer_node_id"] = peer_node_id
                        link.pending_propose["peer_ephemeral_public"] = neg.ephemeral_public
                elif link.state == CONNECTING and neg.conv == link.conv:
                    reply = (LinkNegotiate.CONFLICT, neg.conv)
                else:
                    # 未连接 / 同时PROPOSE中对方conv更大 / 对端重启换了conv
                    if link.local_ephemeral is None or link.state == CONNECTED:
                        link.local_ephemeral = X25519PrivateKey.generate()
                    established = _establish_locked(
                        link, neg.conv, neg.server_name, now, neg.is_public
                    )
                    reply = (LinkNegotiate.ACCEPT, neg.conv)
        if reply is not None:
            _send_neg(
                addr,
                reply[0],
                reply[1],
                reply_to_nonce=neg.nonce if reply[0] == LinkNegotiate.ACCEPT else 0,
            )
        if established is not None:
            _after_connected(established)

    elif neg.type == LinkNegotiate.ACCEPT:
        established = None
        with _lock:
            link = _links.get(addr)
            if link is not None and link.state == CONNECTING:
                other = _conv_to_addr.get(neg.conv)
                if (
                    other == addr
                    and _accept_matches_pending_locked(link, neg, peer_node_id, now)
                ):
                    link.remote_ephemeral = neg.ephemeral_public
                    link.remote_node_id = peer_node_id
                    logger.debug(
                        "Accepting link conv=%s mapped=%s addr=%s",
                        neg.conv,
                        other,
                        addr,
                    )
                    established = _establish_locked(
                        link, neg.conv, neg.server_name, now, neg.is_public
                    )
                else:
                    logger.warning(
                        "Rejecting link ACCEPT not bound to the pending PROPOSE from %s",
                        addr,
                    )
            elif link is not None:
                logger.debug(
                    "Ignoring link ACCEPT in state=%s conv=%s accepted=%s",
                    link.state,
                    link.conv,
                    neg.conv,
                )
        if established is not None:
            _after_connected(established)

    elif neg.type == LinkNegotiate.CONFLICT:
        conv = None
        with _lock:
            link = _links.get(addr)
            if link is not None and link.state == CONNECTING:
                conv = _begin_connect_locked(
                    link,
                    now,
                    preferred_conv=(
                        neg.conv
                        if link.conv and neg.conv > link.conv
                        else None
                    ),
                )
        if conv is not None:
            _send_neg(addr, LinkNegotiate.PROPOSE, conv)


def _output(conv):
    def fn(kcp_data):
        with _lock:
            addr = _conv_to_addr.get(conv)
        if addr:
            pkt = LinkPacket(conv=conv, kcp_data=kcp_data)
            _send_raw(struct.pack("!B", PACKET_KCP) + pkt.SerializeToString(), addr)

    return fn


def _pack(msg):
    if _identity_private is None:
        raise RuntimeError("link messages require an initialized identity")
    link_identity.sign_link_message(msg, _identity_private)
    data = msg.SerializeToString()
    if len(data) > MAX_LINK_MESSAGE_BYTES:
        raise ValueError("link message exceeds size limit")
    return bytes(snappy.compress_raw(data))


def _snappy_length(data):
    value = 0
    shift = 0
    for index, byte in enumerate(data[:5]):
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value
        shift += 7
    raise ValueError("invalid snappy length")


def _unpack(data):
    raw_len = _snappy_length(data)
    if raw_len > MAX_LINK_MESSAGE_BYTES:
        raise ValueError("link message exceeds size limit")
    raw = bytes(snappy.decompress_raw(data))
    if len(raw) != raw_len:
        raise ValueError("invalid link message length")
    msg = LinkMessage()
    msg.ParseFromString(raw)
    link_identity.verify_link_message(msg, Config.LINK_TRUSTED_NODE_IDS)
    return msg


def _prune_seen_msgs_locked(now):
    for msg_id, expires_at in list(_seen_msgs.items()):
        if expires_at <= now:
            del _seen_msgs[msg_id]


def _remember_seen_locked(msg_id):
    now = time.monotonic()
    expires_at = _seen_msgs.get(msg_id)
    if expires_at is not None:
        if expires_at > now:
            return False
        del _seen_msgs[msg_id]
    if len(_seen_msgs) >= MAX_SEEN_MSGS:
        _prune_seen_msgs_locked(now)
    if len(_seen_msgs) >= MAX_SEEN_MSGS:
        logger.warning("Link message replay cache full; rejecting message %s", msg_id)
        return False
    _seen_msgs[msg_id] = now + SEEN_MSG_TTL
    return True


def _make_msg(mtype):
    with _lock:
        msg = LinkMessage(id=uuid.uuid4().hex, origin=_name, type=mtype)
        if not _remember_seen_locked(msg.id):
            return None
    return msg


def _encrypt_packed(data, conv):
    with _lock:
        link = next(
            (item for item in _links.values() if item.conv == conv and item.state == CONNECTED),
            None,
        )
        cipher = link.secure_send if link is not None else None
    if cipher is None:
        raise link_identity.LinkIdentityError("cannot send on an unauthenticated link")
    return cipher.encrypt(data)


def _decrypt_packed(data, addr):
    with _lock:
        link = _links.get(tuple(addr))
        cipher = (
            link.secure_receive
            if link is not None and link.state == CONNECTED
            else None
        )
    if cipher is None:
        raise link_identity.LinkIdentityError("cannot receive on an unauthenticated link")
    return cipher.decrypt(data)


def _send_packed(conv, data):
    return _kcp_send(conv, _encrypt_packed(data, conv))


def _send_to(msg, addr):
    if _stopped.is_set():
        return
    addr = tuple(addr)
    data = _pack(msg)
    conv = None
    with _lock:
        link = _links.get(addr)
        if link is None:
            link = _Link(addr)
            _links[addr] = link
        if link.state == CONNECTED:
            conv = link.conv
        elif (
            len(link.queued) < MAX_QUEUED_MSGS
            and link.queued_bytes + len(data) <= MAX_QUEUED_BYTES
        ):
            link.queued.append(data)
            link.queued_bytes += len(data)
        else:
            logger.debug("Link queue full for %s", addr)
            return
    if conv is not None:
        _send_packed(conv, data)
    else:
        # 未连接: 消息已排队, 确保握手在进行
        _connect(addr)


def _broadcast(msg, exclude=None):
    """控制面泛洪: 发给全部直连对端(SERVERS/PLAYER等低频消息用, 接收方会继续转发)"""
    with _lock:
        convs = [
            l.conv
            for l in _links.values()
            if l.state == CONNECTED and l.server_name != exclude
        ]
    if not convs:
        return
    data = _pack(msg)
    for conv in convs:
        _send_packed(conv, data)


def _sub_key(scene_id, channel_id):
    return (int(scene_id) << 32) | (int(channel_id) & 0xFFFFFFFF)


def _local_subs():
    """本服有本地玩家的场景集合"""
    subs = set()
    for s in get_session():
        if not is_remote_player_id(s.player_id):
            subs.add(_sub_key(s.scene_id, s.channel_id))
    return subs


def _broadcast_data(msg, interest=None):
    """数据面按需直发, 不做盲目泛洪:
    - 直连对端: interest为场景key时只发给订阅了该场景的(未上报订阅的按全订阅处理);
    - 只能二跳到达的服务器(NAT-NAT): 确定性地(名字最小者)指派一个共同邻居中转,
      写进relay_to字段, 中转方只转发给点名的目标; 订阅未知, 一律发送。
    每条消息共发送 <= N-1 次, 取代原来 (N-1)^2 次的泛洪。"""
    with _lock:
        my = _name
        connected = {}  # name -> conv (全部直连)
        wanted = set()  # 其中按订阅需要接收的
        for l in _links.values():
            if l.state != CONNECTED:
                continue
            connected[l.server_name] = l.conv
            if interest is None or not l.subs_valid or interest in l.subs:
                wanted.add(l.server_name)
        relay_plan = {}  # 中转方name -> [二跳目标name]
        assigned = set()
        for l in sorted(
            (x for x in _links.values() if x.state == CONNECTED),
            key=lambda x: x.server_name,
        ):
            for pn in sorted(l.peer_names):
                if pn == my or pn in connected or pn in assigned:
                    continue
                assigned.add(pn)
                relay_plan.setdefault(l.server_name, []).append(pn)

    targets = []  # (conv, relay_to)
    for name, conv in connected.items():
        rt = relay_plan.get(name, ())
        if rt or name in wanted:
            targets.append((conv, rt))
    if not targets:
        return
    plain = None
    for conv, rt in targets:
        if rt:
            del msg.relay_to[:]
            msg.relay_to.extend(rt)
            _send_packed(conv, _pack(msg))
        else:
            if plain is None:
                del msg.relay_to[:]
                plain = _pack(msg)
            _send_packed(conv, plain)
    del msg.relay_to[:]


def _relay_data(msg):
    """执行DATA消息里的中转指令: 只转发给relay_to点名且当前直连的服务器"""
    targets = set(msg.relay_to)
    if not targets:
        return
    del msg.relay_to[:]
    with _lock:
        convs = [
            l.conv
            for l in _links.values()
            if l.state == CONNECTED and l.server_name in targets
        ]
    if convs:
        data = _pack(msg)
        for conv in convs:
            _send_packed(conv, data)


def _handle_data(origin, datas, mid, payload):
    if mid == 1970:
        rsp = SendActionNotice()
        rsp.ParseFromString(payload)
        rsp.from_player_id = _trans_id(origin, rsp.from_player_id)
        shared_projection.store.record_action(
            rsp.from_player_id,
            datas[0],
            datas[1],
            rsp.action_id,
        )
        up_action(datas[0], datas[1], rsp)
    elif mid == 1208:
        rsp = ServerSceneSyncDataNotice()
        rsp.ParseFromString(payload)
        for d in rsp.data:
            d.player_id = _trans_id(origin, d.player_id)
            for sd in d.server_data:
                if sd.action_type == SceneActionType.SceneActionType_ENTER:
                    with lock_session:
                        for s in list(session_list):
                            if s.player_id == d.player_id and getattr(s, "remote", False):
                                if (s.scene_id, s.channel_id) != (datas[0], datas[1]):
                                    remove_recorder(s.scene_id, s.channel_id, s.player_id)
                                s.scene_id, s.channel_id = datas[0], datas[1]
                                shared_projection.store.move(
                                    s.player_id, s.scene_id, s.channel_id
                                )
                                break
                elif sd.action_type == SceneActionType.SceneActionType_LEAVE:
                    with lock_session:
                        for s in list(session_list):
                            if s.player_id == d.player_id and getattr(s, "remote", False):
                                _remove_remote_session_locked(s)
                                break
                if sd.player.player_id:
                    sd.player.player_id = _trans_id(origin, sd.player.player_id)
        up_scene_action(datas[0], datas[1], rsp)
        replicator = replicated_roster.active()
        if replicator is not None and any(
            data.server_data
            and any(
                item.action_type in {
                    SceneActionType.SceneActionType_ENTER,
                    SceneActionType.SceneActionType_LEAVE,
                }
                for item in data.server_data
            )
            for data in rsp.data
        ):
            replicator.publish()
    elif mid == 1936:
        rsp = ChatMsgNotice()
        rsp.ParseFromString(payload)
        rsp.msg.player_id = _trans_id(origin, rsp.msg.player_id)
        up_chat_msg(datas[0], datas[1], datas[2], rsp)
    elif mid == MsgId.PopEmojiNotice:
        rsp = PopEmojiNotice()
        rsp.ParseFromString(payload)
        rsp.from_player_id = _trans_id(origin, rsp.from_player_id)
        shared_projection.store.record_emoji(
            rsp.from_player_id,
            datas[0],
            datas[1],
            rsp.emoji_id,
        )
        for session in get_session():
            if session.scene_id == datas[0] and session.channel_id == datas[1]:
                session.send(MsgId.PopEmojiNotice, rsp, 0)
    elif mid == 1206:
        rsp = PlayerSceneSyncDataNotice()
        rsp.ParseFromString(payload)
        translated = [
            (item, _trans_id(origin, item.player_id)) for item in rsp.data
        ]
        # 同一 origin 的位置报文串行接受，避免并发回包绕过版本检查。
        with _lock:
            authority_epoch = int(rsp.authority_epoch or 1)
            previous_epoch = _remote_authority_epochs.get(origin, 0)
            if authority_epoch < previous_epoch:
                metrics_registry.metrics.inc(
                    "ofps.link.stale_position_notices_total"
                )
                return
            if authority_epoch > previous_epoch:
                _remote_authority_epochs[origin] = authority_epoch
                for key in tuple(_remote_position_versions):
                    if key[0] == origin:
                        _remote_position_versions.pop(key, None)
            for item, player_id in translated:
                source_player_id = int(item.player_id)
                version = int(item.version or 0)
                version_key = (origin, authority_epoch, source_player_id)
                if version and version <= _remote_position_versions.get(version_key, 0):
                    metrics_registry.metrics.inc(
                        "ofps.link.stale_position_versions_total"
                    )
                    continue
                if version:
                    _remote_position_versions[version_key] = version
                if item.data:
                    with shared_projection.store.locked():
                        shared_projection.store.update_from_recorder(
                            player_id, datas[0], datas[1], item.data[0]
                        )
                        up_recorder(datas[0], datas[1], player_id, item.data[0])


def _share_servers(addr):
    addr = tuple(addr)
    msg = _make_msg(LinkMessage.SERVERS)
    if msg is None:
        return
    with _lock:
        for link in _links.values():
            # 只分享声明了公网可达的地址; NAT后的对端地址分享出去也连不上
            if link.state == CONNECTED and link.is_public and link.addr != addr:
                msg.addrs.add(host=link.addr[0], port=link.addr[1])
    if Config.SELF_ADDR_IS_PUBLIC:
        msg.addrs.add(host=Config.SELF_ADDR[0], port=Config.SELF_ADDR[1])
    _send_to(msg, addr)


def _sync_players(addr):
    for s in get_session():
        if not is_remote_player_id(s.player_id):
            msg = _make_msg(LinkMessage.PLAYER)
            if msg is None:
                return
            msg.player_info.CopyFrom(
                PlayerInfo(
                    player_id=s.player_id,
                    player_name=s.player_name,
                    scene_id=s.scene_id,
                    channel_id=s.channel_id,
                    chat_channel_id=s.chat_channel_id,
                    avatar_id=s.avatar_id,
                    badge_id=s.badge_id,
                    scene_player=s.scene_player.SerializeToString(),
                )
            )
            _send_to(msg, addr)


def sync_subscriptions():
    msg, _ = _make_state_heartbeat()
    if msg is not None:
        _broadcast(msg)


def sync_player(session):
    msg = _make_msg(LinkMessage.PLAYER)
    if msg is None:
        return
    msg.player_info.CopyFrom(
        PlayerInfo(
            player_id=session.player_id,
            player_name=session.player_name,
            scene_id=session.scene_id,
            channel_id=session.channel_id,
            chat_channel_id=session.chat_channel_id,
            avatar_id=session.avatar_id,
            badge_id=session.badge_id,
            scene_player=session.scene_player.SerializeToString(),
        )
    )
    _broadcast(msg)
    sync_subscriptions()


def _on_new_server(name, addr):
    _share_servers(addr)
    _sync_players(addr)
    sync_subscriptions()
    replicator = replicated_roster.active()
    if replicator is not None:
        replicator.resume()


def _add_remote_player(origin, info):
    # RemoteSession构造内会拿 _lock(_trans_id), 必须在 lock_session 之外完成
    session = RemoteSession(origin, info)
    with lock_session:
        for s in session_list:
            if s.player_id == session.player_id and s.running and s.logged_in:
                return False
        session_list.append(session)
    logger.info(f"Remote player {info.player_name}({info.player_id}) from {origin}")
    return True


def _process(data, addr):
    global _name
    msg = _unpack(data)
    if not lobby_state.host_lease_is_valid():
        logger.warning("Discarding link message from %s: host lease expired", addr)
        return
    now = time.monotonic()
    with _lock:
        if not _remember_seen_locked(msg.id):
            return
        my_name = _name
        # 能从该地址收到KCP数据即证明对端存活
        link = _links.get(addr)
        if link is not None and link.state == CONNECTED:
            link.last_seen = now
        # 中转来的消息同样刷新原始服务器的存活时间
        if msg.origin != my_name:
            for l in _links.values():
                if l.state == CONNECTED and l.server_name == msg.origin:
                    l.last_seen = now
                    break

    if msg.origin == my_name:
        reply = _make_msg(LinkMessage.NAME_CONFLICT)
        if reply is not None:
            _send_to(reply, addr)
        return

    if msg.type == LinkMessage.HEARTBEAT:
        if msg.has_state:
            # 心跳携带对端的直连列表和场景订阅, 用于二跳路由与数据面过滤
            with _lock:
                link = _links.get(addr)
                if (
                    link is not None
                    and link.state == CONNECTED
                    and link.server_name == msg.origin
                ):
                    link.peer_names = set(msg.peer_names)
                    link.subs = set(msg.subs)
                    link.subs_valid = True

    elif msg.type == LinkMessage.NAME_CONFLICT:
        with _lock:
            _name += uuid.uuid4().hex[:8]
        reply = _make_msg(LinkMessage.HEARTBEAT)
        if reply is not None:
            _send_to(reply, addr)

    elif msg.type == LinkMessage.SERVERS:
        for sa in msg.addrs:
            sa_tuple = (sa.host, sa.port)
            if sa_tuple != tuple(Config.SELF_ADDR):
                _connect(sa_tuple)
        _broadcast(msg, exclude=msg.origin)

    elif msg.type == LinkMessage.PLAYER:
        if _add_remote_player(msg.origin, msg.player_info):
            _broadcast(msg, exclude=msg.origin)

    elif msg.type == LinkMessage.DATA:
        _handle_data(msg.origin, list(msg.datas), msg.msg_id, msg.payload)
        _relay_data(msg)


def _on_recv(conv, data):
    with _lock:
        addr = _conv_to_addr.get(conv)
    if addr is None:
        return
    try:
        _process(_decrypt_packed(data, addr), addr)
    except Exception:
        # KCPManager会静默吞掉回调异常, 在这里记录
        logger.exception(f"Error processing link message from {addr}")


def _on_dead(conv):
    with _lock:
        addr = _conv_to_addr.get(conv)
    if addr:
        _disconnect(addr, "kcp timeout")


def _on_kcp_packet(payload, addr):
    pkt = LinkPacket()
    pkt.ParseFromString(payload)
    addr = tuple(addr)
    with _lock:
        link = _links.get(addr)
        ok = (
            link is not None
            and link.state == CONNECTED
            and link.conv == pkt.conv
            and len(pkt.kcp_data) >= OVERHEAD
            and get_conv(pkt.kcp_data) == pkt.conv
        )
    if ok:
        # 必须在 _lock 外调用: input会在本线程同步触发output回调
        _kcp_input(pkt.kcp_data)


def _listen():
    sock = _socket
    if sock is None:
        return
    while not _stopped.is_set():
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            continue
        except OSError as e:
            if _stopped.is_set():
                return
            logger.debug(f"recv error. {e}")
            _stopped.wait(0.05)
            continue
        try:
            if len(data) < 2:
                continue
            ptype, payload = data[0], data[1:]
            if ptype == PACKET_NEGOTIATE:
                _on_negotiate(payload, addr)
            elif ptype == PACKET_KCP:
                _on_kcp_packet(payload, addr)
        except Exception as e:
            # 单个报文的解析/处理错误(畸形数据、端口扫描等)不能杀死监听线程
            if ptype == PACKET_NEGOTIATE:
                logger.warning("Rejecting invalid negotiation from %s: %s", addr, e)
            else:
                logger.debug(f"bad packet from {addr}: {e}")


def _make_state_heartbeat():
    """携带直连列表+场景订阅的心跳"""
    subs = _local_subs()
    msg = _make_msg(LinkMessage.HEARTBEAT)
    if msg is None:
        return None, ()
    msg.has_state = True
    msg.subs.extend(subs)
    with _lock:
        msg.peer_names.extend(
            l.server_name for l in _links.values() if l.state == CONNECTED
        )
    return msg, subs


def _maintenance():
    global _cache_dirty
    last_heartbeat = 0.0
    last_prune = 0.0
    last_subs = None
    while not _stopped.is_set():
        try:
            if _stopped.wait(1.0):
                break
            now = time.monotonic()

            proposes = []
            timeouts = []
            with _lock:
                for link in _links.values():
                    if link.state == CONNECTING and now >= link.next_try:
                        if link.tries >= NEGOTIATE_MAX_TRIES:
                            # 握手失败, 退避后重试
                            _release_conv_locked(link)
                            link.state = DISCONNECTED
                            link.pending_propose = None
                            link.queued.clear()
                            link.queued_bytes = 0
                            link.next_try = now + link.reconnect_delay
                            link.reconnect_delay = min(
                                link.reconnect_delay * 2, RECONNECT_MAX
                            )
                        else:
                            link.tries += 1
                            link.next_try = now + NEGOTIATE_INTERVAL
                            proposes.append((link.addr, link.conv))
                    elif link.state == DISCONNECTED and now >= link.next_try:
                        proposes.append((link.addr, _begin_connect_locked(link, now)))
                    elif (
                        link.state == CONNECTED and now - link.last_seen > PEER_TIMEOUT
                    ):
                        timeouts.append(link.addr)

            for addr, conv in proposes:
                _send_neg(addr, LinkNegotiate.PROPOSE, conv)
            for addr in timeouts:
                _disconnect(addr, "heartbeat timeout")

            # 订阅集变化(玩家换场景/上下线)时立即发心跳, 缩短对端过滤表的滞后
            if now - last_heartbeat >= HEARTBEAT_INTERVAL or (
                last_subs is not None and _local_subs() != last_subs
            ):
                last_heartbeat = now
                msg, last_subs = _make_state_heartbeat()
                if msg is not None:
                    _broadcast(msg)

            if now - last_prune >= 10.0:
                last_prune = now
                with _lock:
                    _prune_seen_msgs_locked(now)
                    _prune_seen_nonces_locked(now)

            with _lock:
                dirty = _cache_dirty
                _cache_dirty = False
            if dirty:
                _save_cache()
        except Exception:
            logger.exception("Link maintenance error")


def _valid_addr(addr):
    return (
        isinstance(addr, (list, tuple))
        and len(addr) == 2
        and isinstance(addr[0], str)
        and bool(addr[0])
        and isinstance(addr[1], int)
        and 1 <= addr[1] <= 65535
    )


def _load_cache():
    try:
        if os.path.exists(Config.LINK_POOL_CACHE):
            with open(Config.LINK_POOL_CACHE, encoding="utf-8") as file:
                data = json.load(file)
            if isinstance(data, list):
                return [tuple(addr) for addr in data if _valid_addr(addr)]
    except (OSError, ValueError, TypeError) as e:
        logger.warning(f"load link cache failed: {e}")
    return []


def _save_cache():
    with _lock:
        data = [
            list(link.addr)
            for link in _links.values()
            if link.ever_connected and link.is_public and link.addr != tuple(Config.SELF_ADDR)
        ]
    temporary = f"{Config.LINK_POOL_CACHE}.tmp-{uuid.uuid4().hex}"
    try:
        with open(temporary, "w", encoding="utf-8") as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, Config.LINK_POOL_CACHE)
    except OSError as e:
        logger.warning(f"save link cache failed: {e}")
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _reset_link_state_locked():
    global _cache_dirty
    _links.clear()
    _conv_to_addr.clear()
    _server_ids.clear()
    _seen_msgs.clear()
    _seen_nonces.clear()
    _remote_authority_epochs.clear()
    _remote_position_versions.clear()
    _cache_dirty = False


def init():
    global _socket, _kcp, _listen_thread, _maintenance_thread, _name
    global _identity_private, _node_id
    if not Config.LINK_OTHER_SERVER:
        return

    with _lifecycle_lock:
        if _socket is not None or _kcp is not None:
            return
        if (_listen_thread is not None and _listen_thread.is_alive()) or (
            _maintenance_thread is not None and _maintenance_thread.is_alive()
        ):
            raise RuntimeError("remote link threads are still stopping")
        if KCP_IMPORT_FAILED:
            raise RuntimeError("authenticated link transport requires the KCP extension")

        _identity_private = link_identity.load_or_create_identity(
            Config.LINK_IDENTITY_PATH
        )
        _node_id = link_identity.node_id_for_public_key(
            link_identity.public_key_bytes(_identity_private)
        )
        _stopped.clear()
        with _lock:
            _reset_link_state_locked()
        _name = f"{Config.SERVER_NAME}&{_node_id}"
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.5)
        kcp = None
        try:
            # 必须在第一次sendto前bind, 否则会占用临时端口导致对端回包到错误端口
            sock.bind(Config.LINK_LISTEN)
            kcp = KCPManager(output_factory=_output, on_recv=_on_recv, on_dead=_on_dead)
            _socket = sock
            _kcp = kcp
            kcp.start_update_loop(interval_ms=10)
            _listen_thread = threading.Thread(target=_listen, daemon=True, name="link-listen")
            _maintenance_thread = threading.Thread(
                target=_maintenance, daemon=True, name="link-maintenance"
            )
            _listen_thread.start()
            _maintenance_thread.start()
        except Exception:
            _stopped.set()
            try:
                kcp.close_all()
            except Exception:
                pass
            sock.close()
            _socket = None
            _kcp = None
            _listen_thread = None
            _maintenance_thread = None
            raise
        logger.info(f"Listening on {Config.LINK_LISTEN}")

    servers = set(_load_cache()) | {tuple(server) for server in Config.LINK_POOL if _valid_addr(server)}
    servers.discard(tuple(Config.SELF_ADDR))
    for addr in servers:
        _connect(addr, force=True)
    if not servers:
        replicator = replicated_roster.active()
        if replicator is not None:
            replicator.resume()


def stop():
    global _socket, _kcp, _listen_thread, _maintenance_thread, _cache_dirty
    with _lifecycle_lock:
        _stopped.set()
        sock = _socket
        kcp = _kcp
        listen_thread = _listen_thread
        maintenance_thread = _maintenance_thread
        _socket = None
        _kcp = None
        _listen_thread = None
        _maintenance_thread = None

    if kcp is not None:
        kcp.close_all()
    if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    if listen_thread is not None and listen_thread is not threading.current_thread():
        listen_thread.join()
    if maintenance_thread is not None and maintenance_thread is not threading.current_thread():
        maintenance_thread.join()

    with _lock:
        dirty = _cache_dirty
        _cache_dirty = False
    if dirty:
        _save_cache()
    with lock_session:
        remote_sessions = [session for session in session_list if getattr(session, "remote", False)]
        for session in remote_sessions:
            _remove_remote_session_locked(session)
    with _lock:
        _reset_link_state_locked()


def rsend(msg_id, proto_msg, datas=None):
    if (
        not Config.LINK_OTHER_SERVER
        or _stopped.is_set()
        or not lobby_state.host_lease_is_valid()
    ):
        return
    msg = _make_msg(LinkMessage.DATA)
    if msg is None:
        return
    if datas:
        msg.datas.extend(datas)
    msg.msg_id = msg_id
    msg.payload = proto_msg.SerializeToString()
    trace = event_trace.current()
    if trace is None and getattr(proto_msg, "trace_id", 0):
        trace = event_trace.new_trace(
            proto_msg.trace_id, proto_msg.produced_at_us
        )
    trace = trace or event_trace.new_trace()
    msg.trace_id = trace.trace_id
    msg.event_seq = getattr(proto_msg, "event_seq", 0)
    msg.session_generation = getattr(proto_msg, "session_generation", 0)
    for field, value in shared_projection.store.roster_metadata().items():
        setattr(msg, field, value)
    # 高频的动作(1970)/位置同步(1206)只发给对该场景感兴趣的服务器;
    # 1208(含进场事件,维护全局玩家目录)和1936(聊天,漏一条就是永久丢失)不过滤
    interest = None
    if msg_id in (1970, 1206) and datas and len(datas) >= 2:
        interest = _sub_key(datas[0], datas[1])
    _broadcast_data(msg, interest)


def get_connected_servers():
    with _lock:
        return [
            (l.server_name, l.addr) for l in _links.values() if l.state == CONNECTED
        ]


def get_server_count():
    with _lock:
        return sum(1 for l in _links.values() if l.state == CONNECTED)


class RemoteSession(GameSession):
    def __init__(self, server_name, info):
        self.server_name = server_name
        self.player_id = _trans_id(server_name, info.player_id)
        self.player_name = info.player_name
        self.scene_id = info.scene_id
        self.channel_id = info.channel_id
        self.chat_channel_id = info.chat_channel_id
        self.avatar_id = info.avatar_id
        self.badge_id = info.badge_id
        self.scene_player = ScenePlayer()
        self.scene_player.ParseFromString(info.scene_player)
        self.scene_player.player_id = _trans_id(
            server_name, self.scene_player.player_id
        )
        self.pos = {}
        self.running = True
        self.verified = True
        self.logged_in = True
        self.remote = True

    def send(self, msg_id, message, packet_id, is_bin=False):
        pass

    def close(self):
        self.running = False
