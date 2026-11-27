from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    CharacterLevelBreakReq,
    CharacterLevelBreakRsp,
    StatusCode,
    PackNotice,
    Character,
)
import utils.db as db
from utils import character_progression, item_mgr
from utils.res_loader import find_row
from utils import achieve_track

"""
# 角色突破 1041 1042
rule_need_item 校验+扣除改走 item_mgr.consume_items 原子入口
(原逐件循环在第 2 件不足时已吞掉第 1 件且不回 1400, 属静默损失);
包序对齐官方成功样本: Rsp → 1400 → 1720/1764/1718(帧尾)。
"""


@packet_handler(MsgId.CharacterLevelBreakReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterLevelBreakReq()

        rsp = CharacterLevelBreakRsp()
        req.ParseFromString(data)
        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK

        character_data = db.get_characters(session.player_id, req.char_id)
        if not character_data:
            rsp.status = StatusCode.StatusCode_CharNotExist
            rsp.char_id = req.char_id
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
            return

        character = Character()
        character.ParseFromString(character_data[0])

        # 获取角色当前最大等级
        current_max_level = character.max_level

        # 角色通过 rule_i_d 引用突破表，top_level 是当前阶段。
        config = character_progression.character_config(req.char_id)
        rule_id = config.get("rule_i_d") if config else None
        char_level_data = (
            find_row("Character", "level_rule", int(rule_id))
            if isinstance(rule_id, (int, str)) else None
        )

        if not char_level_data:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            rsp.char_id = req.char_id
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
            return

        stages = char_level_data.get("level_rule_info")
        if not isinstance(stages, (list, tuple)) or not stages:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
            return
        # 60→70、80→90 等阶段也必须逐级突破，不能按固定 +20 跳过。
        level_config = None
        for level_info in stages:
            if not isinstance(level_info, dict):
                continue
            top_level = level_info.get("top_level")
            if isinstance(top_level, (int, str)) and int(top_level) == current_max_level:
                level_config = level_info
                break

        if not level_config:
            rsp.status = StatusCode.StatusCode_CharacterSkillLvIsMax
            rsp.char_id = req.char_id
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
            return

        if character.level < current_max_level:
            rsp.status = StatusCode.StatusCode_Lv_Not_Enough
            rsp.char_id = req.char_id
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
            return
        next_max_level = level_config.get("top_max_level")
        needed = level_config.get("rule_need_item")
        if (
            not isinstance(next_max_level, (int, str))
            or not isinstance(needed, (list, tuple))
            or int(next_max_level) <= current_max_level
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
            return
        next_max_level = int(next_max_level)
        # 整体校验后统一扣除(要么全扣要么零变更)
        cost_list = []
        for need in needed:
            if (
                not isinstance(need, dict)
                or not isinstance(need.get("need_item_i_d"), (int, str))
                or not isinstance(need.get("need_item_count"), (int, str))
            ):
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
                return
            item_id, count = int(need["need_item_i_d"]), int(need["need_item_count"])
            if item_id <= 0 or count <= 0:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
                return
            cost_list.append((item_id, count))
        with achieve_track.batch(session):
            if cost_list and not item_mgr.consume_items(
                session.player_id,
                cost_list,
                pack_notice=notice,
                session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                rsp.char_id = req.char_id
                session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)
                return

            character.max_level = next_max_level
            db.set_character(
                session.player_id, req.char_id, character.SerializeToString()
            )

            rsp.status = StatusCode.StatusCode_OK
            rsp.char_id = req.char_id
            rsp.level = character.level
            rsp.exp = character.exp
            rsp.max_level = character.max_level

            # 成就: 角色突破(分角色 + 总计, 事件层归族)
            achieve_track.report(session, "character_break", match=req.char_id)
            session.send(MsgId.CharacterLevelBreakRsp, rsp, packet_id)  # 1041,1042
            if len(notice.items):
                session.send(MsgId.PackNotice, notice, 0)  # 1400
