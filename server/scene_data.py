import logging
import queue
import threading
from collections import defaultdict
from contextlib import nullcontext
from typing import Any, Dict, Optional, List

from utils.res_loader import find_row

logger = logging.getLogger(__name__)

_scene: Dict[int, Dict[int, Dict[int, List[Any]]]] = defaultdict(lambda: defaultdict(dict))
_action: List = []
_scene_action: Dict[int, Dict[int, List]] = defaultdict(lambda: defaultdict(list))
_chat_msg: List = []
_session_list: List = []
_rec_list: List = []

# 动作广播按 (scene_id, channel_id) 分片。每个分片只有一个消费者，
# 因此同一频道内的动作顺序稳定，不同频道可以并行处理。
_action_queues: List[queue.Queue] = []
_action_workers: List[threading.Thread] = []
_action_consumer = None
_action_worker_count = 0
_action_dispatch_lock = threading.Lock()
_action_dispatch_stopping = False
_ACTION_STOP = object()

lock_scene = threading.Lock()
lock_action = threading.Lock()
lock_scene_action = threading.Lock()
lock_chat_msg = threading.Lock()
lock_session = threading.Lock()
lock_rec_list = threading.Lock()
lock_chair = threading.RLock()
HOT_CHANNEL_CAPACITY = 30


def hottest_channel(session, scene_id: int) -> int:
    """按在线人数选未满 30 人的最热频道，否则从 1 查找；允许并发时轻微超限。"""
    players = defaultdict(set)
    with lock_session:
        sessions = list(_session_list)
    for other in sessions:
        dungeon = getattr(other, "dungeon", None)
        if (other.player_id == session.player_id
                or not other.running
                or not other.logged_in
                or (dungeon and dungeon[0])
                or other.scene_id != scene_id
                or other.channel_id <= 0):
            continue
        # 花园的 UID 频道属于私人空间，不纳入热门推荐。
        if scene_id == 9999 and other.channel_id > 1000000:
            continue
        players[other.channel_id].add(other.player_id)
    candidates = [channel for channel, members in players.items()
                  if len(members) < HOT_CHANNEL_CAPACITY]
    if candidates:
        return min(candidates, key=lambda channel: (
            -len(players[channel]),
            0 if (scene_id, channel) == (session.scene_id, session.channel_id) else 1,
            channel,
        ))
    # 已有频道全满或场景无人时，从 1 开始找第一个有空位的公共频道。
    channel = 1
    while len(players.get(channel, ())) >= HOT_CHANNEL_CAPACITY:
        channel += 1
    return channel


def fashion_chair_owner(chair_id):
    """实包腰饰座位 ID = 100000000000 + 穿戴者 UID * 1000 + 22。"""
    if chair_id < 100000000000:
        return None
    encoded = chair_id - 100000000000
    owner_id, part = encoded // 1000, encoded % 1000
    return owner_id if owner_id and part == 22 else None


def has_fashion_chair(session):
    """当前出场角色穿戴了可坐腰饰，如友情的重量。"""
    item_id = session.scene_player.team.char1.outfit_preset.pend_pelvis
    row = find_row("Fashion", "fashion_info", item_id) if item_id else None
    return bool(row and row.get("is_can_sit") == 1)


def release_fashion_chair_passengers(session):
    """腰饰卸下或穿戴者离场时，解除直接乘坐关系；上层仍可独立叠坐。"""
    with lock_chair:
        for other in get_scene_sessions(session.scene_id, session.channel_id):
            seat = getattr(other, "seated_chair", None)
            if (seat and seat[:2] == (session.scene_id, session.channel_id)
                    and fashion_chair_owner(seat[2]) == session.player_id):
                other.seated_chair = None
                from network.remote_link import chair_released
                chair_released(other)


def chair_occupied(scene_id, channel_id, chair_id, seat_id, exclude=None):
    """调用方持座位锁；只检查同场景频道中仍在线的玩家。"""
    seat = (scene_id, channel_id, chair_id, seat_id)
    return any(
        session.player_id != exclude and getattr(session, "seated_chair", None) == seat
        for session in get_scene_sessions(scene_id, channel_id)
    )


def release_chair(session):
    with lock_chair:
        session.seated_chair = None
        session.seated_vehicle = None
        release_vehicle_passengers(session)
        release_fashion_chair_passengers(session)
        from network.remote_link import chair_released
        chair_released(session)


def release_vehicle_passengers(session):
    """载具消失、切换或离开场景时，清除仍在线的乘客座位。"""
    with lock_chair:
        for other in get_scene_sessions(session.scene_id, session.channel_id):
            seat = getattr(other, "seated_vehicle", None)
            if seat and seat[:3] == (session.scene_id, session.channel_id, session.player_id):
                other.seated_vehicle = None


def get_session():
    session_tmp = []
    with lock_session:
        for session in _session_list:
            if session.logged_in and session.running:
                session_tmp.append(session)
        return session_tmp


def get_verified_sessions():
    """获取已通过认证且连接仍存活的玩家会话快照。"""
    with lock_session:
        return [
            session
            for session in _session_list
            if session.verified and session.running and session.player_id
        ]


def get_recorder(scene_id: int, channel_id: int) -> Optional[Any]:
    with lock_scene:
        sc = _scene.get(scene_id)
        if not sc:
            return {}
        ch = sc.get(channel_id)
        if not ch:
            return {}
        return {player_id: records[-1] for player_id, records in ch.items()}


def up_recorder(scene_id: int, channel_id: int, player_id: int, rec_data: Any) -> None:
    with lock_scene:
        with lock_rec_list:
            records = _scene[scene_id][channel_id].setdefault(player_id, [])
            # data_lst 本身也携带带帧号的命令；完整记录按接收顺序广播。
            records.append(rec_data)
            rec = (scene_id, channel_id)
            if rec not in _rec_list:
                _rec_list.append(rec)


def up_action(scene_id: int, channel_id: int, msg) -> None:
    with _action_dispatch_lock:
        if _action_queues and not _action_dispatch_stopping:
            _action_queues[_action_shard(scene_id, channel_id)].put(
                (scene_id, channel_id, msg)
            )
        else:
            # worker 尚未启动时保留旧队列语义，启动时会转移这些消息。
            with lock_action:
                _action.append([scene_id, channel_id, msg])


def _action_shard(scene_id: int, channel_id: int) -> int:
    """返回动作键对应的固定分片。不要使用进程随机化的 hash。"""
    return ((int(scene_id) * 2654435761) ^ int(channel_id)) % _action_worker_count


def start_action_workers(consumer, worker_count: int) -> None:
    """启动动作广播分片 worker，并转移启动前积压的动作。"""
    global _action_consumer, _action_worker_count, _action_dispatch_stopping
    worker_count = max(1, int(worker_count))
    with _action_dispatch_lock:
        if _action_workers:
            return
        _action_consumer = consumer
        _action_worker_count = worker_count
        _action_dispatch_stopping = False
        _action_queues[:] = [queue.Queue() for _ in range(worker_count)]
        with lock_action:
            pending = list(_action)
            _action.clear()
        for item in pending:
            _action_queues[_action_shard(item[0], item[1])].put(tuple(item))
        for index in range(worker_count):
            worker = threading.Thread(
                target=_action_worker,
                args=(index,),
                daemon=True,
                name=f"action-sync-{index}",
            )
            _action_workers.append(worker)
            worker.start()


def _action_worker(index: int) -> None:
    action_queue = _action_queues[index]
    while True:
        item = action_queue.get()
        try:
            if item is _ACTION_STOP:
                return
            with _action_dispatch_lock:
                consumer = _action_consumer
            if consumer is not None:
                consumer(*item)
        except Exception:
            logger.exception("Action sync worker failed for item %r", item)
        finally:
            action_queue.task_done()


def stop_action_workers(drain: bool = False) -> None:
    """停止动作 worker。关闭流程默认丢弃尚未发送的广播。"""
    global _action_dispatch_stopping, _action_consumer, _action_worker_count
    with _action_dispatch_lock:
        if not _action_workers:
            return
        _action_dispatch_stopping = True
        workers = list(_action_workers)
        queues = list(_action_queues)
    if drain:
        for action_queue in queues:
            action_queue.join()
    else:
        for action_queue in queues:
            while True:
                try:
                    action_queue.get_nowait()
                except queue.Empty:
                    break
                action_queue.task_done()
    with _action_dispatch_lock:
        for action_queue in queues:
            action_queue.put(_ACTION_STOP)
    for worker in workers:
        worker.join(timeout=2.0)
    alive = any(worker.is_alive() for worker in workers)
    with _action_dispatch_lock:
        if alive:
            return
        _action_workers.clear()
        _action_queues.clear()
        _action_consumer = None
        _action_worker_count = 0


def scene_lock(session):
    """保护目的地切换与场景消息入发送队列之间的边界。"""
    lock = getattr(session, "scene_lock", None)
    return lock if lock is not None else nullcontext()


def in_scene(session, scene_id: int, channel_id: int) -> bool:
    dungeon = getattr(session, "dungeon", None)
    return (
        session.running and session.logged_in
        and not (dungeon and dungeon[0])
        and session.scene_id == scene_id and session.channel_id == channel_id
    )


def get_scene_sessions(scene_id: int, channel_id: int) -> List[Any]:
    """获取指定场景频道的在线会话快照，避免广播线程持有全局会话锁发送数据。"""
    with lock_session:
        return [
            session
            for session in _session_list
            if in_scene(session, scene_id, channel_id)
        ]


def send_scene(session, scene_id, channel_id, msg_id, notice, *, prepared=None):
    """发送前再次核对接收者，切场景响应之后不允许旧场景消息入队。"""
    with scene_lock(session):
        if in_scene(session, scene_id, channel_id) and not getattr(session, "remote", False):
            if prepared is not None and callable(getattr(session, "send_encoded", None)):
                data, flag = prepared
                session.send_encoded(msg_id, data, 0, flag)
            else:
                session.send(msg_id, notice, 0)


def broadcast_scene(scene_id, channel_id, msg_id, notice, *, source=None, exclude=None):
    """场景广播统一按二元组隔离；副本内的玩家既不发送也不接收外部场景消息。"""
    if source is not None and not in_scene(source, scene_id, channel_id):
        return
    targets = [session for session in get_scene_sessions(scene_id, channel_id)
               if session.player_id != exclude]
    encoder = next((session.prepare_packet for session in targets
                    if callable(getattr(session, "prepare_packet", None))), None)
    prepared = encoder(notice) if encoder is not None else None
    for session in targets:
        send_scene(session, scene_id, channel_id, msg_id, notice, prepared=prepared)


def up_scene_action(scene_id: int, channel_id: int, action: Any, *, source=None, relay=True) -> None:
    with lock_scene_action:
        queued = (action, source) if source is not None else action
        if not relay:
            queued = (action, source, False)
        _scene_action[scene_id][channel_id].append(queued)


def up_chat_msg(chat_channel_id: int, scene_id: int, channel_id: int, notice) -> None:
    with lock_chat_msg:
        _chat_msg.append([chat_channel_id, scene_id, channel_id, notice])


def get_scene_id(player_id: int) -> Optional[int]:
    return 9999
    with lock_scene:
        for scene_id, channels in _scene.items():
            for channel_id, players in channels.items():
                if player_id in players:
                    return scene_id
    return 9999


def get_channel_id(player_id: int) -> Optional[int]:
    return 1
    with lock_scene:
        for scene_id, channels in _scene.items():
            for channel_id, players in channels.items():
                if player_id in players:
                    return channel_id
    return 9999


def get_scene_player(scene_id, channel_id):
    players = []
    for session in get_scene_sessions(scene_id, channel_id):
        with scene_lock(session):
            if in_scene(session, scene_id, channel_id):
                player = type(session.scene_player)()
                player.CopyFrom(session.scene_player)
                players.append(player)
    return players
