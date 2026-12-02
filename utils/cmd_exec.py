from network.msg_id import MsgId
import code
import logging
import sys
import time
import traceback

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

from utils.res_loader import res
from server.scene_data import get_session, get_verified_sessions
import server.scene_data as scene_data
import server.notice_sync as notice_sync
import utils.db as db
from utils import action_unlock, chat_expression, item_mgr, player_ability
from utils.pb_create import has_client_config, make_item
from utils.pb_create import make_SceneDataNotice
from network.remote_link import get_connected_servers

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
    cmds = cmd.split(" ")
    cmds[:] = [s for s in cmds if s != ""]
    match cmds[0]:
        case "give":  # give player_id/all item_id [num]
            give(cmds)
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


def link(cmds):
    logger.info(str(get_connected_servers()))


def players(cmds):
    online_players = get_verified_sessions()
    logger.info("Online players: %s", len(online_players))
    for player in online_players:
        logger.info(f"{player.player_name}({player.player_id})")


def give(cmds: list):
    """增发物品：材料累加，实例新增；已有角色和铭文保留养成，服装解锁染色槽。"""
    match = False
    target_session = []
    if len(cmds) < 3:
        logger.warning("give player_id/all item_id/all [num]")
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
    with db.player_scope(*(session.player_id for session in target_session)):
        for session in target_session:
            _give_to_player(session, cmds)


def _give_to_player(session, cmds):
    chrs = []
    for i in res["Character"]["character"]["datas"]:
        chrs.append(i["i_d"])
    if cmds[2] == "all":
        # 被动能力按数量叠加效果，全物品发放会把移速等属性放大到异常值。
        items = [
            item for item in make_item(0, 0, session.player_id, None, True)
            if item.main_item.item_tag != EBagItemTag.EBagItemTag_AbilityItem
        ]
        for tmp in items:
            if tmp.main_item.item_id in chrs:
                db.add_character(
                    session.player_id,
                    tmp.main_item.item_id,
                    tmp.main_item.character,
                )
            elif tmp.main_item.item_tag == EBagItemTag.EBagItemTag_Fashion:
                tmp.CopyFrom(item_mgr.grant_single_item(
                    session.player_id, tmp.main_item.item_id,
                    1 if len(cmds) < 4 else cmds[3],
                ))
            else:
                if tmp.main_item.item_tag not in [
                    EBagItemTag.EBagItemTag_Weapon,
                    EBagItemTag.EBagItemTag_Armor,
                    EBagItemTag.EBagItemTag_Poster,
                    EBagItemTag.EBagItemTag_Pet,
                    EBagItemTag.EBagItemTag_TreasureMap,
                ]:
                    item_b = db.get_item_detail(
                        session.player_id, tmp.main_item.item_id
                    )
                    if item_b:
                        tmp.ParseFromString(item_b)
                    if tmp.main_item.WhichOneof("item") == "base_item":
                        tmp.main_item.base_item.num += (
                            1 if len(cmds) < 4 else cmds[3]
                        )
                    db.set_item_detail(
                        session.player_id,
                        tmp.SerializeToString(),
                        tmp.main_item.item_id,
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
                elif tmp.main_item.item_tag == EBagItemTag.EBagItemTag_Fashion:
                    tmp.CopyFrom(item_mgr.grant_single_item(
                        session.player_id, tmp.main_item.item_id,
                        1 if len(cmds) < 4 else cmds[3],
                    ))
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
                            tmp.main_item.base_item.num += (
                                1 if len(cmds) < 4 else cmds[3]
                            )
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
    match = False
    target_session = []
    if len(cmds) < 3:
        logger.warning("tp player_id/all scene_id [channel_id]")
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

    rsp = ChangeSceneChannelRsp()
    rsp.status = StatusCode.StatusCode_OK
    rsp.scene_id = cmds[2]
    if len(cmds) > 3:
        rsp.channel_label = cmds[3]
    else:
        rsp.channel_label = 0

    for session in target_session:
        session.send(MsgId.ChangeSceneChannelRsp, rsp, 0)

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_LEAVE
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)

        rsp = SceneDataNotice()
        rsp.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, rsp, 0)

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_ENTER
        sd.player.CopyFrom(session.scene_player)
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)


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
