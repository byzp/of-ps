import logging
import math
import pickle
import queue
import threading
import time
from collections import OrderedDict, defaultdict
from google.protobuf.message import DecodeError
from typing import Any, Dict, Optional, List

logger = logging.getLogger(__name__)

_scene: Dict[int, Dict[int, Dict[int, Any]]] = defaultdict(lambda: defaultdict(dict))
_scene_snapshot: Dict[int, Dict[int, Dict[int, Any]]] = defaultdict(lambda: defaultdict(dict))
_action: List = []
_scene_action: Dict[int, Dict[int, List]] = defaultdict(lambda: defaultdict(list))
_chat_msg: List = []
_chat_event_keys = OrderedDict()
_CHAT_DEDUPE_MAX = 4096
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

_LOCATION_NS = "player_location"
_LOCATION_KEY = "last"
_LOCATION_SAVE_INTERVAL = 2.0
_last_location_save = {}


def _known_scene_ids():
    from config import Config
    from utils.res_loader import res

    known = {Config.TUTORIAL_SCENE_ID, 9999}
    for scene_ids in Config.WORLD_SCENES.values():
        known.update(int(scene_id) for scene_id in scene_ids)
    scene_rows = res.get("Scene", {}).get("scene", {}).get("datas", ())
    known.update(
        int(row["i_d"])
        for row in scene_rows
        if isinstance(row, dict) and row.get("i_d")
    )
    section = res.get("ScenesConfigAsset", {}).get("Scenes", ())
    scene_assets = section.get("datas", ()) if isinstance(section, dict) else section
    if isinstance(scene_assets, (list, tuple)):
        known.update(
            int(row["ID"])
            for row in scene_assets
            if isinstance(row, dict) and row.get("ID")
        )
    return known


def valid_location(scene_id, channel_id):
    """场景/频道只能来自服务端配置, 不接受持久化层中的任意正整数。"""
    if (
        isinstance(scene_id, bool)
        or isinstance(channel_id, bool)
        or not isinstance(scene_id, int)
        or not isinstance(channel_id, int)
        or not 0 < scene_id <= 0xFFFFFFFF
        or not 0 < channel_id <= 0xFFFFFFFF
    ):
        return False
    return scene_id in _known_scene_ids()


def save_session_location(session, force=False):
    if not valid_location(session.scene_id, session.channel_id):
        return False
    now = time.monotonic()
    previous = _last_location_save.get(session.player_id, 0.0)
    if not force and now - previous < _LOCATION_SAVE_INTERVAL:
        return True
    position = session.pos.get(session.scene_id)
    rotation = session.scene_player.team.char1.rot
    payload = {
        "scene_id": int(session.scene_id),
        "channel_id": int(session.channel_id),
        "position": position.SerializeToString() if position is not None else b"",
        "rotation": rotation.SerializeToString() if rotation is not None else b"",
    }
    import utils.db as db
    db.set_kv(session.player_id, _LOCATION_NS, _LOCATION_KEY, pickle.dumps(payload))
    _last_location_save[session.player_id] = now
    return True


def load_session_location(player_id):
    import utils.db as db
    raw = db.get_kv(player_id, _LOCATION_NS, _LOCATION_KEY)
    if not raw:
        return None
    try:
        payload = pickle.loads(raw)
        if not isinstance(payload, dict):
            return None
        scene_id = payload["scene_id"]
        channel_id = payload["channel_id"]
        if not valid_location(scene_id, channel_id):
            return None
        return payload
    except (KeyError, TypeError, ValueError, pickle.UnpicklingError, EOFError):
        return None


def restore_session_location(session):
    payload = load_session_location(session.player_id)
    if not payload:
        return False
    from proto.net_pb2 import Vector3
    scene_id = payload["scene_id"]
    channel_id = payload["channel_id"]
    position = Vector3()
    rotation = Vector3()
    try:
        position.ParseFromString(payload.get("position", b""))
        rotation.ParseFromString(payload.get("rotation", b""))
    except (DecodeError, TypeError):
        return False
    for vector in (position, rotation):
        if not all(math.isfinite(value) for value in (vector.x, vector.y, vector.z)):
            return False
    # 全部验证成功后才修改会话, 损坏记录不会把玩家留在一个半恢复的场景。
    session.scene_id = scene_id
    session.channel_id = channel_id
    if position.SerializeToString():
        session.pos[scene_id] = position
        session.scene_player.team.char1.pos.CopyFrom(position)
    if rotation.SerializeToString():
        session.scene_player.team.char1.rot.CopyFrom(rotation)
    from proto.net_pb2 import CharacterRecorderData, PlayerRecorderData

    recorder = PlayerRecorderData()
    character = recorder.char_recorder_data_lst.add()
    character.char_id = 1
    character.pos.CopyFrom(position)
    character.rot.CopyFrom(rotation)
    up_recorder(scene_id, channel_id, session.player_id, recorder)
    return True


def get_session():
    session_tmp = []
    with lock_session:
        for session in _session_list:
            if session.logged_in and session.running:
                session_tmp.append(session)
        return session_tmp


def get_recorder(scene_id: int, channel_id: int) -> Optional[Any]:
    with lock_scene:
        sc = _scene.get(scene_id)
        if not sc:
            return {}
        ch = sc.get(channel_id)
        if not ch:
            return {}
        return dict(ch)


def _shared_recorder_key(rec_data):
    records = getattr(rec_data, "char_recorder_data_lst", ())
    if not records:
        return ()
    record = records[0]
    return (
        int(record.char_id),
        record.pos.SerializeToString(),
        record.rot.SerializeToString(),
    )


def up_recorder(scene_id: int, channel_id: int, player_id: int, rec_data: Any) -> bool:
    """保存共享录制数据；共享内容未变时不重复进入增量广播队列。"""
    with lock_scene:
        with lock_rec_list:
            players = _scene[scene_id][channel_id]
            snapshot_players = _scene_snapshot[scene_id][channel_id]
            previous = players.get(player_id)
            snapshot_previous = snapshot_players.get(player_id)
            if snapshot_previous is None:
                previous = None
            elif previous is None:
                previous = snapshot_previous
            shared_key = _shared_recorder_key(rec_data)
            if previous is not None and _shared_recorder_key(previous) == shared_key:
                return False
            # 调用方可能复用并继续修改 protobuf 对象，快照必须拥有独立副本。
            stored = type(rec_data)()
            stored.CopyFrom(rec_data)
            players[player_id] = stored
            snapshot_players[player_id] = stored
            rec = (scene_id, channel_id)
            if rec not in _rec_list:
                _rec_list.append(rec)
            return True


def get_scene_snapshot_unlocked(scene_id: int, channel_id: int):
    return dict(_scene_snapshot[scene_id][channel_id])


def get_scene_snapshot(scene_id: int, channel_id: int):
    with lock_scene:
        return get_scene_snapshot_unlocked(scene_id, channel_id)


def remove_recorder(scene_id: int, channel_id: int, player_id: int) -> None:
    with lock_scene:
        players = _scene.get(scene_id, {}).get(channel_id)
        if players is not None:
            players.pop(player_id, None)
        snapshot_players = _scene_snapshot.get(scene_id, {}).get(channel_id)
        if snapshot_players is not None:
            snapshot_players.pop(player_id, None)


def remove_scene_snapshot(scene_id: int, channel_id: int, player_id: int) -> None:
    with lock_scene:
        players = _scene_snapshot.get(scene_id, {}).get(channel_id)
        if players is not None:
            players.pop(player_id, None)


def clear_scene_snapshots() -> None:
    with lock_scene:
        _scene_snapshot.clear()
    with lock_chat_msg:
        _chat_event_keys.clear()


def export_scene_snapshots():
    with lock_scene:
        return {
            int(scene_id): {
                int(channel_id): {
                    int(player_id): value.SerializeToString()
                    for player_id, value in players.items()
                }
                for channel_id, players in channels.items()
            }
            for scene_id, channels in _scene_snapshot.items()
        }


def import_scene_snapshots(snapshot) -> None:
    from proto.net_pb2 import PlayerRecorderData

    restored = {}
    for scene_id, channels in snapshot.items():
        restored[int(scene_id)] = {}
        for channel_id, players in channels.items():
            target = restored[int(scene_id)][int(channel_id)] = {}
            for player_id, payload in players.items():
                value = PlayerRecorderData()
                value.ParseFromString(payload)
                target[int(player_id)] = value
    with lock_scene:
        _scene_snapshot.clear()
        for scene_id, channels in restored.items():
            for channel_id, players in channels.items():
                _scene_snapshot[scene_id][channel_id].update(players)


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


def get_scene_sessions(scene_id: int, channel_id: int) -> List[Any]:
    """获取指定场景频道的在线会话快照，避免广播线程持有全局会话锁发送数据。"""
    with lock_session:
        return [
            session
            for session in _session_list
            if session.running
            and session.logged_in
            and session.scene_id == scene_id
            and session.channel_id == channel_id
        ]


def up_scene_action(scene_id: int, channel_id: int, action: Any) -> None:
    with lock_scene_action:
        _scene_action[scene_id][channel_id].append(action)


def up_chat_msg(chat_channel_id: int, scene_id: int, channel_id: int, notice) -> bool:
    with lock_chat_msg:
        msg = getattr(notice, "msg", None)
        event_seq = int(getattr(msg, "event_seq", 0) or 0)
        if event_seq:
            key = (
                int(getattr(msg, "player_id", 0) or 0),
                int(getattr(msg, "session_generation", 0) or 0),
                event_seq,
            )
            if key in _chat_event_keys:
                _chat_event_keys.move_to_end(key)
                return False
            _chat_event_keys[key] = None
            while len(_chat_event_keys) > _CHAT_DEDUPE_MAX:
                _chat_event_keys.popitem(last=False)
        _chat_msg.append([chat_channel_id, scene_id, channel_id, notice])
        return True


def get_scene_id(player_id: int) -> Optional[int]:
    saved = load_session_location(player_id)
    if saved:
        return int(saved["scene_id"])
    with lock_scene:
        for scene_id, channels in _scene.items():
            for channel_id, players in channels.items():
                if player_id in players:
                    return scene_id
    return 9999


def get_channel_id(player_id: int) -> Optional[int]:
    saved = load_session_location(player_id)
    if saved:
        return int(saved["channel_id"])
    with lock_scene:
        for scene_id, channels in _scene.items():
            for channel_id, players in channels.items():
                if player_id in players:
                    return channel_id
    return 1


def get_scene_player(scene_id, channel_id):
    players = []
    with lock_session:
        for session in _session_list:
            if session.running == False or session.logged_in == False:
                continue
            if session.scene_id == scene_id and session.channel_id == channel_id:
                # 获取所有同场景玩家
                players.append(session.scene_player)
        return players
