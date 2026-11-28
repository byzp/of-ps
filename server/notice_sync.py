import time
import threading
import logging
import os
import traceback

from config import Config
from proto.net_pb2 import (
    ServerSceneSyncDataNotice,
    StatusCode,
    PlayerOfflineRsp,
    PlayerOfflineReason,
    SceneActionType,
    ChatChannelType,
    PlayerSceneSyncDataNotice,
    PackNotice,
    SceneWeatherChangeNotice,
)
from network.msg_id import MsgId
from network.remote_link import rsend, sync_player, is_remote_player_id
from server.scene_data import (
    _chat_msg as chat_msg,
    lock_chat_msg,
    _scene_action as scene_action,
    lock_scene_action,
    _session_list as session_list,
    lock_session,
    _rec_list as rec_list,
    lock_rec_list,
    _scene as scene,
    lock_scene,
    get_session,
    in_scene,
    scene_lock,
    broadcast_scene,
    start_action_workers,
    stop_action_workers,
    up_scene_action,
)
import utils.db as db
from utils import weather, item_mgr as items_util, mail_rewards, abyss_rank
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

sync_stop = False


def set_time_of_day(seconds):
    """设置当前游戏日时间，与同步循环共用时钟和锁；86400表示次日零点。"""
    global game_time_seconds, tod_time, _rel_time, _last_send_time
    with lock_session:
        previous_weather = weather.weather_at(int(game_time_seconds // 3600))
        game_time_seconds = (game_time_seconds // 86400) * 86400 + seconds
        tod_time = game_time_seconds % 86400.0
        _rel_time = time.time()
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
    global _rel_time, _last_stamina_sync_time
    _rel_time = time.time()
    _last_stamina_sync_time = _rel_time
    start_action_workers(_dispatch_action, Config.ACTION_SYNC_WORKERS)
    threading.Thread(target=start_loop, daemon=False).start()


def _dispatch_action(scene_id, channel_id, notice):
    """发送前同时核对动作来源和接收者，丢弃已经离开场景的排队动作。"""
    source = next((s for s in get_session() if s.player_id == notice.from_player_id), None)
    if source is None or not in_scene(source, scene_id, channel_id):
        return
    if not getattr(source, "remote", False):
        rsend(MsgId.SendActionNotice, notice, [scene_id, channel_id])
    broadcast_scene(scene_id, channel_id, MsgId.SendActionNotice, notice)


def _sync_scene_actions():
    with lock_scene_action:
        pending = {(sid, cid): list(notices)
                   for sid, channels in scene_action.items()
                   for cid, notices in channels.items() if notices}
        scene_action.clear()
    if not pending:
        return
    sources = {s.player_id: s for s in get_session()}
    for (sid, cid), notices in pending.items():
        for notice in notices:
            filtered = ServerSceneSyncDataNotice(status=notice.status)
            local = ServerSceneSyncDataNotice(status=notice.status)
            for data in notice.data:
                source = sources.get(data.player_id)
                entry = filtered.data.add(player_id=data.player_id)
                for event in data.server_data:
                    if event.action_type == SceneActionType.SceneActionType_LEAVE or (
                        source is not None and in_scene(source, sid, cid)
                    ):
                        entry.server_data.add().CopyFrom(event)
                if not entry.server_data:
                    del filtered.data[-1]
                elif not is_remote_player_id(data.player_id):
                    local.data.add().CopyFrom(entry)
            if filtered.data:
                broadcast_scene(sid, cid, MsgId.ServerSceneSyncDataNotice, filtered)
            if local.data:
                rsend(MsgId.ServerSceneSyncDataNotice, local, [sid, cid])


def _sync_chat():
    with lock_chat_msg:
        pending = list(chat_msg)
        chat_msg.clear()
    if not pending:
        return
    sessions = get_session()
    for room, sid, cid, notice in pending:
        source = next((s for s in sessions if s.player_id == notice.msg.player_id), None)
        if notice.type == ChatChannelType.ChatChannel_Default:
            if source is None or not in_scene(source, sid, cid):
                continue
            broadcast_scene(sid, cid, MsgId.ChatMsgNotice, notice, exclude=notice.msg.player_id)
        elif notice.type == ChatChannelType.ChatChannel_ChatRoom:
            for session in sessions:
                # 聊天室独立于场景，切换聊天室与消息入队共用场景锁。
                with scene_lock(session):
                    if (session.running and session.logged_in
                            and not getattr(session, "remote", False)
                            and session.player_id != notice.msg.player_id
                            and session.chat_channel_id == room):
                        session.send(MsgId.ChatMsgNotice, notice, 0)
        else:
            continue
        if source is not None and not getattr(source, "remote", False):
            rsend(MsgId.ChatMsgNotice, notice, [room, sid, cid])


def _sync_records():
    with lock_scene:
        with lock_rec_list:
            pending = []
            for sid, cid in rec_list:
                records = dict(scene[sid][cid])
                scene[sid][cid].clear()
                pending.append((sid, cid, records))
            rec_list.clear()
    if not pending:
        return
    sources = {s.player_id: s for s in get_session()}
    for sid, cid, records in pending:
        notice = PlayerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
        local = PlayerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
        for player_id, record in records.items():
            source = sources.get(player_id)
            if source is None or not in_scene(source, sid, cid):
                continue
            data = notice.data.add(player_id=player_id)
            data.data.add().CopyFrom(record)
            if not getattr(source, "remote", False):
                local.data.add().CopyFrom(data)
        if local.data:
            rsend(MsgId.PlayerSceneSyncDataNotice, local, [sid, cid])
        if notice.data:
            broadcast_scene(sid, cid, MsgId.PlayerSceneSyncDataNotice, notice)


def start_loop():
    status_code = 0
    try:
        notice_sync_loop()
    except Exception:
        traceback.print_exc()
        logger.error("A fatal error occurred in notice_sync_loop! Clear and exit.")
        status_code = 1
    finally:
        stop_action_workers()
        db.exit()
        os._exit(status_code)


def notice_sync_loop():
    global tod_time, game_time_seconds, _rel_time, _last_send_time, _last_stamina_sync_time
    # 允许测试或嵌入式调用直接进入同步循环，和 init() 保持相同的启动语义。
    start_action_workers(_dispatch_action, Config.ACTION_SYNC_WORKERS)
    last_abyss_sync = 0
    while True:
        start_t = time.time()

        # 只在维护会话列表和读取时钟时持有会话锁。广播和数据库操作都使用快照，
        # 这样动作 worker 可以同时获取其他场景的会话。
        with lock_session:
            stopping = sync_stop
            if stopping:
                shutdown_sessions = list(session_list)
                departed_sessions = []
                active_sessions = []
            else:
                departed_sessions = [
                    session
                    for session in session_list
                    if not session.running and session.logged_in
                ]
                session_list[:] = [
                    session
                    for session in session_list
                    if getattr(session, "running", False)
                ]
                active_sessions = list(session_list)

        if stopping:
            logger.info("Save player data...")
            # 先排空动作队列，避免正常关闭时丢失已经接收的动作。
            stop_action_workers(drain=True)
            rsp = PlayerOfflineRsp()
            rsp.status = StatusCode.StatusCode_OK
            rsp.reason = PlayerOfflineReason.PlayerOfflineReason_SERVER_SHUTDOWN
            for session in shutdown_sessions:
                if session.running and session.logged_in:
                    session.send(MsgId.PlayerOfflineRsp, rsp, 0)
            for session in shutdown_sessions:
                if session.logged_in:
                    db.set_players_info(
                        session.player_id, "last_login_time", int(start_t * 1000)
                    )
            return

        # 清理掉线玩家和产生离开事件，这些操作不再阻塞其他场景的广播。
        for session in departed_sessions:
            if getattr(session, "remote", False):
                continue
            mail_rewards.recover_drops(session)
            sync_player(session)
            db.set_players_info(
                session.player_id, "last_login_time", int(start_t * 1000)
            )
            logger.info(f"Player logout: {session.player_name}({session.player_id})")
            notice = ServerSceneSyncDataNotice()
            notice.status = StatusCode.StatusCode_OK
            d = notice.data.add()
            d.player_id = session.player_id
            sd = d.server_data.add()
            sd.action_type = SceneActionType.SceneActionType_LEAVE
            up_scene_action(session.scene_id, session.channel_id, notice)

        with lock_session:
            elapsed_real = start_t - _rel_time
            if elapsed_real > 0:
                previous_weather = weather.weather_at(int(game_time_seconds // 3600))
                game_time_seconds += elapsed_real * SPEED_MULTIPLIER
                tod_time = game_time_seconds % 86400.0
                _rel_time = start_t
                current_weather = weather.weather_at(int(game_time_seconds // 3600))
                if previous_weather != current_weather:
                    notice = SceneWeatherChangeNotice(
                        status=StatusCode.StatusCode_OK, weather_type=current_weather
                    )
            current_tod_time = int(tod_time)
        if elapsed_real > 0 and previous_weather != current_weather:
            for session in active_sessions:
                if session.logged_in:
                    session.send(MsgId.SceneWeatherChangeNotice, notice, 0)

        with lock_session:
            if start_t - _last_send_time >= SEND_INTERVAL_REAL:
                time_sync = True
                _last_send_time = start_t
            else:
                time_sync = False

        if start_t - last_abyss_sync >= 60:
            abyss_rank.sync_online(active_sessions, now=start_t)
            last_abyss_sync = start_t

        if time_sync:
            rsp = ServerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
            tmp = rsp.data.add().server_data.add()
            tmp.action_type = SceneActionType.SceneActionType_TOD_UPDATE
            tmp.tod_time = current_tod_time
            for session in active_sessions:
                if session.logged_in and session.running:
                    session.send(MsgId.ServerSceneSyncDataNotice, rsp, 0)
        _sync_scene_actions()
        _sync_chat()
        _sync_records()

        if start_t - _last_stamina_sync_time > STAMINA_INTERVAL:
            threading.Thread(
                target=_stamina_sync, args=(active_sessions.copy(),)
            ).start()
            _last_stamina_sync_time = start_t
        use_time = time.time() - start_t
        wait_time = 1.0 / max_tps - use_time
        if use_time > 0.5:
            logger.debug(f"notice sync time: {use_time}")
        if wait_time < 0:
            continue
        if wait_time > 0:
            time.sleep(wait_time)


# 体力恢复节奏 = GlobalConfig.Player_Recover_Vitality_Second(600秒/点);
_vit_tick = False


def _stamina_caps(level):
    """按玩家等级查 Level.player_level 的体力/精力上限, 表缺失兜底 150/800"""
    for e in res["Level"]["player_level"]["datas"]:
        if e["i_d"] == level:
            return (
                e.get("player_vitality", Config.VITALITY_MAX_FALLBACK),
                e.get("player_energy", Config.ENERGY_MAX_FALLBACK),
            )
    return Config.VITALITY_MAX_FALLBACK, Config.ENERGY_MAX_FALLBACK


def _stamina_sync(session_list):
    global _vit_tick
    _vit_tick = not _vit_tick

    for session in session_list:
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
                        db.set_item_detail(
                            session.player_id, item.SerializeToString(), item_id
                        )
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
