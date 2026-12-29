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
from utils.player_identity import random_available_id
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
    SceneSitChairRsp,
    StatusCode,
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
    fashion_chair_owner,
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
# 跨服社交使用的稳定身份映射：服务器重启/重连换了临时 _name，别名保持不变。
_canonical_aliases = {}  # (稳定服务器UID, 原始玩家ID) -> 本服远程ID
_alias_canonical = {}  # 本服远程ID -> (稳定服务器UID, 原始玩家ID)
_origin_uids = {}  # 临时 server_name -> 稳定服务器UID
_origin_labels = {}  # 临时 server_name -> 服务器显示名
_uid_labels = {}  # 稳定服务器UID -> 服务器显示名
_local_player_ids = set()
_next_remote_id = 1000001
_seen_msgs = {}  # msg.id -> time (广播去重)
_topology = {}  # origin -> (state_version, neighbors, subscriptions, monotonic time)
_state_version = 0
_instance_id = uuid.uuid4().hex
_player_versions = {}  # (origin, raw_player_id) -> last applied version, including offline
_remote_chair_states = {}  # (来源节点, 原始UID) -> (场景, 消息, 来源列表, 序号)
_remote_chair_versions = {}
_lock = threading.Lock()
_identity_lock = threading.RLock()
_cache_dirty = False
_socket = None
_kcp = None
_server_uid = ""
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


def _server_label():
    return str(getattr(Config, "SERVER_NAME", "") or "").strip()


def _remember_identity_locked(origin, uid, label):
    """调用方持 _lock；登记消息/握手携带的来源服稳定身份与显示名。"""
    if not origin:
        return
    if uid:
        _origin_uids[origin] = uid
        if label:
            _uid_labels[uid] = label
    if label:
        _origin_labels[origin] = label


def _name_for_uid_locked(uid):
    """按稳定 UID 查找当前可达节点的临时 server_name；调用方持 _lock。"""
    if not uid:
        return ""
    if uid == _server_uid:
        return _name
    reachable = _reachable_servers_locked()
    for name in sorted(reachable):
        if _origin_uids.get(name) == uid:
            return name
    return ""


def _ensure_server_uid():
    """读取或首次生成稳定的本服身份；临时 _name 每次启动都会变化。"""
    global _server_uid
    configured = str(getattr(Config, "LINK_SERVER_ID", "") or "").strip()
    if configured:
        _server_uid = configured
        return _server_uid
    path = str(getattr(Config, "LINK_SERVER_ID_PATH", "") or "").strip()
    if path:
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    saved = f.read().strip()
                if saved:
                    _server_uid = saved
                    return _server_uid
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            generated = uuid.uuid4().hex
            with open(path, "w", encoding="utf-8") as f:
                f.write(generated + "\n")
            _server_uid = generated
            return _server_uid
        except OSError as e:
            logger.warning("load/save server uid failed: %s", e)
    _server_uid = uuid.uuid4().hex
    return _server_uid


def _allocate_remote_id_for_uid_locked(uid, pid):
    """用稳定身份取得（或分配）本服对外的远程别名；调用方持 _lock。"""
    key = (uid, pid)
    alias = _canonical_aliases.get(key)
    if alias is None:
        alias = _allocate_remote_id_locked()
        _canonical_aliases[key] = alias
        _alias_canonical[alias] = key
    return alias


@_serialize_identity
def alias_for_remote(server_uid, pid, server_name="", label=""):
    """分配/复用稳定的跨服别名；服务器离线时也可以凭 UID 取到同一别名。"""
    if not pid:
        return 0
    with _lock:
        if server_uid and label:
            _uid_labels[server_uid] = label
        if server_uid and server_uid == _server_uid:
            return pid
        if not server_uid:
            return 0
        alias = _allocate_remote_id_for_uid_locked(server_uid, pid)
        if server_name:
            _remote_player_ids[(server_name, pid)] = alias
            _remote_id_keys[alias] = (server_name, pid)
        elif alias not in _remote_id_keys:
            # 仅凭稳定身份预先分配（对方离线/未连上）；
            # 等收到 PLAYER 目录后用真实 server_name 覆盖。
            _remote_id_keys[alias] = ("", pid)
        return alias


def describe_remote_alias(alias):
    """解析客户端持有的远程别名，返回稳定身份和当前可见性；本地/未知返回 None。"""
    with _lock:
        pair = _alias_canonical.get(alias)
        if pair is not None:
            uid, pid = pair
            name = _name_for_uid_locked(uid)
            if not name:
                old = _remote_id_keys.get(alias)
                name = old[0] if old and old[0] else ""
            label = _uid_labels.get(uid) or _origin_labels.get(name, "")
            return {
                "server_uid": uid,
                "player_id": pid,
                "server_name": name,
                "server_label": label,
                "online": bool(name and name in _reachable_servers_locked()),
            }
        key = _remote_id_keys.get(alias)
        if key is None:
            return None
        name, pid = key
        uid = _origin_uids.get(name, "")
        label = _origin_labels.get(name, "") or _uid_labels.get(uid, "")
        return {
            "server_uid": uid,
            "player_id": pid,
            "server_name": name,
            "server_label": label,
            "online": bool(name and name in _reachable_servers_locked()),
        }


def get_server_uid():
    return _server_uid


def get_server_label():
    return _server_label()


def get_server_label_for_uid(uid):
    with _lock:
        if uid == _server_uid:
            return _server_label()
        return _uid_labels.get(uid, "")


def get_server_name_for_uid(uid):
    with _lock:
        return _name_for_uid_locked(uid)


def get_remote_brief(server_uid, player_id):
    """返回已同步远程玩家的最新 PlayerBriefInfo 字节（若目录里有）。"""
    with lock_session:
        matches = [
            s for s in session_list
            if (getattr(s, "remote", False) and getattr(s, "server_uid", "") == server_uid
                and s.raw_player_id == player_id and getattr(s, "brief_info", b""))
        ]
        matches.sort(key=lambda s: not (s.running and s.logged_in))
        if matches:
            return bytes(matches[0].brief_info)
    return b""


def update_remote_brief(server_uid, player_id, blob, player_name=None):
    """把跨服资料查询结果写回在线目录快照，供好友列表等后续读取。"""
    with lock_session:
        for s in session_list:
            if (getattr(s, "remote", False) and getattr(s, "server_uid", "") == server_uid
                    and s.raw_player_id == player_id):
                s.brief_info = bytes(blob)
                if player_name:
                    s.player_name = player_name


def is_remote_online(server_uid, player_id):
    """目标服已连上且该原始玩家当前在线。"""
    with lock_session:
        for s in session_list:
            if (getattr(s, "remote", False) and getattr(s, "server_uid", "") == server_uid
                    and s.raw_player_id == player_id and s.running and s.logged_in):
                return True
    return False


@_serialize_identity
def _trans_id(server, pid, server_uid=None):
    if not pid or server == _name:
        return pid
    with _lock:
        uid = server_uid or _origin_uids.get(server, "")
        if uid:
            alias = _allocate_remote_id_for_uid_locked(uid, pid)
            _remote_player_ids[(server, pid)] = alias
            _remote_id_keys[alias] = (server, pid)
            return alias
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
def reserve_local_player_id(player_id):
    """本服登录优先；若占用了临时别名，仅迁移远端玩家身份。"""
    with _lock:
        _local_player_ids.add(player_id)
        key = _remote_id_keys.pop(player_id, None)
        if key is None:
            return
        canonical = _alias_canonical.pop(player_id, None)
        new_id = _allocate_remote_id_locked()
        if canonical is not None:
            _canonical_aliases[canonical] = new_id
            _alias_canonical[new_id] = canonical
        if key[0]:
            _remote_player_ids[key] = new_id
        _remote_id_keys[new_id] = key
    from server import scene_data
    for actor in get_session():
        if getattr(actor, "remote", False) and actor.player_id == player_id:
            scene_data.release_chair(actor)
            notice = ServerSceneSyncDataNotice(status=0)
            notice.data.add(player_id=player_id).server_data.add(action_type=SceneActionType.SceneActionType_LEAVE)
            up_scene_action(actor.scene_id, actor.channel_id, notice, relay=False)
            actor.player_id = new_id
            actor.scene_player.player_id = new_id
    for actor in get_session():
        if getattr(actor, "remote", False) and actor.player_id == new_id:
            notice = ServerSceneSyncDataNotice(status=0)
            notice.data.add(player_id=new_id).server_data.add(
                action_type=SceneActionType.SceneActionType_ENTER).player.CopyFrom(actor.scene_player)
            up_scene_action(actor.scene_id, actor.channel_id, notice, relay=False)


@_serialize_identity
def claim_local_player_id(occupied_ids):
    """注册时原子预留真实 UID，防止账号建好但尚未登录时被分配为别名。"""
    with _lock:
        occupied = set(occupied_ids) | _local_player_ids | set(_remote_id_keys)
        occupied.update(s.player_id for s in tuple(session_list) if not getattr(s, "remote", False))
        player_id = random_available_id(occupied)
        _local_player_ids.add(player_id)
        return player_id


def is_remote_player_id(player_id):
    with _lock:
        return player_id in _remote_id_keys


@_serialize_identity
def _resolve_multi_action_players(scene_id, channel_id, rsp, player_servers):
    """按归属和原始 UID 还原同场景频道的在线参与者；不创建别名。"""
    player_ids = (rsp.from_player_id, *rsp.action_player_ids)
    if not rsp.action_player_ids or len(player_servers) != len(player_ids):
        return None
    scene_sessions = [s for s in get_session() if in_scene(s, scene_id, channel_id)]
    local_ids = {
        s.player_id for s in scene_sessions if not getattr(s, "remote", False)
    }
    remote_ids = {
        s.player_id for s in scene_sessions if getattr(s, "remote", False)
    }
    mapped = []
    with _lock:
        for server, pid in zip(player_servers, player_ids):
            if not server or not pid:
                return None
            if server == _name:
                if pid not in local_ids:
                    return None
                mapped.append(pid)
            else:
                alias = _remote_player_ids.get((server, pid))
                if alias not in remote_ids:
                    return None
                mapped.append(alias)
    return mapped[0], mapped[1:]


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
        server_uid=_server_uid, server_label=_server_label(),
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


def _data_plan_locked(origin, targets, parents=None):
    parents = dict(_route_tree_locked(origin) if parents is None else parents)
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
    first_hops = {}
    for target in sorted(targets - {_name, origin}):
        hop = target
        path = []
        while hop in parents and parents[hop] not in (None, _name):
            cached = first_hops.get(hop)
            if cached is not None:
                hop = cached
                break
            path.append(hop)
            hop = parents[hop]
        if hop in parents and parents[hop] == _name:
            first_hops[hop] = hop
            for node in reversed(path):
                first_hops[node] = hop
            plan.setdefault(hop, []).append(target)
    return [(peer.conv, [target for target in plan[peer.server_name] if target != peer.server_name])
            for peer in _links.values() if peer.state == CONNECTED and peer.server_name in plan]


@_serialize_identity
def _drop_remote_sessions(name):
    with _lock:
        for key in tuple(_remote_chair_states):
            if key[0] == name:
                del _remote_chair_states[key]
        for key in tuple(_remote_chair_versions):
            if key[0] == name:
                del _remote_chair_versions[key]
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
    if neg.server_name and (neg.server_uid or neg.server_label):
        with _lock:
            _remember_identity_locked(neg.server_name, neg.server_uid, neg.server_label)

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


def _make_msg(mtype, *, versioned=False):
    """versioned只复用state_version排序状态，不改变互联协议版本。"""
    global _state_version
    with _lock:
        msg = LinkMessage(
            id=uuid.uuid4().hex, origin=_name, type=mtype,
            origin_uid=_server_uid, origin_label=_server_label(),
        )
        if mtype == LinkMessage.PLAYER or versioned:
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
        parents = _route_tree_locked(_name)
        targets = set(parents) - {_name}
        if interest is not None:
            for peer in _links.values():
                if (peer.state == CONNECTED and peer.subs_valid and peer.server_name not in _topology
                        and interest not in peer.subs):
                    targets.discard(peer.server_name)
            for origin, state in _topology.items():
                if interest not in state[2]:
                    targets.discard(origin)
        plan = _data_plan_locked(_name, targets, parents)
    _send_data_plan(msg, plan)


def _relay_data(msg):
    """沿同一来源树继续转发最终目标，避免环路及多路径重复。"""
    with _lock:
        plan = _data_plan_locked(msg.origin, set(msg.relay_to))
    _send_data_plan(msg, plan)


def _handle_data(origin, datas, mid, payload, player_servers=(), state_version=0):
    expected = 3 if mid == MsgId.ChatMsgNotice else 2
    if len(datas) != expected:
        logger.warning("Invalid scene scope from %s for message %s: %r", origin, mid, datas)
        return
    datas = list(datas)
    if mid == MsgId.SceneSitChairRsp:
        _receive_chair_state(origin, datas, SceneSitChairRsp.FromString(payload),
                             player_servers, state_version)
    elif mid == MsgId.SendActionNotice:
        rsp = SendActionNotice()
        rsp.ParseFromString(payload)
        rsp.from_player_id = _trans_id(origin, rsp.from_player_id)
        up_action(datas[0], datas[1], rsp)
    elif mid == MsgId.ServerSceneSyncDataNotice:
        rsp = ServerSceneSyncDataNotice()
        rsp.ParseFromString(payload)
        remote_sessions = {
            s.player_id: s for s in get_session() if getattr(s, "remote", False)
        }
        for d in rsp.data:
            d.player_id = _trans_id(origin, d.player_id)
            for sd in d.server_data:
                if sd.player.player_id:
                    sd.player.player_id = _trans_id(origin, sd.player.player_id)
                s = remote_sessions.get(d.player_id)
                if s is None:
                    continue
                # 位置/副本归属只由 PLAYER 目录更新，排队到达的旧事件不能
                # 把已切换的玩家重新放回旧场景。
                if (sd.action_type in (
                        SceneActionType.SceneActionType_ENTER,
                        SceneActionType.SceneActionType_UPDATE_FASHION,
                        SceneActionType.SceneActionType_UPDATE_TEAM,
                    ) and sd.player.player_id
                        and in_scene(s, datas[0], datas[1])):
                    from server import scene_data
                    had_chair = scene_data.has_fashion_chair(s)
                    s.scene_player.CopyFrom(sd.player)
                    if had_chair and not scene_data.has_fashion_chair(s):
                        scene_data.release_fashion_chair_passengers(s)
                elif (sd.action_type == SceneActionType.SceneActionType_UPDATA_PET
                        and in_scene(s, datas[0], datas[1])):
                    with s.scene_lock:
                        s.scene_player.pet_item_id = sd.player.pet_item_id
                        s.scene_player.pet_name = sd.player.pet_name
        up_scene_action(datas[0], datas[1], rsp, relay=False)
    elif mid == MsgId.ChatMsgNotice:
        rsp = ChatMsgNotice()
        rsp.ParseFromString(payload)
        rsp.msg.player_id = _trans_id(origin, rsp.msg.player_id)
        up_chat_msg(datas[0], datas[1], datas[2], rsp)
    elif mid == MsgId.SceneInterActionPlayStatusNotice:
        rsp = SceneInterActionPlayStatusNotice()
        rsp.ParseFromString(payload)
        rsp.player_id = _trans_id(origin, rsp.player_id)
        broadcast_scene(datas[0], datas[1], MsgId.SceneInterActionPlayStatusNotice, rsp)
    elif mid == MsgId.SendMultipleActionCompleteNotice:
        rsp = SendMultipleActionCompleteNotice()
        rsp.ParseFromString(payload)
        resolved = _resolve_multi_action_players(datas[0], datas[1], rsp, player_servers)
        if resolved is None:
            logger.warning("Invalid player ownership from %s for message %s", origin, mid)
            return
        rsp.from_player_id, ids = resolved
        del rsp.action_player_ids[:]
        rsp.action_player_ids.extend(ids)
        broadcast_scene(datas[0], datas[1], MsgId.SendMultipleActionCompleteNotice, rsp)
    elif mid == MsgId.PlayMusicNoteRsp:
        rsp = PlayMusicNoteRsp.FromString(payload)
        rsp.player_id = _trans_id(origin, rsp.player_id)
        broadcast_scene(datas[0], datas[1], MsgId.PlayMusicNoteRsp, rsp)
    elif mid == MsgId.PlayerSceneSyncDataNotice:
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
            if (link.state == CONNECTED and link.is_public and link.addr != addr
                    and not link.addr[0].startswith("127.")):
                msg.addrs.add(host=link.addr[0], port=link.addr[1])
    if Config.SELF_ADDR_IS_PUBLIC and not Config.SELF_ADDR[0].startswith("127."):
        msg.addrs.add(host=Config.SELF_ADDR[0], port=Config.SELF_ADDR[1])
    _send_to(msg, addr)


def _player_info(session):
    info = PlayerInfo(
        player_id=session.player_id, player_name=session.player_name,
        scene_id=session.scene_id, channel_id=session.channel_id,
        chat_channel_id=session.chat_channel_id, avatar_id=session.avatar_id,
        badge_id=session.badge_id, scene_player=session.scene_player.SerializeToString(),
        dungeon_id=session.dungeon[0], offline=not session.running,
        server_uid=_server_uid, server_label=_server_label(),
    )
    # 完整玩家名片随目录同步，供其他服的好友列表/资料卡展示；失败不影响在线目录。
    try:
        from utils.pb_create import make_PlayerBriefInfo
        brief = make_PlayerBriefInfo(session.player_id)
        brief.is_online = bool(session.running)
        info.brief_info = brief.SerializeToString()
    except Exception:
        logger.debug("build player brief for link failed: %s", session.player_id, exc_info=True)
    return info


def _sync_players(addr):
    for s in get_session():
        if not getattr(s, "remote", False):
            msg = _make_msg(LinkMessage.PLAYER)
            msg.player_info.CopyFrom(_player_info(s))
            _send_to(msg, addr)
            sync_chair(s)


def sync_player(session):
    if not Config.LINK_OTHER_SERVER or getattr(session, "remote", False):
        return
    msg = _make_msg(LinkMessage.PLAYER)
    msg.player_info.CopyFrom(_player_info(session))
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


def _remote_chair_event(session, previous=None):
    chair = getattr(session, "seated_chair", None)
    if chair == previous:
        return
    # 换座位也先解除旧关系，避免客户端同时保留两张椅子上的同一玩家。
    for seat, sitting in ((previous, False), (chair, True)):
        if seat is None:
            continue
        notice = SceneSitChairRsp(status=StatusCode.StatusCode_OK, player_id=session.player_id,
                                 chair_id=seat[2], seat_id=seat[3], is_sit=sitting)
        broadcast_scene(seat[0], seat[1], MsgId.SceneSitChairRsp, notice, source=session)


def sync_chair(session):
    """复用动作的DATA通道回放完整座位状态；不扩展互联协议。"""
    if (not Config.LINK_OTHER_SERVER or getattr(session, "remote", False)
            or not in_scene(session, session.scene_id, session.channel_id)):
        return
    notice = SceneSitChairRsp(status=StatusCode.StatusCode_OK, player_id=session.player_id)
    seat = getattr(session, "seated_chair", None)
    if seat and seat[:2] == (session.scene_id, session.channel_id):
        notice.chair_id, notice.seat_id, notice.is_sit = seat[2], seat[3], True
    rsend(MsgId.SceneSitChairRsp, notice, [session.scene_id, session.channel_id])


def chair_released(session):
    """回收或离场清除座位缓存，本服乘客同时广播站起状态。"""
    if getattr(session, "remote", False):
        with _lock:
            key = (session.server_name, session.raw_player_id)
            state = _remote_chair_states.get(key)
            if state is not None and state[0] == (session.scene_id, session.channel_id):
                del _remote_chair_states[key]
    else:
        sync_chair(session)


def _apply_remote_chair_state(session, *, reset=False):
    previous = getattr(session, "seated_chair", None)
    if reset:
        session.seated_chair = None
    key = (session.server_name, session.raw_player_id)
    with _lock:
        state = _remote_chair_states.get(key)
    if state is not None:
        scope, notice, owners, version = state
        if scope == (session.scene_id, session.channel_id) and in_scene(session, *scope):
            chair_id = notice.chair_id
            owner_id = fashion_chair_owner(chair_id)
            if owner_id is not None:
                owner_id = _trans_id(owners[1], owner_id)
                from server import scene_data
                owner = next((other for other in get_session()
                              if other.player_id == owner_id and in_scene(other, *scope)), None)
                if owner is None or not scene_data.has_fashion_chair(owner):
                    session.seated_chair = None
                    _remote_chair_event(session, previous)
                    return
                chair_id = 100000000000 + owner_id * 1000 + 22
            session.seated_chair = (*scope, chair_id, notice.seat_id) if notice.is_sit else None
            if notice.is_sit:
                session.seated_vehicle = None
        elif reset and version <= _player_versions.get(key, 0):
            with _lock:
                _remote_chair_states.pop(key, None)
    _remote_chair_event(session, previous)


def _retry_remote_chairs(owner):
    """椅子主人目录可能晚于乘坐消息到达；目录补齐后再核对同场景关系。"""
    with _lock:
        waiting = [(key, state) for key, state in _remote_chair_states.items()
                   if state[1].is_sit and state[2][1] == owner.server_name
                   and fashion_chair_owner(state[1].chair_id) == owner.raw_player_id]
    if not waiting:
        return
    sessions = {(other.server_name, other.raw_player_id): other for other in get_session()
                if getattr(other, "remote", False)}
    for key, _state in waiting:
        rider = sessions.get(key)
        if rider is not None and rider is not owner:
            with rider.scene_lock:
                _apply_remote_chair_state(rider)


@_serialize_identity
def _receive_chair_state(origin, datas, notice, owners, version):
    if (notice.status != StatusCode.StatusCode_OK or not notice.player_id
            or len(owners) != 2 or owners[0] != origin):
        return
    if notice.is_sit and fashion_chair_owner(notice.chair_id) is not None and not owners[1]:
        return
    key = (origin, notice.player_id)
    with _lock:
        if version <= _remote_chair_versions.get(key, -1):
            return
        _remote_chair_versions[key] = version
        _remote_chair_states[key] = (tuple(datas), notice, tuple(owners), version)
    actor = next((other for other in get_session()
                  if getattr(other, "remote", False) and other.server_name == origin
                  and other.raw_player_id == notice.player_id), None)
    if actor is not None:
        with actor.scene_lock:
            _apply_remote_chair_state(actor)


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
            if changed or info.offline:
                with _lock:
                    key = (origin, info.player_id)
                    _remote_chair_versions[key] = max(_remote_chair_versions.get(key, 0),
                                                      _player_versions.get(key, 0))
            if was_visible and (changed or info.offline):
                from server.scene_data import release_chair
                release_chair(existing)
                _remote_scene_event(existing, SceneActionType.SceneActionType_LEAVE)
            for attr in ("player_name", "scene_id", "channel_id", "chat_channel_id",
                         "avatar_id", "badge_id", "dungeon", "running",
                         "server_uid", "server_label", "brief_info"):
                setattr(existing, attr, getattr(session, attr))
            from server import scene_data
            had_chair = scene_data.has_fashion_chair(existing)
            existing.scene_player.CopyFrom(session.scene_player)
            if had_chair and not scene_data.has_fashion_chair(existing):
                scene_data.release_fashion_chair_passengers(existing)
            if in_scene(existing, existing.scene_id, existing.channel_id) and (not was_visible or changed):
                _remote_scene_event(existing, SceneActionType.SceneActionType_ENTER)
            _apply_remote_chair_state(existing, reset=changed or info.offline)
        _retry_remote_chairs(existing)
        return True
    if info.offline:
        return True
    if in_scene(session, session.scene_id, session.channel_id):
        _remote_scene_event(session, SceneActionType.SceneActionType_ENTER)
        _apply_remote_chair_state(session)
        _retry_remote_chairs(session)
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
    with _lock:
        _remember_identity_locked(msg.origin, msg.origin_uid, msg.origin_label)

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
                # 各节点观察到的断路时序不同；本服目录被清理后，来源服可能
                # 从未丢失本服路由。请求来源服补发，不能只发送自己的目录。
                _send_to(_make_msg(LinkMessage.SERVERS), addr)
            # 旧版心跳只在直连使用；新版状态沿控制面传播到任意跳数。
            if msg.state_version:
                _broadcast(msg, exclude=link.server_name if link is not None else msg.origin)

    elif msg.type == LinkMessage.NAME_CONFLICT:
        with _lock:
            _name += uuid.uuid4().hex[:8]
        _send_to(_make_msg(LinkMessage.HEARTBEAT), addr)

    elif msg.type == LinkMessage.SERVERS:
        # 环回地址只对发布节点自身有效，不能用于发现或继续转发。
        for index in range(len(msg.addrs) - 1, -1, -1):
            if msg.addrs[index].host.startswith("127."):
                del msg.addrs[index]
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
                     msg.player_servers, msg.state_version)
        _relay_data(msg)
    elif msg.type == LinkMessage.SOCIAL:
        if not msg.HasField("social") or not msg.social.to_server_uid:
            return
        if msg.social.to_server_uid != _server_uid:
            _relay_social(msg)
            return
        from network import social_link
        social_link.handle_incoming(msg.social, msg.origin, msg.origin_uid)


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
    _ensure_server_uid()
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
    msg = _make_msg(LinkMessage.DATA, versioned=msg_id == MsgId.SceneSitChairRsp)
    if datas:
        msg.datas.extend(datas)
    msg.msg_id = msg_id
    if msg_id == MsgId.SendMultipleActionCompleteNotice:
        notice = SendMultipleActionCompleteNotice()
        notice.CopyFrom(proto_msg)
        with _lock:
            owners = [_remote_id_keys.get(pid, (_name, pid))
                      for pid in (notice.from_player_id, *notice.action_player_ids)]
        msg.player_servers.extend(server for server, _ in owners)
        notice.from_player_id = owners[0][1]
        del notice.action_player_ids[:]
        notice.action_player_ids.extend(pid for _, pid in owners[1:])
        proto_msg = notice
    elif msg_id == MsgId.SceneSitChairRsp:
        notice = SceneSitChairRsp()
        notice.CopyFrom(proto_msg)
        owner_id = fashion_chair_owner(notice.chair_id) if notice.is_sit else None
        with _lock:
            rider_server, rider_id = _remote_id_keys.get(notice.player_id, (_name, notice.player_id))
            owner_server, raw_owner = _remote_id_keys.get(owner_id, (_name, owner_id))
        msg.player_servers.extend((rider_server, owner_server if owner_id is not None else ""))
        notice.player_id = rider_id
        if owner_id is not None:
            notice.chair_id = 100000000000 + raw_owner * 1000 + 22
        proto_msg = notice
    msg.payload = proto_msg.SerializeToString()
    # 高频的动作和位置同步只发给对该场景感兴趣的服务器；
    # 场景事件(含进场事件,维护全局玩家目录)和聊天不过滤。
    interest = None
    if msg_id in (MsgId.SendActionNotice, MsgId.PlayerSceneSyncDataNotice) and datas and len(datas) >= 2:
        interest = _sub_key(datas[0], datas[1])
    _broadcast_data(msg, interest)


def _relay_social(msg):
    """SOCIAL 定向消息：按当前节点到最终目标的最短路径继续转发。"""
    targets = set(msg.relay_to)
    if not targets:
        return
    with _lock:
        plan = _data_plan_locked(_name, targets)
    if plan:
        _send_data_plan(msg, plan)


def send_social(envelope):
    """沿当前互联拓扑发送一条跨服社交消息；目标服不可达返回 False。"""
    if not Config.LINK_OTHER_SERVER or _socket is None or _kcp is None:
        return False
    target_uid = envelope.to_server_uid
    if not target_uid:
        return False
    with _lock:
        target_name = _name_for_uid_locked(target_uid)
    if not target_name:
        return False
    msg = _make_msg(LinkMessage.SOCIAL)
    msg.social.CopyFrom(envelope)
    msg.relay_to.append(target_name)
    with _lock:
        plan = _data_plan_locked(_name, {target_name})
    if not plan:
        return False
    _send_data_plan(msg, plan)
    return True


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
        self.server_uid = info.server_uid or _origin_uids.get(server_name, "")
        self.server_label = (
            info.server_label or _origin_labels.get(server_name, "")
            or _uid_labels.get(self.server_uid, "")
        )
        self.brief_info = bytes(info.brief_info or b"")
        self.player_id = _trans_id(server_name, info.player_id, self.server_uid)
        self.player_name = info.player_name
        self.scene_id = info.scene_id
        # 所有世界和花园均按原始频道号互通；只有玩家身份需要映射。
        self.channel_id = info.channel_id
        self.chat_channel_id = info.chat_channel_id
        self.avatar_id = info.avatar_id
        self.badge_id = info.badge_id
        self.scene_player = ScenePlayer()
        self.scene_player.ParseFromString(info.scene_player)
        self.scene_player.player_id = _trans_id(
            server_name, self.scene_player.player_id, self.server_uid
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
        self.seated_chair = None
        self.seated_vehicle = None

    def send(self, msg_id, message, packet_id, is_bin=False):
        pass
