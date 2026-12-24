from network.msg_id import MsgId
from config import Config
import network.remote_link as remote_link
import code
import logging
import sqlite3
import sys
import time
import traceback
import threading

from utils import command_runtime

from proto.net_pb2 import (
    FireworksStartNotice,
    StatusCode,
    PackNotice,
    ServerSceneSyncDataNotice,
    SceneActionType,
    PlayerOfflineRsp,
    DungeonEnterRsp,
    ChangeSceneChannelRsp,
    SceneDataNotice,
    PlayerOfflineReason,
    EBagItemTag,
)

from utils.res_loader import res, table_rows
from server.scene_data import get_session, get_verified_sessions
import server.scene_data as scene_data
import server.notice_sync as notice_sync
import utils.db as db
from utils import action_unlock, chat_expression, item_mgr, player_ability, quest_command
from utils.pb_create import has_client_config, make_item
from utils.pb_create import make_SceneDataNotice
from network.remote_link import connect_server, get_connected_servers

logger = logging.getLogger(__name__)


class _PythonConsole(code.InteractiveConsole):
    """交互输入的错误只显示在控制台，不调用会停止服务的全局异常钩子。"""

    def showtraceback(self):
        error = sys.exception()
        self.write("".join(traceback.format_exception(
            type(error), error, error.__traceback__.tb_next,
        )))

    def showsyntaxerror(self, filename=None, **kwargs):
        error = sys.exception()
        if filename is not None and isinstance(error, SyntaxError):
            error.filename = filename
        self.write("".join(traceback.format_exception_only(error)))


def cmd_exec(cmd: str, readfunc=None):
    cmds = cmd.split()
    if not cmds:
        return
    match cmds[0]:
        case "give":  # give player_id/all item_id [num]
            give(cmds)
        case "quest":
            quest(cmds)
        case "firework":
            firework(cmds)  # firework id [dur_time] [start_time]
        case "time":
            # 时间设置为0无效
            set_time(cmds)  # time 1-86400
        case "tp":  # 常规地图
            changeScenechannel(cmds)  # tp player_id/all scene_id [channel_id]
        case "tpd":  # 秘境
            DungeonEnter(cmds)  # tpd player_id/all dungeon_id
        case "kick":
            kick(cmds)  # kick player_id/all
        case "link":
            link(cmds)
        case "players":
            players(cmds)
        case "save":
            db.save()
        case "sql":
            sql(cmd.lstrip()[3:].lstrip())
        case "py":
            console = _PythonConsole(locals=globals().copy(), local_exit=True)
            if readfunc is not None:
                console.raw_input = readfunc
            console.interact(
                banner="Python console. Use exit() or quit() to return to game commands.",
                exitmsg="Returned to game commands.",
            )
        case _:
            logger.warning("Unknow command.")


def sql(statement):
    """执行一条 SQL；仅在命令边界报告数据库语句错误。"""
    if not statement:
        logger.warning("Usage: sql <statement>")
        return
    if db.db is None:
        logger.warning("Database is not initialized")
        return
    try:
        result = db.db.execute_console(statement)
        rows = result.fetchall()
    except sqlite3.Error as error:
        logger.error("SQL error: %s", error)
        return
    if result.columns:
        logger.info(" | ".join(result.columns))
        for row in rows:
            logger.info(str(row))
        logger.info(f"SQL: {len(rows)} row(s)")
    elif result.rowcount >= 0:
        logger.info(f"SQL: {result.rowcount} row(s) affected")
    else:
        logger.info("SQL executed")


def link(cmds):
    if len(cmds) == 1:
        logger.info(str(get_connected_servers()))
    elif len(cmds) == 3 and cmds[1] == "conn":
        logger.info(connect_server(cmds[2]))
    else:
        logger.warning("Usage: link [conn ip:port]")


def players(cmds):
    online_players = get_verified_sessions()
    logger.info("Online players: %s", len(online_players))
    for player in online_players:
        prefix = ""
        if Config.LINK_OTHER_SERVER:
            server_name = player.server_name if getattr(player, "remote", False) else remote_link._name
            prefix = f"[{server_name[:8]}]"
        address = getattr(player, "address", None)
        ip = "unknown"
        if isinstance(address, (tuple, list)) and address:
            ip = address[0]
        elif isinstance(address, str) and address:
            # 原生会话使用host:port字符串；保留IPv6地址并去掉端口和方括号。
            ip = ":".join(address.split(":")[:-1]).strip("[]") or address
        logger.info(f"{prefix}[{ip}] {player.player_name}({player.player_id})")


def give(cmds: list):
    """增发物品；全部物品排队分批执行，status/cancel 查询或取消剩余批次。"""
    match = False
    target_session = []
    if len(cmds) == 3 and cmds[2] in ("status", "cancel"):
        _give_job_control(cmds[1], cmds[2])
        return
    args = _give_args(cmds[2:]) if 3 <= len(cmds) <= 4 else None
    if args is None or (cmds[1] != "all" and not _positive_id(cmds[1])):
        logger.warning("give player_id/all item_id/all [num]; give player_id/all status/cancel")
        return
    selector, count = args
    target = "all" if cmds[1] == "all" else int(cmds[1])
    cmds = [cmds[0], target, selector, count]
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return
    if cmds[2] == "all":
        for session in target_session:
            _queue_give_all(session, cmds[3] if len(cmds) == 4 else 1)
        return
    for session in target_session:
        with db.player_scope(session.player_id):
            _give_to_player(session, cmds)


# 一个批次只处理一名玩家；任务间交错，玩家锁内完成库存及对应通知。
_GIVE_BATCH_SIZE = 64
_GIVE_ITEM_LIMIT = 2_000_000_000
_GIVE_NON_STACKABLE_TAGS = frozenset((
    EBagItemTag.EBagItemTag_Weapon,
    EBagItemTag.EBagItemTag_Armor,
    EBagItemTag.EBagItemTag_Poster,
    EBagItemTag.EBagItemTag_Card,
    EBagItemTag.EBagItemTag_Fashion,
    EBagItemTag.EBagItemTag_Inscription,
    EBagItemTag.EBagItemTag_TreasureMap,
    EBagItemTag.EBagItemTag_Pet,
))
_give_jobs = {}
_give_jobs_lock = threading.Lock()


def _queue_give_all(session, count):
    rows = table_rows("Item", "item")
    if not rows:
        return False
    job = {"session": session, "count": count, "rows": rows, "offset": 0,
           "database": db.db}
    with _give_jobs_lock:
        if session.player_id in _give_jobs:
            logger.warning("give all already running: player=%s", session.player_id)
            return False
        _give_jobs[session.player_id] = job
    command_runtime.submit(lambda: _give_job_step(job), lambda: _give_job_failed(job))
    logger.info("give all queued: player=%s items=%s", session.player_id, len(rows))
    return True


def _give_job_failed(job):
    player_id = job["session"].player_id
    with _give_jobs_lock:
        if _give_jobs.get(player_id) is job:
            del _give_jobs[player_id]
    logger.error("give all stopped after error: player=%s offset=%s", player_id, job["offset"])


def _give_job_step(job):
    session = job["session"]
    with db.player_scope(session.player_id):
        with _give_jobs_lock:
            if _give_jobs.get(session.player_id) is not job:
                return
            if (db.db is not job["database"] or db.db is None
                    or not getattr(session, "running", True)
                    or not getattr(session, "logged_in", True)):
                del _give_jobs[session.player_id]
                logger.info("give all cancelled: player=%s", session.player_id)
                return
        start = job["offset"]
        end = min(start + _GIVE_BATCH_SIZE, len(job["rows"]))
        _give_to_player(session, ["give", session.player_id, "all", job["count"]],
                        item_rows=job["rows"][start:end])
        with _give_jobs_lock:
            if _give_jobs.get(session.player_id) is not job:
                return
            job["offset"] = end
            if end == len(job["rows"]):
                del _give_jobs[session.player_id]
                logger.info("give all completed: player=%s items=%s", session.player_id, end)
                return
    command_runtime.submit(lambda: _give_job_step(job), lambda: _give_job_failed(job))


def _give_job_control(target, action):
    if target != "all" and not _positive_id(target):
        logger.warning("give player_id/all status/cancel")
        return "Usage: give player_id/all status/cancel"
    messages = []
    with _give_jobs_lock:
        jobs = [(pid, job) for pid, job in _give_jobs.items()
                if target == "all" or pid == int(target)]
        for pid, job in jobs:
            messages.append(f"give all {action}: player={pid} progress={job['offset']}/{len(job['rows'])}")
            if action == "cancel":
                del _give_jobs[pid]
    for message in messages:
        logger.info(message)
    return "; ".join(messages) if messages else "No matching give jobs."


def _positive_id(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal()


def _give_quantity(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    digits = value[1:] if value[:1] in ("+", "-") else value
    if not digits or not digits.isdecimal():
        return None
    normalized = digits.lstrip("0")
    if not normalized:
        return None
    sign = -1 if value.startswith("-") else 1
    if len(normalized) > 10:
        return sign * _GIVE_ITEM_LIMIT
    return max(-_GIVE_ITEM_LIMIT, min(_GIVE_ITEM_LIMIT, int(value)))


def _bounded_give_total(current, delta):
    return max(-_GIVE_ITEM_LIMIT, min(_GIVE_ITEM_LIMIT, current + delta))


def _bound_give_detail(session, detail):
    if detail.main_item.WhichOneof("item") != "base_item":
        return
    base = detail.main_item.base_item
    bounded = _bounded_give_total(base.num, 0)
    if base.num == bounded:
        return
    base.num = bounded
    db.set_item_detail(session.player_id, detail.SerializeToString(), detail.main_item.item_id)


def _give_args(parts):
    if not 1 <= len(parts) <= 2:
        return None
    if parts[0] != "all" and not _positive_id(parts[0]):
        return None
    count = _give_quantity(parts[1]) if len(parts) == 2 else 1
    if count is None:
        return None
    return ("all" if parts[0] == "all" else int(parts[0]), count)


def _quest_args(parts):
    if len(parts) != 2 or parts[1] not in ("0", "1"):
        return None
    if parts[0] != "all" and not _positive_id(parts[0]):
        return None
    return ("all" if parts[0] == "all" else int(parts[0]), parts[1] == "1")


def quest(cmds):
    """quest player_id/all quest_id/all 0/1，目标口径与give相同：在线玩家。"""
    args = _quest_args(cmds[2:]) if len(cmds) == 4 else None
    if args is None or (cmds[1] != "all" and not _positive_id(cmds[1])):
        logger.warning("quest player_id/all quest_id/all 0/1")
        return
    rows = quest_command.quest_rows(args[0])
    if not rows:
        logger.warning("Quest configuration not found: %s", args[0])
        return
    target = cmds[1]
    sessions = [session for session in get_session()
                if target == "all" or session.player_id == int(target)]
    if not sessions:
        logger.warning("No matching players found.")
        return
    with db.player_scope(*(session.player_id for session in sessions)):
        for session in sessions:
            count = quest_command.apply(session, rows, args[1], all_quests=args[0] == "all")
            logger.info("quest player=%s count=%s completed=%s", session.player_id, count, int(args[1]))


def chat_command(session, text):
    """聊天命令只修改发送者，返回状态及文本，由调用方私下反馈。"""
    parts = text[1:].split()
    status = StatusCode.StatusCode_BAD_REQ
    message = "Commands: /give item_id/all [num]; /give status/cancel; /quest quest_id/all 0/1"
    if len(parts) == 2 and parts[0] == "give" and parts[1] in ("status", "cancel"):
        return StatusCode.StatusCode_OK, _give_job_control(str(session.player_id), parts[1])
    if parts and parts[0] == "give":
        args = _give_args(parts[1:])
        if args is None:
            message = "Usage: /give item_id/all [num]"
        else:
            selector, count = args
            item = next((row for row in res.get("Item", {}).get("item", {}).get("datas", ())
                         if isinstance(row, dict) and row.get("i_d") == selector), None)
            if ((selector == "all" and not table_rows("Item", "item"))
                    or (selector != "all" and (item is None or not has_client_config(selector, item["new_bag_item_tag"])))):
                status = StatusCode.StatusCode_CFG_NOT_FOUND
                message = "Item configuration not found."
            else:
                status = StatusCode.StatusCode_OK
                if selector == "all":
                    queued = _queue_give_all(session, count)
                    message = "give all: queued" if queued else "give all: already running"
                else:
                    _give_to_player(session, ["give", session.player_id, selector, count])
                    message = f"give {selector} {count}: OK"
    elif parts and parts[0] == "quest":
        args = _quest_args(parts[1:])
        if args is None:
            message = "Usage: /quest quest_id/all 0/1"
        else:
            selector, completed = args
            rows = quest_command.quest_rows(selector)
            if not rows:
                status = StatusCode.StatusCode_CFG_NOT_FOUND
                message = "Quest configuration not found."
            else:
                count = quest_command.apply(session, rows, completed, all_quests=selector == "all")
                status = StatusCode.StatusCode_OK
                message = f"quest {selector} {int(completed)}: OK ({count})"
    return status, message


def _give_to_player(session, cmds, *, item_rows=None):
    count = _give_quantity(str(cmds[3])) if len(cmds) >= 4 else 1
    if count is None:
        logger.warning("give count must be between -2000000000 and 2000000000")
        return
    chrs = []
    for i in res["Character"]["character"]["datas"]:
        chrs.append(i["i_d"])
    if cmds[2] == "all":
        rows = item_rows if item_rows is not None else table_rows("Item", "item")
        if count < 0:
            rows = [
                row for row in rows
                if isinstance(row, dict)
                and row.get("new_bag_item_tag") not in _GIVE_NON_STACKABLE_TAGS
                and row.get("i_d") not in chrs
            ]
        # 被动能力按数量叠加效果，全物品发放会把移速等属性放大到异常值。
        items = [
            item for item in make_item(0, 0, session.player_id, None, True, item_rows=rows)
            if item.main_item.item_tag != EBagItemTag.EBagItemTag_AbilityItem
        ]
        inventory = db.get_stack_items(session.player_id, (
            item.main_item.item_id for item in items
            if item.main_item.WhichOneof("item") == "base_item"
        ))
        records, instances = [], []
        for tmp in items:
            if tmp.main_item.item_id in chrs:
                db.add_character(
                    session.player_id,
                    tmp.main_item.item_id,
                    tmp.main_item.character,
                )
            elif tmp.main_item.item_tag in (EBagItemTag.EBagItemTag_Fashion, EBagItemTag.EBagItemTag_PlayerExp,
                                           EBagItemTag.EBagItemTag_Inscription):
                tmp.CopyFrom(item_mgr.grant_single_item(
                    session.player_id, tmp.main_item.item_id,
                    count,
                    session=session,
                ))
                _bound_give_detail(session, tmp)
            else:
                if tmp.main_item.item_tag not in [
                    EBagItemTag.EBagItemTag_Weapon,
                    EBagItemTag.EBagItemTag_Armor,
                    EBagItemTag.EBagItemTag_Poster,
                    EBagItemTag.EBagItemTag_Pet,
                    EBagItemTag.EBagItemTag_TreasureMap,
                ]:
                    item_b = inventory.get(tmp.main_item.item_id)
                    if item_b:
                        tmp.ParseFromString(item_b)
                    if tmp.main_item.WhichOneof("item") == "base_item":
                        base = tmp.main_item.base_item
                        base.num = _bounded_give_total(base.num, count)
                    records.append((tmp.main_item.item_id, tmp.SerializeToString()))
                else:
                    match tmp.main_item.item_tag:
                        case EBagItemTag.EBagItemTag_Weapon:
                            instance_id = tmp.main_item.weapon.instance_id
                        case EBagItemTag.EBagItemTag_Armor:
                            instance_id = tmp.main_item.armor.instance_id
                        case EBagItemTag.EBagItemTag_Poster:
                            instance_id = tmp.main_item.poster.instance_id
                        case EBagItemTag.EBagItemTag_Pet:
                            instance_id = tmp.main_item.pet.instance_id
                        case EBagItemTag.EBagItemTag_TreasureMap:
                            instance_id = tmp.main_item.treasure.instance_id
                    instances.append((instance_id, tmp.SerializeToString()))
        db.set_item_details(session.player_id, records)
        db.set_item_details(session.player_id, instances, instances=True)
        item_mgr.unlock_functions(session.player_id, (
            item.main_item.item_id for item in items
            if item.main_item.WhichOneof("item") == "base_item"
            and item.main_item.base_item.num > 0
        ), session)
        items_by_tag = {}
        for item in items:
            item_tag = item.main_item.item_tag
            if item_tag not in items_by_tag:
                items_by_tag[item_tag] = []
            items_by_tag[item_tag].append(item)
        for item_tag, items_in_tag in items_by_tag.items():
            rsp = PackNotice()
            rsp.status = StatusCode.StatusCode_OK
            for item in items_in_tag:
                item = rsp.items.add().CopyFrom(item)
            session.send(
                MsgId.PackNotice, rsp, 0
            )  # 按物品类型分组发送items物品数据
        player_ability.unlock_items(session.player_id, (
            item.main_item.item_id for item in items
            if item.main_item.item_tag == EBagItemTag.EBagItemTag_UnlockAbilityItem
            and item.main_item.base_item.num > 0
        ), session)
        chat_expression.notify_granted(session.player_id, (
            item.main_item.item_id for item in items
            if item.main_item.item_tag == EBagItemTag.EBagItemTag_Expression
            and item.main_item.base_item.num > 0
        ), session)
        action_unlock.notify_granted(session.player_id, (
            item.main_item.item_id for item in items
            if item.main_item.WhichOneof("item") == "base_item"
            and item.main_item.base_item.num > 0
        ), session)
    else:
        for i in res["Item"]["item"]["datas"]:
            if i["i_d"] == cmds[2]:
                if not has_client_config(i["i_d"], i["new_bag_item_tag"]):
                    logger.warning("Item %s has no client unlock/ability configuration.", i["i_d"])
                    return
                if count < 0 and (
                    i["new_bag_item_tag"] in _GIVE_NON_STACKABLE_TAGS or i["i_d"] in chrs
                ):
                    logger.warning("Negative give counts are supported only for stackable items: %s", i["i_d"])
                    return
                rsp = PackNotice()
                rsp.status = StatusCode.StatusCode_OK
                tmp = rsp.items.add()
                make_item(i["i_d"], 0, session.player_id, tmp)
                if i["i_d"] in chrs:
                    db.add_character(
                        session.player_id,
                        tmp.main_item.item_id,
                        tmp.main_item.character,
                    )
                elif tmp.main_item.item_tag in (EBagItemTag.EBagItemTag_Fashion, EBagItemTag.EBagItemTag_PlayerExp,
                                               EBagItemTag.EBagItemTag_Inscription):
                    tmp.CopyFrom(item_mgr.grant_single_item(
                        session.player_id, tmp.main_item.item_id,
                        count,
                        session=session,
                    ))
                    _bound_give_detail(session, tmp)
                else:
                    if tmp.main_item.item_tag not in [
                        EBagItemTag.EBagItemTag_Weapon,
                        EBagItemTag.EBagItemTag_Armor,
                        EBagItemTag.EBagItemTag_Poster,
                        EBagItemTag.EBagItemTag_Pet,
                        EBagItemTag.EBagItemTag_TreasureMap,
                    ]:
                        item_b = db.get_item_detail(session.player_id, i["i_d"])
                        if item_b:
                            tmp.ParseFromString(item_b)
                        if tmp.main_item.WhichOneof("item") == "base_item":
                            base = tmp.main_item.base_item
                            base.num = _bounded_give_total(base.num, count)
                        db.set_item_detail(
                            session.player_id, tmp.SerializeToString(), i["i_d"]
                        )
                    else:
                        match tmp.main_item.item_tag:
                            case EBagItemTag.EBagItemTag_Weapon:
                                instance_id = tmp.main_item.weapon.instance_id
                            case EBagItemTag.EBagItemTag_Armor:
                                instance_id = tmp.main_item.armor.instance_id
                            case EBagItemTag.EBagItemTag_Poster:
                                instance_id = tmp.main_item.poster.instance_id
                            case EBagItemTag.EBagItemTag_Pet:
                                instance_id = tmp.main_item.pet.instance_id
                            case EBagItemTag.EBagItemTag_TreasureMap:
                                instance_id = tmp.main_item.treasure.instance_id
                        db.set_item_detail(
                            session.player_id,
                            tmp.SerializeToString(),
                            0,
                            instance_id,
                        )
                if (tmp.main_item.WhichOneof("item") == "base_item"
                        and tmp.main_item.base_item.num > 0):
                    item_mgr.unlock_functions(session.player_id, [tmp.main_item.item_id], session)
                session.send(MsgId.PackNotice, rsp, 0)
                if (tmp.main_item.WhichOneof("item") == "base_item"
                        and tmp.main_item.base_item.num > 0):
                    action_unlock.notify_granted(session.player_id, [tmp.main_item.item_id], session)
                if (tmp.main_item.item_tag == EBagItemTag.EBagItemTag_Expression
                        and tmp.main_item.base_item.num > 0):
                    chat_expression.notify_granted(session.player_id, [tmp.main_item.item_id], session)
                if (tmp.main_item.item_tag == EBagItemTag.EBagItemTag_UnlockAbilityItem
                        and tmp.main_item.base_item.num > 0):
                    player_ability.unlock_items(session.player_id, [tmp.main_item.item_id], session)
                break


def firework(cmds):
    if not 2 <= len(cmds) <= 4:
        logger.warning("firework id [dur_time] [start_time]")
        return
    cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    rsp = FireworksStartNotice()
    rsp.status = StatusCode.StatusCode_OK

    fireworks_info = rsp.fireworks_info
    fireworks_info.fireworks_id = cmds[1]
    fireworks_info.fireworks_duration_time = 900
    fireworks_info.fireworks_start_time = int(time.time())
    if len(cmds) == 3:
        fireworks_info.fireworks_duration_time = cmds[2]
        fireworks_info.fireworks_start_time = int(time.time())
    if len(cmds) == 4:
        fireworks_info.fireworks_duration_time = cmds[2]
        fireworks_info.fireworks_start_time = cmds[3]
    for session in get_session():
        session.send(MsgId.FireworksStartNotice, rsp, 0)


def set_time(cmds):
    if not len(cmds) == 2:
        logger.warning("time 1-86400")
        return
    seconds = int(cmds[1])
    if not 1 <= seconds <= 86400:
        logger.warning("time 1-86400")
        return
    notice_sync.set_time_of_day(seconds)
    logger.info("Game time set to %s seconds", seconds)


def changeScenechannel(cmds):
    if (not 3 <= len(cmds) <= 4 or (cmds[1] != "all" and not _positive_id(cmds[1]))
            or not _positive_id(cmds[2]) or (len(cmds) == 4 and not _positive_id(cmds[3]))):
        logger.warning("tp player_id/all scene_id [channel_id]")
        return
    target_session = [session for session in get_session()
                      if cmds[1] == "all" or session.player_id == int(cmds[1])]
    if not target_session:
        logger.warning("No matching players found.")
        return
    # 与客户端切场景共用校验、旧频道清理、目的地更新及完整场景快照。
    from handlers.ChangeSceneChannel import Handler
    from proto.net_pb2 import ChangeSceneChannelReq
    request = ChangeSceneChannelReq(
        scene_id=int(cmds[2]), channel_label=int(cmds[3]) if len(cmds) == 4 else 0,
    )
    with db.player_scope(*(session.player_id for session in target_session)):
        for session in target_session:
            Handler().handle(session, request.SerializeToString(), 0)


def DungeonEnter(cmds):
    match = False
    target_session = []
    if len(cmds) < 3:
        logger.warning("tpd player_id/all dungeon_id")
        return
    else:
        cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return

    for session in target_session:
        rsp = DungeonEnterRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.team.CopyFrom(session.scene_player.team)
        rsp.dungeon_data.dungeon_id = cmds[2]
        rsp.dungeon_data.enter_times = 1
        rsp.dungeon_data.char1 = session.scene_player.team.char1.char_id
        rsp.dungeon_data.char2 = session.scene_player.team.char2.char_id
        rsp.dungeon_data.char3 = session.scene_player.team.char3.char_id
        rsp.dungeon_data.last_enter_time = int(time.time())
        session.send(MsgId.DungeonEnterRsp, rsp, 0)


def kick(cmds: list):
    match = False
    target_session = []
    if len(cmds) < 2:
        logger.warning("kick player_id/all")
        return
    else:
        cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return
    for session in target_session:
        rsp = PlayerOfflineRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.reason = PlayerOfflineReason.PlayerOfflineReason_KICK
        session.send(MsgId.PlayerOfflineRsp, rsp, 0)
        # session.close() # 不能主动断开连接,不然客户端会先提示重连
