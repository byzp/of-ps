import socket
import threading
import logging
import time
import uuid
import os
import json
import random
import struct
from datetime import datetime
from functools import wraps
from config import Config
from network.msg_id import MsgId
from network.game_session import GameSession, snappy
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
    ScenePlayer,
    SceneInterActionPlayStatusNotice,
    SendMultipleActionCompleteNotice,
    PlayMusicNoteRsp,
)
from server.scene_data import (
    get_session,
    broadcast_scene,
    in_scene,
    up_action,
    up_scene_action,
    up_chat_msg,
    up_recorder,
    _session_list as session_list,
    lock_session,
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
KCP_FRAGMENT_LIMIT = 16384
LINK_PROTOCOL_VERSION = 2
MAX_LINK_MESSAGE = 20 * 1024 * 1024
RETIRED_CONV_TTL = 60.0
MAX_RETIRED_CONVS = 64
TOPOLOGY_TTL = 15.0
MAX_TOPOLOGY_NODES = 4096

DISCONNECTED = 0
CONNECTING = 1
CONNECTED = 2


class _Link:
    """一个对端地址的连接状态机, 所有字段仅在持有 _lock 时读写"""

    __slots__ = (
        "addr",
        "state",
        "conv",
        "server_name",
        "last_seen",
        "queued",
        "next_try",
        "tries",
        "reconnect_delay",
        "ever_connected",
        "is_public",
        "peer_names",
        "subs",
        "subs_valid",
        "fragment_limit",
        "retired_convs",
        "retired_names",
        "challenge",
    )

    def __init__(self, addr):
        self.addr = addr
        self.state = DISCONNECTED
        self.conv = 0
        self.server_name = ""
        self.last_seen = 0.0
        self.queued = []
        self.next_try = 0.0
        self.tries = 0
        self.reconnect_delay = RECONNECT_MIN
        self.ever_connected = False
        self.is_public = False  # 对端声明其地址可被直连
        self.peer_names = set()  # 对端心跳上报的直连服务器名(用于二跳路由)
        self.subs = set()  # 对端订阅的场景 (scene_id<<32|channel_id)
        self.subs_valid = False  # 未收到订阅上报时按"全订阅"处理
        self.fragment_limit = KCP_FRAGMENT_LIMIT
        self.retired_convs = {}  # conv -> 失效时间，阻止旧 PROPOSE 覆盖新会话
        self.retired_names = {}
        self.challenge = None


# _lock 保护以下所有状态。
# 加锁纪律: 持有 _lock 期间禁止调用 _kcp 的任何方法、socket 收发、
_links = {}  # addr -> _Link
_conv_to_addr = {}  # conv -> addr (含握手中预留的conv)
_remote_player_ids = {}  # (server_name, 原始玩家ID) -> 本服远程ID
_remote_id_keys = {}
_local_player_ids = set()
_next_remote_id = 1000001
_channel_owners = {}  # 本服可见私人频道编号 -> (所属服务器, 原始编号)
_seen_msgs = {}  # msg.id -> time (广播去重)
_topology = {}  # origin -> (state_version, neighbors, subscriptions, monotonic time)
_state_version = 0
_instance_id = uuid.uuid4().hex
_player_versions = {}  # (origin, raw_player_id) -> last applied version, including offline
_recent_local_actions = {}  # local player_id -> (scene_id, channel_id, action_id, monotonic time)
RECENT_ACTION_TTL = 60.0
_lock = threading.Lock()
_identity_lock = threading.RLock()
_cache_dirty = False
_socket = None
_kcp = None
_name = (
    f"{Config.SERVER_NAME}&{uuid.uuid4().hex[:8]}&{datetime.now():%Y-%m-%d %H:%M:%S}"
)

try:
    KCP_IMPORT_FAILED = False
    from utils.kcp import KCPManager, get_conv, OVERHEAD
except Exception:
    KCP_IMPORT_FAILED = True


def _serialize_identity(callback):
    @wraps(callback)
    def run(*args, **kwargs):
        with _identity_lock:
            return callback(*args, **kwargs)
    return run


@_serialize_identity
def _trans_id(server, pid):
    if not pid or server == _name:
        return pid
    with _lock:
        key = (server, pid)
        if key not in _remote_player_ids:
            value = _allocate_remote_id_locked()
            _remote_player_ids[key] = value
            _remote_id_keys[value] = key
        return _remote_player_ids[key]


def _allocate_remote_id_locked():
    """客户端别名只负责寻址；远端身份由来源节点和映射表标记。"""
    global _next_remote_id
    occupied = _local_player_ids | {s.player_id for s in tuple(session_list)
                                    if not getattr(s, "remote", False)}
    while _next_remote_id in occupied or _next_remote_id in _remote_id_keys:
        _next_remote_id += 1
    if _next_remote_id > 0xFFFFFFFF:
        raise OverflowError("Remote player ID space exhausted")
    value = _next_remote_id
    _next_remote_id += 1
    return value


@_serialize_identity
def _reserve_local_identity(player_id):
    """本服登录优先；若占用了临时别名，迁移远端身份及私人频道。"""
    with _lock:
        _local_player_ids.add(player_id)
        key = _remote_id_keys.pop(player_id, None)
        if key is None:
            return
        new_id = _allocate_remote_id_locked()
        _remote_player_ids[key] = new_id
        _remote_id_keys[new_id] = key
        owner = _channel_owners.pop(player_id, None)
        if owner is not None:
            _channel_owners[new_id] = owner
    from server import scene_data
    visitors = []
    for actor in get_session():
        if getattr(actor, "remote", False) and actor.player_id == player_id:
            scene_data.release_chair(actor)
            notice = ServerSceneSyncDataNotice(status=0)
            notice.data.add(player_id=player_id).server_data.add(action_type=SceneActionType.SceneActionType_LEAVE)
            up_scene_action(actor.scene_id, actor.channel_id, notice, relay=False)
            actor.player_id = new_id
            actor.scene_player.player_id = new_id
        if owner is not None and actor.channel_id == player_id:
            actor.channel_id = new_id
            if not getattr(actor, "remote", False):
                visitors.append(actor)
    for actor in get_session():
        if getattr(actor, "remote", False) and actor.player_id == new_id:
            notice = ServerSceneSyncDataNotice(status=0)
            notice.data.add(player_id=new_id).server_data.add(
                action_type=SceneActionType.SceneActionType_ENTER).player.CopyFrom(actor.scene_player)
            up_scene_action(actor.scene_id, actor.channel_id, notice, relay=False)
    return new_id, visitors


def reserve_local_player_id(player_id):
    changed = _reserve_local_identity(player_id)
    if changed is None:
        return
    new_id, visitors = changed
    # 客户端刷新会读取本服场景锁；必须在身份锁之外执行。
    from proto.net_pb2 import ChangeSceneChannelRsp
    from utils.pb_create import make_SceneDataNotice
    for actor in visitors:
        actor.send(MsgId.ChangeSceneChannelRsp, ChangeSceneChannelRsp(status=0,
                   scene_id=actor.scene_id, channel_id=new_id, channel_label=new_id), 0)
        actor.send(MsgId.SceneDataNotice, make_SceneDataNotice(actor), 0)
        sync_player(actor)


@_serialize_identity
def claim_local_player_id(minimum):
    """注册时原子预留真实 UID，防止账号建好但尚未登录时被分配为别名。"""
    with _lock:
        player_id = minimum
        while player_id in _local_player_ids or player_id in _remote_id_keys:
            player_id += 1
        if player_id > 0xFFFFFFFF:
            raise OverflowError("Local player ID space exhausted")
        _local_player_ids.add(player_id)
        return player_id


def is_remote_player_id(player_id):
    with _lock:
        return player_id in _remote_id_keys


def _lookup_remote_id(server, pid):
    if not pid or server == _name:
        return pid
    with _lock:
        return _remote_player_ids.get((server, pid))


def _player_owner(player_id):
    """解析本服视角下的玩家 ID 到 (归属服务器名, 原始玩家 ID)。"""
    with _lock:
        owner = _remote_id_keys.get(player_id)
        if owner is not None:
            return owner
        return _name, player_id


def _session_pos(actor, scene_id):
    if actor is None:
        return None
    pos = getattr(actor, "pos", None)
    if isinstance(pos, dict) and scene_id in pos:
        return pos[scene_id]
    sp = getattr(actor, "scene_player", None)
    if sp is not None and sp.HasField("team") and sp.team.HasField("char1") and sp.team.char1.HasField("pos"):
        return sp.team.char1.pos
    return None


def _pos_distance_sq(pa, pb):
    if pa is None or pb is None:
        return None
    dx = pa.x - pb.x
    dy = pa.y - pb.y
    dz = pa.z - pb.z
    return dx * dx + dy * dy + dz * dz


def _record_local_action(player_id, scene_id, channel_id, action_id):
    now = time.monotonic()
    with _lock:
        for pid, rec in list(_recent_local_actions.items()):
            if now - rec[3] > RECENT_ACTION_TTL:
                _recent_local_actions.pop(pid, None)
        if action_id:
            _recent_local_actions[player_id] = (scene_id, channel_id, action_id, now)
        else:
            _recent_local_actions.pop(player_id, None)


def _match_local_action_starter(scene_id, channel_id, action_id, peer_id=0):
    """兼容未升级旧节点：对端 1980 未携带 player_refs 时反查本服同场景最近发起者。"""
    now = time.monotonic()
    with _lock:
        snapshot = [
            (pid, rec)
            for pid, rec in _recent_local_actions.items()
            if now - rec[3] <= RECENT_ACTION_TTL
            and rec[0] == scene_id
            and rec[1] == channel_id
            and rec[2] == action_id
        ]
    if not snapshot:
        return None
    all_sessions = get_session()
    local_by_id = {
        s.player_id: s
        for s in all_sessions
        if not getattr(s, "remote", False) and in_scene(s, scene_id, channel_id)
    }
    peer = next(
        (s for s in all_sessions if getattr(s, "remote", False) and s.player_id == peer_id),
        None,
    ) if peer_id else None
    peer_pos = _session_pos(peer, scene_id)
    candidates = []
    for pid, (_, _, _, stamp) in snapshot:
        actor = local_by_id.get(pid)
        if actor is None:
            continue
        dist = _pos_distance_sq(_session_pos(actor, scene_id), peer_pos)
        candidates.append((dist is None, dist if dist is not None else 0, -stamp, pid))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[:3])
    return candidates[0][3]


def _resolve_multi_action_players(origin, scene_id, channel_id, rsp, player_refs=None):
    """将 1980 完成通知里的玩家 ID 映射到本服客户端 ID，避免把跨服别名错译成伪 ID。"""
    if not rsp.action_player_ids or not rsp.from_player_id:
        return None
    if player_refs:
        refs = {ref.local_id: (ref.server_name, ref.player_id) for ref in player_refs}
        local_ids = {
            s.player_id
            for s in get_session()
            if not getattr(s, "remote", False) and in_scene(s, scene_id, channel_id)
        }
        mapped = {}
        for pid in (rsp.from_player_id, *rsp.action_player_ids):
            if pid in mapped:
                continue
            ref = refs.get(pid)
            if ref is None or not ref[0] or not ref[1]:
                return None
            owner_server, raw_id = ref
            if owner_server == _name:
                if raw_id not in local_ids:
                    return None
                mapped[pid] = raw_id
            else:
                local_alias = _lookup_remote_id(owner_server, raw_id)
                if not local_alias:
                    return None
                mapped[pid] = local_alias
        return mapped[rsp.from_player_id], [mapped[pid] for pid in rsp.action_player_ids]

    # 兼容未携带 player_refs 的旧版节点
    known = {pid: _lookup_remote_id(origin, pid) for pid in (rsp.from_player_id, *rsp.action_player_ids)}
    if all(known.values()):
        return known[rsp.from_player_id], [known[pid] for pid in rsp.action_player_ids]
    if len(rsp.action_player_ids) == 2 and known.get(rsp.from_player_id) is None:
        peer_raw = next((pid for pid in rsp.action_player_ids if pid != rsp.from_player_id), None)
        peer_id = known.get(peer_raw)
        if peer_id:
            local_starter = _match_local_action_starter(scene_id, channel_id, rsp.action_id, peer_id)
            if local_starter is not None:
                ids = [local_starter if pid == rsp.from_player_id else peer_id for pid in rsp.action_player_ids]
                return local_starter, ids
    return None


def _send_raw(data, addr):
    # UDP发送失败不能把异常抛给调用线程(心跳/监听/KCP更新线程)
    try:
        if _socket is not None:
            _socket.sendto(data, addr)
    except OSError as e:
        logger.debug(f"sendto {addr} failed: {e}")


def _send_neg(addr, ntype, conv, challenge="", challenge_for=""):
    neg = LinkNegotiate(
        type=ntype,
        conv=conv,
        server_name=_name,
        is_public=bool(Config.SELF_ADDR_IS_PUBLIC),
        protocol_version=LINK_PROTOCOL_VERSION,
        instance_id=_instance_id, challenge=challenge, challenge_for=challenge_for,
    )
    _send_raw(struct.pack("!B", PACKET_NEGOTIATE) + neg.SerializeToString(), addr)


def _alloc_conv_locked():
    while True:
        conv = random.randint(1, 0x7FFFFFFF)
        if conv not in _conv_to_addr:
            return conv


def _retire_conv_locked(link, conv, now):
    link.retired_convs = {conv: until for conv, until in link.retired_convs.items() if until > now}
    if conv:
        link.retired_convs[conv] = now + RETIRED_CONV_TTL
        if len(link.retired_convs) > MAX_RETIRED_CONVS:
            del link.retired_convs[min(link.retired_convs, key=link.retired_convs.get)]


def _release_conv_locked(link):
    old = link.conv
    _retire_conv_locked(link, old, time.monotonic())
    if old and _conv_to_addr.get(old) == link.addr:
        del _conv_to_addr[old]
    link.conv = 0
    return old or None


def _begin_connect_locked(link, now):
    """进入握手状态并预留conv, 返回应发送PROPOSE的conv"""
    _release_conv_locked(link)
    link.state = CONNECTING
    link.conv = _alloc_conv_locked()
    while link.conv in link.retired_convs:
        link.conv = _alloc_conv_locked()
    _conv_to_addr[link.conv] = link.addr
    link.tries = 1
    link.next_try = now + NEGOTIATE_INTERVAL
    return link.conv


def _establish_locked(link, conv, server_name, now, is_public):
    """置为已连接, 返回交给 _after_connected 在锁外执行的上下文"""
    global _cache_dirty
    reachable = _reachable_servers_locked()
    prev_name = link.server_name if link.state == CONNECTED else ""
    if link.server_name and link.server_name != server_name:
        link.retired_names = {name: until for name, until in link.retired_names.items() if until > now}
        link.retired_names[link.server_name] = now + RETIRED_CONV_TTL
        if len(link.retired_names) > MAX_RETIRED_CONVS:
            del link.retired_names[min(link.retired_names, key=link.retired_names.get)]
    old_conv = _release_conv_locked(link)
    link.state = CONNECTED
    link.conv = conv
    link.retired_convs.pop(conv, None)
    link.server_name = server_name
    link.last_seen = now
    link.tries = 0
    link.reconnect_delay = RECONNECT_MIN
    link.is_public = is_public
    link.fragment_limit = KCP_FRAGMENT_LIMIT
    # 每次建立连接都是新的会话, 路由/订阅信息等对方心跳重新上报
    link.peer_names = set()
    link.subs = set()
    link.subs_valid = False
    link.challenge = None
    _topology.pop(server_name, None)
    if not link.ever_connected:
        link.ever_connected = True
        _cache_dirty = True
    _conv_to_addr[conv] = link.addr
    queued, link.queued = link.queued, []
    departed = reachable - _reachable_servers_locked()
    if prev_name == server_name:
        departed.add(prev_name)
    return (link.addr, conv, server_name, queued, old_conv, departed, link.fragment_limit)


def _after_connected(ctx):
    addr, conv, server_name, queued, old_conv, departed, fragment_limit = ctx
    if old_conv and old_conv != conv:
        _kcp.remove(old_conv)
    for origin in departed:
        # 连接代际改变后，清理已不可达的旧身份，等待各源服重新同步。
        _drop_remote_sessions(origin)
    session = _kcp.get_or_create(conv, max_fragments=fragment_limit)
    for data in queued:
        session.send(data)
    logger.info(f"Server connected: {server_name} at {addr}")
    threading.Thread(
        target=_on_new_server, args=(server_name, addr), daemon=True
    ).start()


def _connect(addr, force=False):
    """确保与addr建立连接; 已在握手/已连接时为空操作, force=True忽略重连退避"""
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


def connect_server(endpoint):
    """手动添加 IPv4 节点并立即握手；已连接或握手中时不重建会话。"""
    host, separator, port_text = endpoint.rpartition(":")
    if (not separator or "\x00" in host or not port_text.isascii() or not port_text.isdecimal()
            or len(port_text) > 5 or not 1 <= int(port_text) <= 65535):
        return "Invalid node address; use IPv4:port (port 1..65535)."
    try:
        socket.inet_pton(socket.AF_INET, host)
    except OSError:
        return "Invalid node address; use IPv4:port (port 1..65535)."
    if not Config.LINK_OTHER_SERVER or _socket is None or _kcp is None:
        return "Interconnection is disabled."
    addr = (host, int(port_text))
    if addr == tuple(Config.SELF_ADDR):
        return "Cannot connect to this node itself."
    _connect(addr, force=True)
    return f"Connection requested: {host}:{addr[1]}."


def _disconnect(addr, reason, conv=None):
    now = time.monotonic()
    with _lock:
        link = _links.get(addr)
        if link is None or link.state == DISCONNECTED:
            return
        if conv is not None and link.conv != conv:
            return
        reachable = _reachable_servers_locked()
        old_conv = _release_conv_locked(link)
        name = link.server_name
        link.state = DISCONNECTED
        link.queued.clear()
        link.tries = 0
        link.next_try = now + link.reconnect_delay
        link.reconnect_delay = min(link.reconnect_delay * 2, RECONNECT_MAX)
        departed = reachable - _reachable_servers_locked()
    logger.warning(f"Server disconnected: {name or addr} ({reason})")
    if old_conv:
        _kcp.remove(old_conv)
    for origin in departed:
        _drop_remote_sessions(origin)
    heartbeat, _ = _make_state_heartbeat()
    _broadcast(heartbeat)


def _reachable_servers_locked():
    return set(_route_tree_locked(_name)) - {_name}


def _route_tree_locked(root):
    """以来源节点为根的确定性最短路径树；调用方持 _lock。"""
    graph = {origin: state[1] for origin, state in _topology.items()}
    direct = {peer.server_name for peer in _links.values() if peer.state == CONNECTED}
    graph[_name] = direct
    for peer in _links.values():
        if peer.state == CONNECTED and peer.subs_valid and peer.server_name not in _topology:
            graph[peer.server_name] = peer.peer_names
    parents, queue = {root: None}, [root]
    for origin in queue:
        for target in sorted(graph.get(origin, ())):
            if target in parents:
                continue
            # 已知双方状态时，任一端撤销边即停止使用，防止旧通告保活离线节点。
            if origin != _name and target in graph and origin not in graph[target]:
                continue
            parents[target] = origin
            queue.append(target)
    return parents


def _data_plan_locked(origin, targets):
    parents = _route_tree_locked(origin)
    if origin not in _topology:
        # v2 旧端不会转发状态；其二跳指令仍可经本服直连目标执行。
        for peer in _links.values():
            if peer.state == CONNECTED and peer.server_name == origin:
                parents[_name] = origin
        if _name in parents:
            for peer in _links.values():
                if peer.state == CONNECTED and peer.server_name != origin:
                    parents.setdefault(peer.server_name, _name)
    plan = {}
    for target in sorted(targets - {_name, origin}):
        hop = target
        while hop in parents and parents[hop] not in (None, _name):
            hop = parents[hop]
        if hop in parents and parents[hop] == _name:
            plan.setdefault(hop, []).append(target)
    return [(peer.conv, [target for target in plan[peer.server_name] if target != peer.server_name])
            for peer in _links.values() if peer.state == CONNECTED and peer.server_name in plan]


@_serialize_identity
def _drop_remote_sessions(name):
    with lock_session:
        departed = [s for s in session_list
                    if getattr(s, "remote", False) and getattr(s, "server_name", "") == name]
        session_list[:] = [s for s in session_list
                           if not (getattr(s, "remote", False) and getattr(s, "server_name", "") == name)]
    from server import scene_data
    for session in departed:
        scene_data.release_chair(session)
        if in_scene(session, session.scene_id, session.channel_id):
            notice = ServerSceneSyncDataNotice(status=0)
            notice.data.add(player_id=session.player_id).server_data.add(
                action_type=SceneActionType.SceneActionType_LEAVE)
            up_scene_action(session.scene_id, session.channel_id, notice, relay=False)
        session.running = False


def _on_negotiate(payload, addr):
    addr = tuple(addr)
    neg = LinkNegotiate()
    neg.ParseFromString(payload)
    now = time.monotonic()

    if not neg.conv or not neg.server_name:
        return
    if neg.protocol_version != LINK_PROTOCOL_VERSION:
        if neg.type != LinkNegotiate.REJECT_VERSION:
            _send_neg(addr, LinkNegotiate.REJECT_VERSION, neg.conv)
        with _lock:
            peer = _links.get(addr)
            current = peer is not None and peer.conv == neg.conv
        if current:
            _disconnect(addr, "protocol version mismatch", conv=neg.conv)
        logger.warning("Rejected link %s: protocol version %s, expected %s",
                       addr, neg.protocol_version, LINK_PROTOCOL_VERSION)
        return
    if neg.type == LinkNegotiate.REJECT_VERSION:
        _disconnect(addr, "peer rejected protocol version", conv=neg.conv)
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
                if (link.retired_convs.get(neg.conv, 0) > now
                        or (neg.server_name != link.server_name and link.retired_names.get(neg.server_name, 0) > now)):
                    reply = (LinkNegotiate.CONFLICT, neg.conv)
                elif link.state == CONNECTED and link.conv == neg.conv:
                    # 对方没收到ACCEPT重发了PROPOSE, 幂等应答
                    reply = (LinkNegotiate.ACCEPT, neg.conv)
                elif link.state == CONNECTING and neg.conv < link.conv:
                    # 双方同时PROPOSE: 统一采用较大的conv, 对方会接受我们的提议
                    _retire_conv_locked(link, neg.conv, now)
                elif link.state == CONNECTING and neg.conv == link.conv:
                    reply = (LinkNegotiate.CONFLICT, neg.conv)
                elif neg.instance_id and not (
                    link.challenge is not None and link.challenge[:3] == (neg.conv, neg.instance_id, neg.challenge)
                    and now < link.challenge[3]
                ):
                    if (link.challenge is None or link.challenge[:2] != (neg.conv, neg.instance_id)
                            or now >= link.challenge[3]):
                        link.challenge = (neg.conv, neg.instance_id, uuid.uuid4().hex, now + 5)
                    reply = (LinkNegotiate.CHALLENGE, neg.conv, link.challenge[2], neg.instance_id)
                else:
                    # 未连接 / 同时PROPOSE中对方conv更大 / 对端重启换了conv
                    established = _establish_locked(
                        link, neg.conv, neg.server_name, now, neg.is_public
                    )
                    reply = (LinkNegotiate.ACCEPT, neg.conv)
        if reply is not None:
            _send_neg(addr, *reply)
        if established is not None:
            _after_connected(established)

    elif neg.type == LinkNegotiate.CHALLENGE:
        with _lock:
            peer = _links.get(addr)
            valid = (neg.challenge_for == _instance_id and bool(neg.challenge) and peer is not None
                     and peer.state in (CONNECTING, CONNECTED) and peer.conv == neg.conv)
        if valid:
            _send_neg(addr, LinkNegotiate.PROPOSE, neg.conv, neg.challenge)

    elif neg.type == LinkNegotiate.ACCEPT:
        established = None
        with _lock:
            link = _links.get(addr)
            if link is not None and link.state == CONNECTING and link.conv == neg.conv:
                other = _conv_to_addr.get(neg.conv)
                if other is None or other == addr:
                    established = _establish_locked(
                        link, neg.conv, neg.server_name, now, neg.is_public
                    )
        if established is not None:
            _after_connected(established)

    elif neg.type == LinkNegotiate.CONFLICT:
        conv = None
        with _lock:
            link = _links.get(addr)
            if link is not None and link.state == CONNECTING and link.conv == neg.conv:
                conv = _begin_connect_locked(link, now)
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
    return snappy.compress_raw(msg.SerializeToString())


def _unpack(data):
    if snappy.decompress_raw_len(data) > MAX_LINK_MESSAGE:
        raise ValueError("Link message exceeds 20 MiB")
    msg = LinkMessage()
    msg.ParseFromString(bytes(snappy.decompress_raw(data)))
    return msg


def _make_msg(mtype):
    global _state_version
    with _lock:
        msg = LinkMessage(id=uuid.uuid4().hex, origin=_name, type=mtype)
        if mtype == LinkMessage.PLAYER:
            _state_version = max(_state_version + 1, time.time_ns())
            msg.state_version = _state_version
        _seen_msgs[msg.id] = time.time()
    return msg


def _send_to(msg, addr):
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
        elif len(link.queued) < MAX_QUEUED_MSGS:
            link.queued.append(data)
    if conv is not None:
        _kcp.send(conv, data)
    else:
        # 未连接: 消息已排队, 确保握手在进行
        _connect(addr)


def _broadcast(msg, exclude=None):
    """控制面泛洪: 发给全部直连对端(SERVERS/PLAYER等低频消息用, 接收方会继续转发)"""
    data = _pack(msg)
    with _lock:
        convs = [
            l.conv
            for l in _links.values()
            if l.state == CONNECTED and l.server_name != exclude
        ]
    for conv in convs:
        _kcp.send(conv, data)


def _sub_key(scene_id, channel_id):
    return (int(scene_id) << 32) | (int(channel_id) & 0xFFFFFFFF)


@_serialize_identity
def _channel_owner(channel_id):
    if channel_id < 1000000:
        return "", 0
    with _lock:
        return _channel_owners.get(channel_id, (_name, channel_id))


@_serialize_identity
def _import_channel(origin, channel_id, owner_server="", owner_id=0):
    """公共频道共享；私人频道必须同时携带服务器与原始编号。"""
    if not owner_server and channel_id < 1000000:
        return channel_id
    owner_server, owner_id = owner_server or origin, owner_id or channel_id
    if owner_server == _name:
        return owner_id
    local_id = _trans_id(owner_server, owner_id)
    with _lock:
        _channel_owners[local_id] = (owner_server, owner_id)
    return local_id


def _local_subs():
    """本服有本地玩家的场景集合"""
    subs = set()
    for s in get_session():
        if not getattr(s, "remote", False) and in_scene(s, s.scene_id, s.channel_id):
            subs.add(_sub_key(s.scene_id, s.channel_id))
    return subs


def _send_data_plan(msg, plan):
    for conv, targets in plan:
        del msg.relay_to[:]
        msg.relay_to.extend(targets)
        _kcp.send(conv, _pack(msg))
    del msg.relay_to[:]


def _broadcast_data(msg, interest=None):
    """按来源节点的最短路径树发送；中转节点无需订阅目标场景。"""
    with _lock:
        targets = _reachable_servers_locked()
        if interest is not None:
            for peer in _links.values():
                if (peer.state == CONNECTED and peer.subs_valid and peer.server_name not in _topology
                        and interest not in peer.subs):
                    targets.discard(peer.server_name)
            for origin, state in _topology.items():
                if interest not in state[2]:
                    targets.discard(origin)
        plan = _data_plan_locked(_name, targets)
    _send_data_plan(msg, plan)


def _relay_data(msg):
    """沿同一来源树继续转发最终目标，避免环路及多路径重复。"""
    with _lock:
        plan = _data_plan_locked(msg.origin, set(msg.relay_to))
    _send_data_plan(msg, plan)


def _handle_data(origin, datas, mid, payload, owner_server="", owner_id=0, player_refs=None):
    expected = 3 if mid == MsgId.ChatMsgNotice else 2
    if len(datas) != expected:
        logger.warning("Invalid scene scope from %s for message %s: %r", origin, mid, datas)
        return
    datas = list(datas)
    index = 2 if mid == MsgId.ChatMsgNotice else 1
    datas[index] = _import_channel(origin, datas[index], owner_server, owner_id)
    if mid == 1970:
        rsp = SendActionNotice()
        rsp.ParseFromString(payload)
        rsp.from_player_id = _trans_id(origin, rsp.from_player_id)
        up_action(datas[0], datas[1], rsp)
    elif mid == 1208:
        rsp = ServerSceneSyncDataNotice()
        rsp.ParseFromString(payload)
        for d in rsp.data:
            d.player_id = _trans_id(origin, d.player_id)
            for sd in d.server_data:
                if sd.player.player_id:
                    sd.player.player_id = _trans_id(origin, sd.player.player_id)
                for s in get_session():
                    if s.player_id != d.player_id or not getattr(s, "remote", False):
                        continue
                    # 位置/副本归属只由 PLAYER 目录更新，排队到达的旧事件不能
                    # 把已切换的玩家重新放回旧场景。
                    if (sd.action_type == SceneActionType.SceneActionType_ENTER
                            and in_scene(s, datas[0], datas[1])):
                        s.scene_player.CopyFrom(sd.player)
                    break
        up_scene_action(datas[0], datas[1], rsp, relay=False)
    elif mid == 1936:
        rsp = ChatMsgNotice()
        rsp.ParseFromString(payload)
        rsp.msg.player_id = _trans_id(origin, rsp.msg.player_id)
        up_chat_msg(datas[0], datas[1], datas[2], rsp)
    elif mid == 1922:
        rsp = SceneInterActionPlayStatusNotice()
        rsp.ParseFromString(payload)
        rsp.player_id = _trans_id(origin, rsp.player_id)
        broadcast_scene(datas[0], datas[1], MsgId.SceneInterActionPlayStatusNotice, rsp)
    elif mid == 1980:
        rsp = SendMultipleActionCompleteNotice()
        rsp.ParseFromString(payload)
        resolved = _resolve_multi_action_players(origin, datas[0], datas[1], rsp, player_refs)
        if resolved is None:
            return
        rsp.from_player_id, ids = resolved
        del rsp.action_player_ids[:]
        rsp.action_player_ids.extend(ids)
        broadcast_scene(datas[0], datas[1], MsgId.SendMultipleActionCompleteNotice, rsp)
    elif mid == MsgId.PlayMusicNoteRsp:
        rsp = PlayMusicNoteRsp.FromString(payload)
        rsp.player_id = _trans_id(origin, rsp.player_id)
        broadcast_scene(datas[0], datas[1], MsgId.PlayMusicNoteRsp, rsp)
    elif mid == 1206:
        rsp = PlayerSceneSyncDataNotice()
        rsp.ParseFromString(payload)
        for d in rsp.data:
            d.player_id = _trans_id(origin, d.player_id)
            for record in d.data:
                up_recorder(datas[0], datas[1], d.player_id, record)


def _share_servers(addr):
    addr = tuple(addr)
    msg = _make_msg(LinkMessage.SERVERS)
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
        if not getattr(s, "remote", False):
            msg = _make_msg(LinkMessage.PLAYER)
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
                    channel_owner_server=_channel_owner(s.channel_id)[0],
                    channel_owner_id=_channel_owner(s.channel_id)[1],
                    dungeon_id=s.dungeon[0],
                )
            )
            _send_to(msg, addr)


def sync_player(session):
    if not Config.LINK_OTHER_SERVER or getattr(session, "remote", False):
        return
    owner_server, owner_id = _channel_owner(session.channel_id)
    msg = _make_msg(LinkMessage.PLAYER)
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
            channel_owner_server=owner_server,
            channel_owner_id=owner_id,
            dungeon_id=session.dungeon[0],
            offline=not session.running,
        )
    )
    _broadcast(msg)


def _on_new_server(name, addr):
    _share_servers(addr)
    # 让已有邻居立即发现新增的二跳节点，并由各源服补发自己的玩家目录。
    heartbeat, _ = _make_state_heartbeat()
    _broadcast(heartbeat)
    _sync_players(addr)


def _remote_scene_event(session, action_type):
    notice = ServerSceneSyncDataNotice(status=0)
    event = notice.data.add(player_id=session.player_id).server_data.add(action_type=action_type)
    if action_type == SceneActionType.SceneActionType_ENTER:
        event.player.CopyFrom(session.scene_player)
    up_scene_action(session.scene_id, session.channel_id, notice, relay=False)


@_serialize_identity
def _add_remote_player(origin, info):
    # RemoteSession构造内会拿 _lock(_trans_id), 必须在 lock_session 之外完成
    session = RemoteSession(origin, info)
    with lock_session:
        existing = next((s for s in session_list if s.player_id == session.player_id
                         and s.running and s.logged_in), None)
        if existing is None and not info.offline:
            session_list.append(session)
    # 座位清理会读取会话快照，必须在全局会话锁之外执行。
    if existing is not None:
        with existing.scene_lock:
            was_visible = in_scene(existing, existing.scene_id, existing.channel_id)
            changed = (existing.scene_id, existing.channel_id, existing.dungeon[0]) != (
                session.scene_id, session.channel_id, session.dungeon[0])
            if was_visible and (changed or info.offline):
                from server.scene_data import release_chair
                release_chair(existing)
                _remote_scene_event(existing, SceneActionType.SceneActionType_LEAVE)
            for attr in ("player_name", "scene_id", "channel_id", "chat_channel_id",
                         "avatar_id", "badge_id", "dungeon", "running"):
                setattr(existing, attr, getattr(session, attr))
            existing.scene_player.CopyFrom(session.scene_player)
            if in_scene(existing, existing.scene_id, existing.channel_id) and (not was_visible or changed):
                _remote_scene_event(existing, SceneActionType.SceneActionType_ENTER)
        return True
    if info.offline:
        return True
    if in_scene(session, session.scene_id, session.channel_id):
        _remote_scene_event(session, SceneActionType.SceneActionType_ENTER)
    logger.info(f"Remote player {info.player_name}({info.player_id}) from {origin}")
    return True


def _process(data, addr):
    global _name
    msg = _unpack(data)
    now = time.monotonic()
    with _lock:
        # 只刷新实际收包的直连，间接收到来源节点心跳不能证明直连仍可用。
        link = _links.get(addr)
        if link is not None and link.state == CONNECTED:
            link.last_seen = now
        if msg.id in _seen_msgs:
            return
        _seen_msgs[msg.id] = time.time()
        my_name = _name

    if msg.origin == my_name:
        _send_to(_make_msg(LinkMessage.NAME_CONFLICT), addr)
        return

    if msg.type == LinkMessage.HEARTBEAT:
        if msg.has_state:
            with _lock:
                link = _links.get(addr)
                if not msg.state_version and (link is None or link.server_name != msg.origin):
                    return
                previous = _topology.get(msg.origin)
                if previous is not None and previous[0] and msg.state_version <= previous[0]:
                    return
                if previous is None and len(_topology) >= MAX_TOPOLOGY_NODES:
                    return
                reachable = _reachable_servers_locked()
                _topology[msg.origin] = (msg.state_version, set(msg.peer_names), set(msg.subs), now)
                link = _links.get(addr)
                if link is not None and link.state == CONNECTED and link.server_name == msg.origin:
                    link.peer_names = set(msg.peer_names)
                    link.subs = set(msg.subs)
                    link.subs_valid = True
                current = _reachable_servers_locked()
                departed = reachable - current
                discovered = bool(current - reachable)
            for origin in departed:
                _drop_remote_sessions(origin)
            if discovered:
                _sync_players(addr)
            # 旧版心跳只在直连使用；新版状态沿控制面传播到任意跳数。
            if msg.state_version:
                _broadcast(msg, exclude=link.server_name if link is not None else msg.origin)

    elif msg.type == LinkMessage.NAME_CONFLICT:
        with _lock:
            _name += uuid.uuid4().hex[:8]
        _send_to(_make_msg(LinkMessage.HEARTBEAT), addr)

    elif msg.type == LinkMessage.SERVERS:
        for sa in msg.addrs:
            sa_tuple = (sa.host, sa.port)
            if sa_tuple != tuple(Config.SELF_ADDR):
                _connect(sa_tuple)
        # 地址发现同时是新链路的目录同步请求，空地址列表（NAT）也必须处理。
        # 同名节点快速重连时邻居名不变，不能仅靠心跳中的新增名字触发补发。
        _sync_players(addr)
        _broadcast(msg, exclude=msg.origin)

    elif msg.type == LinkMessage.PLAYER:
        if msg.state_version:
            with _lock:
                key = (msg.origin, msg.player_info.player_id)
                if msg.state_version <= _player_versions.get(key, 0):
                    return
                _player_versions[key] = msg.state_version
        if _add_remote_player(msg.origin, msg.player_info):
            _broadcast(msg, exclude=msg.origin)

    elif msg.type == LinkMessage.DATA:
        _handle_data(msg.origin, list(msg.datas), msg.msg_id, msg.payload,
                     msg.channel_owner_server, msg.channel_owner_id, msg.player_refs)
        _relay_data(msg)


def _on_recv(conv, data):
    with _lock:
        addr = _conv_to_addr.get(conv)
    if addr is None:
        return
    try:
        _process(data, addr)
    except Exception:
        # 在网络分发边界记录错误，避免终止 KCP 更新循环。
        logger.exception(f"Error processing link message from {addr}")


def _on_dead(conv):
    with _lock:
        addr = _conv_to_addr.get(conv)
    if addr:
        _disconnect(addr, "kcp timeout", conv=conv)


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
            and len(pkt.kcp_data) <= 1400
            and get_conv(pkt.kcp_data) == pkt.conv
        )
    if ok:
        # 必须在锁外调用: input会在本线程同步触发output回调
        _kcp.input(pkt.kcp_data)


def _listen():
    while True:
        try:
            data, addr = _socket.recvfrom(65535)
        except OSError as e:
            logger.debug(f"recv error. {e}")
            time.sleep(0.05)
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
            logger.debug(f"bad packet from {addr}: {e}")


def _make_state_heartbeat():
    """携带直连列表+场景订阅的心跳"""
    global _state_version
    subs = _local_subs()
    msg = _make_msg(LinkMessage.HEARTBEAT)
    msg.has_state = True
    msg.subs.extend(subs)
    with _lock:
        _state_version = max(_state_version + 1, time.time_ns())
        msg.state_version = _state_version
        msg.peer_names.extend(
            l.server_name for l in _links.values() if l.state == CONNECTED
        )
    return msg, subs


def _maintenance():
    global _cache_dirty
    last_heartbeat = 0.0
    last_prune = 0.0
    last_subs = None
    while True:
        try:
            time.sleep(1.0)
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
                            link.queued.clear()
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

            with _lock:
                reachable = _reachable_servers_locked()
                for origin in [origin for origin, state in _topology.items() if now - state[3] > TOPOLOGY_TTL]:
                    del _topology[origin]
                departed = reachable - _reachable_servers_locked()
            for origin in departed:
                _drop_remote_sessions(origin)

            # 订阅集变化(玩家换场景/上下线)时立即发心跳, 缩短对端过滤表的滞后
            if now - last_heartbeat >= HEARTBEAT_INTERVAL or (
                last_subs is not None and _local_subs() != last_subs
            ):
                last_heartbeat = now
                msg, last_subs = _make_state_heartbeat()
                _broadcast(msg)

            if now - last_prune >= 10.0:
                last_prune = now
                t = time.time()
                with _lock:
                    for m in [
                        k for k, ts in _seen_msgs.items() if t - ts > SEEN_MSG_TTL
                    ]:
                        del _seen_msgs[m]

            with _lock:
                dirty = _cache_dirty
                _cache_dirty = False
            if dirty:
                _save_cache()
        except Exception:
            logger.exception("Link maintenance error")


def _load_cache():
    try:
        if os.path.exists(Config.LINK_POOL_CACHE):
            with open(Config.LINK_POOL_CACHE) as f:
                return [tuple(a) for a in json.load(f)]
    except (OSError, ValueError) as e:
        logger.warning(f"load link cache failed: {e}")
    return []


def _save_cache():
    with _lock:
        data = [
            list(l.addr)
            for l in _links.values()
            if l.ever_connected and l.is_public and l.addr != tuple(Config.SELF_ADDR)
        ]
    try:
        with open(Config.LINK_POOL_CACHE, "w") as f:
            json.dump(data, f)
    except OSError as e:
        logger.warning(f"save link cache failed: {e}")


def init():
    if not Config.LINK_OTHER_SERVER:
        return
    if KCP_IMPORT_FAILED:
        logger.warning("KCP import failed. Link module disabled.")
        return

    from utils import db
    local_ids = db.get_local_identity_ids()
    with _lock:
        _local_player_ids.update(local_ids)

    global _socket, _kcp
    _socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    _socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # 必须在第一次sendto前bind, 否则会占用临时端口导致对端回包到错误端口
    _socket.bind(Config.LINK_LISTEN)
    logger.info(f"Listening on {Config.LINK_LISTEN}")

    _kcp = KCPManager(output_factory=_output, on_recv=_on_recv, on_dead=_on_dead)
    _kcp.start_update_loop(interval_ms=10)

    threading.Thread(target=_listen, daemon=True, name="link-listen").start()
    threading.Thread(target=_maintenance, daemon=True, name="link-maintenance").start()

    servers = set(_load_cache()) | {tuple(s) for s in Config.LINK_POOL}
    servers.discard(tuple(Config.SELF_ADDR))
    for addr in servers:
        _connect(addr, force=True)


def rsend(msg_id, proto_msg, datas=None):
    if not Config.LINK_OTHER_SERVER:
        return
    msg = _make_msg(LinkMessage.DATA)
    if datas:
        msg.datas.extend(datas)
        index = 2 if msg_id == MsgId.ChatMsgNotice else 1
        if len(datas) > index:
            msg.channel_owner_server, msg.channel_owner_id = _channel_owner(datas[index])
    msg.msg_id = msg_id
    msg.payload = proto_msg.SerializeToString()
    if msg_id == MsgId.SendActionNotice and datas and len(datas) >= 2 and proto_msg.from_player_id:
        _record_local_action(proto_msg.from_player_id, datas[0], datas[1], proto_msg.action_id)
    elif msg_id == MsgId.SendMultipleActionCompleteNotice:
        seen = set()
        for pid in (proto_msg.from_player_id, *proto_msg.action_player_ids):
            if not pid or pid in seen:
                continue
            seen.add(pid)
            owner_server, raw_id = _player_owner(pid)
            msg.player_refs.add(
                local_id=pid,
                server_name=owner_server,
                player_id=raw_id,
            )
    # 高频的动作(1970)/位置同步(1206)只发给对该场景感兴趣的服务器;
    # 1208(含进场事件,维护全局玩家目录)和1936(聊天,漏一条就是永久丢失)不过滤
    interest = None
    if msg_id in (1970, 1206) and datas and len(datas) >= 2:
        interest = _sub_key(datas[0], datas[1])
        # 各服务器的私人频道使用本地映射号，不能拿本服编号查对端订阅。
        if msg.channel_owner_server:
            interest = None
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
        self.raw_player_id = info.player_id
        self.player_id = _trans_id(server_name, info.player_id)
        self.player_name = info.player_name
        self.scene_id = info.scene_id
        self.channel_id = _import_channel(server_name, info.channel_id,
                                          info.channel_owner_server, info.channel_owner_id)
        self.chat_channel_id = info.chat_channel_id
        self.avatar_id = info.avatar_id
        self.badge_id = info.badge_id
        self.scene_player = ScenePlayer()
        self.scene_player.ParseFromString(info.scene_player)
        self.scene_player.player_id = _trans_id(
            server_name, self.scene_player.player_id
        )
        self.pos = {}
        self.dungeon = [info.dungeon_id, 0, 0, -1]
        self.scene_lock = threading.RLock()
        self.temp_furnitures = {}
        self.temp_furniture_lock = threading.RLock()
        self.running = not info.offline
        self.verified = True
        self.logged_in = True
        self.remote = True

    def send(self, msg_id, message, packet_id, is_bin=False):
        pass
