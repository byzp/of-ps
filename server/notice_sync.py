import logging
import threading
import time

from config import Config
from proto.net_pb2 import (
    ChatChannelType,
    PackNotice,
    PlayerOfflineReason,
    PlayerOfflineRsp,
    PlayerSceneSyncDataNotice,
    SceneActionType,
    SceneWeatherChangeNotice,
    ServerSceneSyncDataNotice,
    StatusCode,
)
from network.msg_id import MsgId
from network.remote_link import is_remote_player_id, rsend, sync_subscriptions
from server import lobby_state, replicated_roster, scene_data, shared_projection, world_clock
from server.scene_data import (
    _action as action,
    _chat_msg as chat_msg,
    _rec_list as rec_list,
    _scene as scene,
    _scene_action as scene_action,
    _scene_snapshot as scene_snapshot,
    _session_list as session_list,
    clear_scene_snapshots,
    get_scene_sessions,
    get_scene_snapshot_unlocked,
    lock_action,
    lock_chat_msg,
    lock_rec_list,
    lock_scene,
    lock_scene_action,
    lock_session,
    remove_recorder,
    save_session_location,
    up_scene_action,
)
import utils.db as db
from utils import item_mgr as items_util, mail_rewards, weather
from utils import event_trace, metrics as metrics_registry
from utils.res_loader import res

logger = logging.getLogger(__name__)

max_tps = Config.SERVER_MAX_TPS
game_time_seconds = float(Config.INITIAL_GAME_TIME_SECONDS)
tod_time = game_time_seconds
_rel_time = 0.0
_last_send_time = 0.0
_last_stamina_sync_time = 0

SPEED_MULTIPLIER = 86400.0 / weather.config_int(
    "Tod_Diurnal_Cycle", Config.GAME_DAY_REAL_SECONDS
)
SEND_INTERVAL_REAL = Config.SCENE_STATE_SYNC_INTERVAL
STAMINA_INTERVAL = Config.STAMINA_SYNC_INTERVAL

_lifecycle_lock = threading.Lock()
_stop_event = threading.Event()
_stopped_event = threading.Event()
_stamina_requested = threading.Event()
_thread = None
_stamina_thread = None
_failed = False
sync_stop = False
_last_metrics_log = 0.0
_last_clock_persist_at = 0.0
_last_global_position_sync = {}
_last_remote_position_sync = {}
# 增量数据按频道保留最新值，直到低频观察者到期或全量校正覆盖它。
_position_pending = {}
# (scene, channel) -> {(observer, subject): {tier, version, sent_at}}
_aoi_states = {}

_AOI_HIDDEN = 0
_AOI_NEAR = 1
_AOI_MID = 2
_AOI_FAR = 3


def set_time_of_day(seconds):
    """设置当前游戏日时间，与同步循环共用时钟和锁；86400表示次日零点。"""
    global game_time_seconds, tod_time, _rel_time, _last_send_time, _last_clock_persist_at
    with lock_session:
        previous_weather = weather.weather_at(int(game_time_seconds // 3600))
        updated = (game_time_seconds // 86400) * 86400 + seconds
        now = time.time()
        if db.db is not None:
            with db.transaction():
                world_clock.save(updated, now)
            _last_clock_persist_at = now
        game_time_seconds = updated
        tod_time = game_time_seconds % 86400.0
        _rel_time = now
        _last_send_time = 0.0
        current_weather = weather.weather_at(int(game_time_seconds // 3600))
        if previous_weather != current_weather:
            notice = SceneWeatherChangeNotice(
                status=StatusCode.StatusCode_OK, weather_type=current_weather
            )
            for session in session_list:
                if session.logged_in:
                    session.send(MsgId.SceneWeatherChangeNotice, notice, 0)


def init():
    global _rel_time, _last_stamina_sync_time, _thread, _stamina_thread, _failed, sync_stop
    global game_time_seconds, tod_time, _last_clock_persist_at
    with _lifecycle_lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        _stop_event.clear()
        _stopped_event.clear()
        _stamina_requested.clear()
        sync_stop = False
        _failed = False
        now = time.time()
        if db.db is not None:
            restored = world_clock.load(now, SPEED_MULTIPLIER)
            if restored is not None:
                game_time_seconds = restored
                tod_time = game_time_seconds % 86400.0
            with db.transaction():
                world_clock.save(game_time_seconds, now)
            _last_clock_persist_at = now
        _rel_time = now
        _last_stamina_sync_time = _rel_time
        _stamina_thread = threading.Thread(
            target=_stamina_loop, daemon=False, name="notice-stamina"
        )
        _thread = threading.Thread(target=start_loop, daemon=False, name="notice-sync")
        scene_data.start_action_workers(_dispatch_action, Config.ACTION_SYNC_WORKERS)
        _stamina_thread.start()
        _thread.start()
        return _thread


def _dispatch_action(scene_id, channel_id, notice):
    """发送一个场景频道内的动作，并转发给对端服务器。"""
    if not is_remote_player_id(notice.from_player_id):
        rsend(MsgId.SendActionNotice, notice, [scene_id, channel_id])
    for session in get_scene_sessions(scene_id, channel_id):
        session.send(MsgId.SendActionNotice, notice, 0)


def start_loop():
    global _failed, sync_stop
    try:
        notice_sync_loop()
    except Exception:
        # A background thread must never bypass the main shutdown/save path.
        logger.exception("A fatal error occurred in notice_sync_loop")
        with _lifecycle_lock:
            _failed = True
            sync_stop = True
            _stop_event.set()
            _stamina_requested.set()
    finally:
        _stopped_event.set()


def failed():
    with _lifecycle_lock:
        return _failed


def _active_channel_count_locked():
    channels = set()
    active = 0
    for session in session_list:
        if getattr(session, "running", False) and getattr(session, "logged_in", False):
            active += 1
            channels.add((session.scene_id, session.channel_id))
            shared_projection.store.touch(session.player_id)
    return active, len(channels)


def _record_cycle_metrics(
    use_time,
    active_sessions,
    channel_count,
    action_count,
    scene_count,
    chat_count,
    position_count,
):
    metrics_registry.metrics.inc("ofps.notice.cycles_total")
    metrics_registry.metrics.observe("ofps.notice.cycle_duration_seconds", use_time)
    if use_time > 1.0 / max_tps:
        metrics_registry.metrics.inc("ofps.notice.over_budget_total")
    metrics_registry.metrics.set("ofps.notice.active_sessions", active_sessions)
    metrics_registry.metrics.set("ofps.notice.channels", channel_count)
    metrics_registry.metrics.inc("ofps.notice.action_messages", action_count)
    metrics_registry.metrics.inc("ofps.notice.scene_messages", scene_count)
    metrics_registry.metrics.inc("ofps.notice.chat_messages", chat_count)
    metrics_registry.metrics.inc("ofps.notice.position_players", position_count)


def _append_position_records(response, records):
    for player_id, value in records:
        item = response.data.add()
        item.player_id = player_id
        item.data.add().CopyFrom(value)
        projection = shared_projection.store.get(player_id)
        item.version = projection.version if projection is not None else 1


def _position_response(records):
    response = PlayerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
    for field, value in shared_projection.store.roster_metadata().items():
        setattr(response, field, value)
    trace = event_trace.current() or event_trace.new_trace()
    response.trace_id = trace.trace_id
    response.produced_at_us = trace.produced_at_us
    _append_position_records(response, records)
    return response


def _aoi_policy():
    near = float(Config.SCENE_AOI_RADIUS)
    enabled = bool(Config.SCENE_AOI_TIERED_SYNC_ENABLED) and near > 0
    if not enabled:
        return False, near, 0.0, 0.0, 0.0, (0.0, 0.0, 0.0)
    return (
        True,
        near,
        float(Config.SCENE_AOI_MID_RADIUS),
        float(Config.SCENE_AOI_FAR_RADIUS),
        float(Config.SCENE_AOI_HYSTERESIS_MARGIN),
        (
            float(Config.SCENE_AOI_NEAR_SYNC_INTERVAL),
            float(Config.SCENE_AOI_MID_SYNC_INTERVAL),
            float(Config.SCENE_AOI_FAR_SYNC_INTERVAL),
        ),
    )


def _aoi_tier(distance_squared, current_tier, policy):
    enabled, near, mid, far, margin, _ = policy
    near_squared = near * near
    if not enabled:
        return _AOI_NEAR if distance_squared <= near_squared else _AOI_HIDDEN
    if distance_squared <= near_squared:
        return _AOI_NEAR
    if margin <= 0:
        if distance_squared <= mid * mid:
            return _AOI_MID
        if distance_squared <= far * far:
            return _AOI_FAR
        return _AOI_HIDDEN

    near_exit_squared = (near + margin) ** 2
    mid_enter_squared = mid * mid
    mid_exit_squared = (mid + margin) ** 2
    far_enter_squared = far * far
    far_exit_squared = (far + margin) ** 2
    if current_tier == _AOI_NEAR and distance_squared <= near_exit_squared:
        return _AOI_NEAR
    if current_tier == _AOI_MID and distance_squared <= mid_exit_squared:
        return _AOI_NEAR if distance_squared <= near_squared else _AOI_MID
    if current_tier == _AOI_FAR and distance_squared <= far_exit_squared:
        if distance_squared <= near_squared:
            return _AOI_NEAR
        if distance_squared <= mid_enter_squared:
            return _AOI_MID
        return _AOI_FAR
    if distance_squared <= mid_enter_squared:
        return _AOI_MID
    if distance_squared <= far_enter_squared:
        return _AOI_FAR
    return _AOI_HIDDEN


def _position_channels():
    """定时校正遍历所有已知频道，不依赖本周期是否有位置上报。"""
    channels = dict.fromkeys(rec_list)
    for scene_id, scene_channels in scene_snapshot.items():
        for channel_id in scene_channels:
            channels.setdefault((scene_id, channel_id), None)
    for session in session_list:
        if getattr(session, "running", False) and getattr(session, "logged_in", False):
            channels.setdefault((session.scene_id, session.channel_id), None)
    return tuple(channels)


def _build_position_updates(start_t):
    policy = _aoi_policy()
    enabled, near, _, _, _, periods = policy
    radius_squared = near * near
    remote_sends = []
    deliveries = []
    channels = _position_channels()

    for scene_id, channel_id in channels:
        key = (scene_id, channel_id)
        updated_records = list(scene[scene_id][channel_id].items())
        snapshot_records = list(
            get_scene_snapshot_unlocked(scene_id, channel_id).items()
        )
        snapshot_by_player = dict(snapshot_records)
        snapshot_ids = set(snapshot_by_player)
        local_snapshot = [
            (player_id, value)
            for player_id, value in snapshot_records
            if not is_remote_player_id(player_id)
        ]
        remote_snapshot = [
            (player_id, value)
            for player_id, value in snapshot_records
            if is_remote_player_id(player_id)
        ]
        pending = _position_pending.setdefault(key, {})
        for player_id, value in updated_records:
            projection = shared_projection.store.get(player_id)
            pending[player_id] = (
                projection.version if projection is not None else 1,
                value,
            )
        for player_id in tuple(pending):
            if player_id not in snapshot_ids:
                pending.pop(player_id, None)

        global_due = (
            radius_squared <= 0
            or start_t - _last_global_position_sync.get(key, 0.0)
            >= Config.SCENE_GLOBAL_SYNC_INTERVAL
        )
        if global_due:
            _last_global_position_sync[key] = start_t

        channel_sessions = [
            session
            for session in session_list
            if getattr(session, "running", False)
            and getattr(session, "logged_in", False)
            and session.scene_id == scene_id
            and session.channel_id == channel_id
        ]
        projection_by_player = {
            player_id: shared_projection.store.get(player_id)
            for player_id, _ in snapshot_records
        }
        full_due = global_due or any(
            shared_projection.store.get(session.player_id) is None
            for session in channel_sessions
        )

        local_pending = [
            (player_id, value)
            for player_id, (_, value) in pending.items()
            if not is_remote_player_id(player_id)
        ]
        if full_due:
            remote_records = local_snapshot
        else:
            remote_due = (
                not enabled
                or start_t - _last_remote_position_sync.get(key, 0.0)
                >= periods[_AOI_NEAR - 1]
            )
            remote_records = local_pending if remote_due else []
        if remote_records:
            _last_remote_position_sync[key] = start_t
            remote_sends.append(
                (
                    MsgId.PlayerSceneSyncDataNotice,
                    _position_response(remote_records),
                    [scene_id, channel_id],
                )
            )

        channel_states = _aoi_states.setdefault(key, {})
        if full_due:
            response = _position_response(local_snapshot)
            _append_position_records(response, remote_snapshot)
            for session in channel_sessions:
                observer = projection_by_player.get(session.player_id)
                for player_id, projection in projection_by_player.items():
                    if observer is None or projection is None:
                        continue
                    state = channel_states.setdefault(
                        (session.player_id, player_id),
                        {"tier": _AOI_HIDDEN, "version": 0, "sent_at": 0.0},
                    )
                    state["tier"] = _aoi_tier(
                        observer.squared_distance(projection), state["tier"], policy
                    )
                    state["version"] = projection.version
                    state["sent_at"] = start_t
                if response.data:
                    deliveries.append(
                        (session, MsgId.PlayerSceneSyncDataNotice, response, 0)
                    )
                    metrics_registry.metrics.inc(
                        "ofps.notice.position_global_sends"
                    )
                    metrics_registry.metrics.inc(
                        "ofps.notice.position_players_sent", len(response.data)
                    )
            pending.clear()
        else:
            for session in channel_sessions:
                observer = projection_by_player.get(session.player_id)
                selected = []
                candidate_ids = set(pending)
                if session.player_id in pending:
                    # 观察者移动时也要立即发现进入可见范围的静止玩家。
                    candidate_ids.update(snapshot_ids)
                for player_id in candidate_ids:
                    projection = projection_by_player.get(player_id)
                    version, value = pending.get(
                        player_id,
                        (
                            projection.version if projection is not None else 1,
                            snapshot_by_player[player_id],
                        ),
                    )
                    if player_id == session.player_id:
                        due = player_id in pending
                        tier = _AOI_NEAR
                        state = channel_states.setdefault(
                            (session.player_id, player_id),
                            {"tier": _AOI_NEAR, "version": 0, "sent_at": 0.0},
                        )
                        state["tier"] = tier
                        if due:
                            state["version"] = version
                            state["sent_at"] = start_t
                    else:
                        if observer is None or projection is None:
                            due = True
                            tier = _AOI_HIDDEN
                        else:
                            state = channel_states.setdefault(
                                (session.player_id, player_id),
                                {"tier": _AOI_HIDDEN, "version": 0, "sent_at": 0.0},
                            )
                            previous_tier = state["tier"]
                            tier = _aoi_tier(
                                observer.squared_distance(projection),
                                previous_tier,
                                policy,
                            )
                            state["tier"] = tier
                            entered = tier != _AOI_HIDDEN and (
                                previous_tier == _AOI_HIDDEN or tier < previous_tier
                            )
                            interval = periods[tier - 1] if tier != _AOI_HIDDEN else 0.0
                            due = tier != _AOI_HIDDEN and (
                                entered
                                or (
                                    version > state["version"]
                                    and start_t - state["sent_at"] >= interval
                                )
                            )
                            if due:
                                state["version"] = version
                                state["sent_at"] = start_t
                    if due:
                        selected.append((player_id, value))
                if selected:
                    deliveries.append(
                        (
                            session,
                            MsgId.PlayerSceneSyncDataNotice,
                            _position_response(selected),
                            0,
                        )
                    )
                    metrics_registry.metrics.inc("ofps.notice.position_aoi_sends")
                    metrics_registry.metrics.inc(
                        "ofps.notice.position_aoi_candidates", len(pending)
                    )
                    metrics_registry.metrics.inc(
                        "ofps.notice.position_players_sent", len(selected)
                    )

        active_observers = {session.player_id for session in channel_sessions}
        for pair in tuple(channel_states):
            if pair[0] not in active_observers or pair[1] not in snapshot_ids:
                channel_states.pop(pair, None)
        if not channel_states:
            _aoi_states.pop(key, None)
        scene[scene_id][channel_id].clear()

    rec_list.clear()
    active_channels = set(channels)
    for timers in (_last_global_position_sync, _last_remote_position_sync):
        for key in tuple(timers):
            if key not in active_channels:
                timers.pop(key, None)
    for key in tuple(_position_pending):
        if key not in active_channels:
            _position_pending.pop(key, None)
    return remote_sends, deliveries


def _send_position_updates(remote_sends, deliveries):
    for msg_id, response, channel in remote_sends:
        rsend(msg_id, response, channel)
    for session, msg_id, response, packet_id in deliveries:
        session.send(msg_id, response, packet_id)


def _broadcast_position_updates(start_t):
    _send_position_updates(*_build_position_updates(start_t))


def stop():
    """Wake both loops, wait for stamina writes, then wait for the final save."""
    with _lifecycle_lock:
        global sync_stop
        sync_stop = True
        _stop_event.set()
        _stamina_requested.set()
        stamina_thread = _stamina_thread
        thread = _thread

    scene_data.stop_action_workers()
    if stamina_thread is not None and stamina_thread is not threading.current_thread():
        stamina_thread.join()
    if thread is not None and thread is not threading.current_thread():
        thread.join()
    _stopped_event.set()


def wait_stopped(timeout=None):
    return _stopped_event.wait(timeout)


def _is_local(session):
    return not getattr(session, "remote", False)


def _save_local_session(session, timestamp):
    if not _is_local(session) or not getattr(session, "logged_in", False):
        return
    try:
        save_session_location(session, force=True)
    except Exception:
        logger.exception("Unable to save location for player %s", session.player_id)
    try:
        db.set_players_info(session.player_id, "last_login_time", int(timestamp * 1000))
    except Exception:
        logger.exception("Unable to save logout time for player %s", session.player_id)


def _finalize_session_locked(session, timestamp):
    if getattr(session, "running", False) or not getattr(session, "logged_in", False):
        return False
    if _is_local(session):
        try:
            mail_rewards.recover_drops(session)
        except Exception:
            logger.exception("Unable to recover drops for player %s", session.player_id)
            return False
    _save_local_session(session, timestamp)
    logger.info("Player logout: %s(%s)", session.player_name, session.player_id)

    notice = ServerSceneSyncDataNotice()
    notice.status = StatusCode.StatusCode_OK
    data = notice.data.add()
    data.player_id = session.player_id
    server_data = data.server_data.add()
    server_data.action_type = SceneActionType.SceneActionType_LEAVE
    up_scene_action(session.scene_id, session.channel_id, notice)
    session.logged_in = False
    with shared_projection.store.locked():
        shared_projection.store.remove(session.player_id)
        remove_recorder(session.scene_id, session.channel_id, session.player_id)
    if session in session_list:
        session_list.remove(session)
    return True


def finalize_session(session):
    with lock_session:
        finalized = _finalize_session_locked(session, time.time())
    if finalized:
        sync_subscriptions()
        replicator = replicated_roster.active()
        if replicator is not None:
            try:
                replicator.publish()
            except Exception:
                logger.exception("Unable to replicate roster after session finalization")
    return finalized


def _cleanup_disconnected_locked(timestamp):
    changed = False
    for session in list(session_list):
        changed = _finalize_session_locked(session, timestamp) or changed
    return changed


def _shutdown_sessions_locked(timestamp):
    logger.info("Save player data...")
    response = PlayerOfflineRsp()
    response.status = StatusCode.StatusCode_OK
    response.reason = PlayerOfflineReason.PlayerOfflineReason_SERVER_SHUTDOWN
    deliveries = [
        (session, MsgId.PlayerOfflineRsp, response, 0)
        for session in session_list
        if getattr(session, "running", False) and getattr(session, "logged_in", False)
    ]
    for session in list(session_list):
        _save_local_session(session, timestamp)
        session.logged_in = False
    # A same-process restart must not inherit remote or local session objects.
    session_list.clear()
    shared_projection.store.clear()
    clear_scene_snapshots()
    _last_global_position_sync.clear()
    _last_remote_position_sync.clear()
    _position_pending.clear()
    _aoi_states.clear()
    return deliveries


def notice_sync_loop():
    global tod_time, game_time_seconds, _rel_time, _last_send_time, _last_stamina_sync_time, _last_metrics_log
    global _last_clock_persist_at
    while not _stop_event.is_set() and not sync_stop:
        if not lobby_state.host_lease_is_valid():
            _stop_event.wait(0.1)
            continue
        start_t = time.time()
        action_count = 0
        scene_count = 0
        chat_count = 0
        position_count = 0
        remote_sends = []
        deliveries = []
        stamina_due = False
        shutdown = False
        membership_changed = False

        with lock_session:
            if _stop_event.is_set() or sync_stop:
                deliveries = _shutdown_sessions_locked(start_t)
                shutdown = True
            else:
                membership_changed = _cleanup_disconnected_locked(start_t)
                active_sessions, channel_count = _active_channel_count_locked()
                elapsed_real = start_t - _rel_time
                if elapsed_real > 0:
                    previous_weather = weather.weather_at(int(game_time_seconds // 3600))
                    game_time_seconds += elapsed_real * SPEED_MULTIPLIER
                    tod_time = game_time_seconds % 86400.0
                    _rel_time = start_t
                    if (
                        db.db is not None
                        and start_t - _last_clock_persist_at
                        >= world_clock.PERSIST_INTERVAL_SECONDS
                    ):
                        with db.transaction():
                            world_clock.save(game_time_seconds, start_t)
                        _last_clock_persist_at = start_t
                    current_weather = weather.weather_at(int(game_time_seconds // 3600))
                    if previous_weather != current_weather:
                        notice = SceneWeatherChangeNotice(
                            status=StatusCode.StatusCode_OK, weather_type=current_weather
                        )
                        deliveries.extend(
                            (session, MsgId.SceneWeatherChangeNotice, notice, 0)
                            for session in session_list
                            if session.logged_in
                        )
                with lock_action:
                    action_count = len(action)
                    for scene_id, channel_id, action_notice in action:
                        if not is_remote_player_id(action_notice.from_player_id):
                            remote_sends.append(
                                (
                                    MsgId.SendActionNotice,
                                    action_notice,
                                    [scene_id, channel_id],
                                )
                            )
                        deliveries.extend(
                            (session, MsgId.SendActionNotice, action_notice, 0)
                            for session in session_list
                            if session.scene_id == scene_id
                            and session.channel_id == channel_id
                        )
                    action.clear()
                with lock_scene_action:
                    time_sync = start_t - _last_send_time >= SEND_INTERVAL_REAL
                    if time_sync:
                        _last_send_time = start_t
                    for session in session_list:
                        if time_sync:
                            response = ServerSceneSyncDataNotice()
                            response.status = StatusCode.StatusCode_OK
                            tmp = response.data.add().server_data.add()
                            tmp.action_type = SceneActionType.SceneActionType_TOD_UPDATE
                            tmp.tod_time = int(tod_time)
                            deliveries.append(
                                (session, MsgId.ServerSceneSyncDataNotice, response, 0)
                            )
                        deliveries.extend(
                            (session, MsgId.ServerSceneSyncDataNotice, notice, 0)
                            for notice in scene_action[session.scene_id][session.channel_id]
                        )
                    for scene_id, scene_t in scene_action.items():
                        for channel_id, channel in scene_t.items():
                            for notice in channel:
                                if any(
                                    not is_remote_player_id(data.player_id)
                                    for data in notice.data
                                ):
                                    remote_sends.append(
                                        (
                                            MsgId.ServerSceneSyncDataNotice,
                                            notice,
                                            [scene_id, channel_id],
                                        )
                                    )
                    scene_count = sum(
                        len(channel)
                        for scene_t in scene_action.values()
                        for channel in scene_t.values()
                    )
                    scene_action.clear()
                with lock_chat_msg:
                    for session in session_list:
                        for msg in chat_msg:
                            if msg[3].msg.player_id == session.player_id:
                                continue
                            match msg[3].type:
                                case ChatChannelType.ChatChannel_Default:
                                    if (
                                        session.scene_id == msg[1]
                                        and session.channel_id == msg[2]
                                    ):
                                        deliveries.append(
                                            (session, MsgId.ChatMsgNotice, msg[3], 0)
                                        )
                                case ChatChannelType.ChatChannel_ChatRoom:
                                    if session.chat_channel_id == msg[0]:
                                        deliveries.append(
                                            (session, MsgId.ChatMsgNotice, msg[3], 0)
                                        )
                    for msg in chat_msg:
                        if not is_remote_player_id(msg[3].msg.player_id):
                            remote_sends.append(
                                (
                                    MsgId.ChatMsgNotice,
                                    msg[3],
                                    [msg[0], msg[1], msg[2]],
                                )
                            )
                    chat_count = len(chat_msg)
                    chat_msg.clear()
                with shared_projection.store.locked():
                    with lock_scene:
                        with lock_rec_list:
                            position_count = sum(
                                len(scene[scene_id][channel_id])
                                for scene_id, channel_id in rec_list
                            )
                            position_remote, position_deliveries = (
                                _build_position_updates(start_t)
                            )
                remote_sends.extend(position_remote)
                deliveries.extend(position_deliveries)
                stamina_due = start_t - _last_stamina_sync_time > STAMINA_INTERVAL
                if stamina_due:
                    _last_stamina_sync_time = start_t

        for msg_id, response, channel in remote_sends:
            rsend(msg_id, response, channel)
        for session, msg_id, response, packet_id in deliveries:
            session.send(msg_id, response, packet_id)
        if shutdown:
            return
        if membership_changed:
            replicator = replicated_roster.active()
            if replicator is not None:
                try:
                    replicator.publish()
                except Exception:
                    logger.exception("Unable to replicate roster after disconnect cleanup")
        if stamina_due:
            _stamina_requested.set()
        use_time = time.time() - start_t
        _record_cycle_metrics(
            use_time,
            active_sessions,
            channel_count,
            action_count,
            scene_count,
            chat_count,
            position_count,
        )
        metrics_now = time.time()
        if metrics_now - _last_metrics_log >= Config.METRICS_LOG_INTERVAL_SEC:
            logger.info("metrics snapshot: %s", metrics_registry.metrics.snapshot())
            _last_metrics_log = metrics_now
        wait_time = 1.0 / max_tps - use_time
        if use_time > 1:
            logger.debug("notice sync time: %s", use_time)
        if wait_time > 0:
            _stop_event.wait(wait_time)

    with lock_session:
        deliveries = _shutdown_sessions_locked(time.time())
    for session, msg_id, response, packet_id in deliveries:
        session.send(msg_id, response, packet_id)


def _stamina_loop():
    while not _stop_event.is_set():
        if not _stamina_requested.wait(0.5):
            continue
        _stamina_requested.clear()
        if _stop_event.is_set():
            break
        with lock_session:
            sessions = [
                session
                for session in session_list
                if _is_local(session)
                and getattr(session, "running", False)
                and getattr(session, "logged_in", False)
            ]
        try:
            _stamina_sync(sessions)
        except Exception:
            logger.exception("Stamina sync failed")


# 体力恢复节奏 = GlobalConfig.Player_Recover_Vitality_Second(600秒/点);
_vit_tick = False


def _stamina_caps(level):
    """按玩家等级查 Level.player_level 的体力/精力上限, 表缺失兜底 150/800"""
    for entry in res["Level"]["player_level"]["datas"]:
        if entry["i_d"] == level:
            return (
                entry.get("player_vitality", Config.VITALITY_MAX_FALLBACK),
                entry.get("player_energy", Config.ENERGY_MAX_FALLBACK),
            )
    return Config.VITALITY_MAX_FALLBACK, Config.ENERGY_MAX_FALLBACK


def _stamina_sync(sessions):
    global _vit_tick
    _vit_tick = not _vit_tick

    for session in sessions:
        if _stop_event.is_set():
            break
        if session.running and session.logged_in:
            row = db.get_players_info(session.player_id, "level")
            vit_cap, energy_cap = _stamina_caps(row[0] if row else 0)
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            # 与领奖/扣费共用该玩家的物品读改写锁(按玩家粒度, 不影响其他玩家)
            with items_util.player_lock(session.player_id):
                for item_id, add, cap in (
                    (10, 1 if _vit_tick else 0, vit_cap),  # 体力
                    (11, 5, energy_cap),  # 精力
                ):
                    item_b = db.get_item_detail(session.player_id, item_id)
                    if not item_b:
                        continue  # 从未持有则不自然恢复
                    item = pack.items.add()
                    item.ParseFromString(item_b)
                    num = item.main_item.base_item.num
                    new_num = min(num + add, cap) if num < cap else num
                    if new_num != num:
                        item.main_item.base_item.num = new_num
                        db.set_item_detail(session.player_id, item.SerializeToString(), item_id)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
