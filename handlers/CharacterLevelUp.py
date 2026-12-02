from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    CharacterLevelUpReq,
    CharacterLevelUpRsp,
    StatusCode,
    PackNotice,
    Character,
)

import utils.db as db
from utils import character_progression, item_mgr
from utils.res_loader import find_row
from utils import achieve_track

"""
# 角色升级 1039 1040，支持批量饮料连升多级。
经验源为 Item.relate_i_d，曲线按 Character.growth_level_i_d 读取
level_info 的 level/need_exp。所有配置及升级计算在扣饮料前完成。
包序: Rsp → 1400(饮料消耗回显, 官方每次升级必有) → 帧尾成就/任务。
先校验角色存在, 再原子扣道具(原实现角色不存在时饮料已扣)。
"""


def _exp_per_item(item_id):
    row = find_row("Item", "item", item_id)
    value = row.get("relate_i_d") if row else None
    return int(value) if isinstance(value, (int, str)) else 0


@packet_handler(MsgId.CharacterLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterLevelUpReq()
        req.ParseFromString(data)

        rsp = CharacterLevelUpRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 角色必须先存在(不满足则零消耗零变更)
        character_data_list = db.get_characters(session.player_id, req.char_id)
        if not character_data_list:
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)  # 1039,1040
            return

        item_ids = Config.CHARACTER_LEVEL_UP_ENERGY_ITEMS
        if len(req.nums) > len(item_ids) or any(num < 0 for num in req.nums):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
            return
        character = Character()
        character.ParseFromString(character_data_list[0])
        if character.level >= character.max_level:
            rsp.status = StatusCode.StatusCode_CharacterSkillLvIsMax
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
            return
        curve = character_progression.level_curve(req.char_id)
        nums = list(req.nums) + [0] * (len(item_ids) - len(req.nums))
        costs = []
        total_exp = 0
        for idx, item_id in enumerate(item_ids):
            q = nums[idx]
            if q > 0:
                exp_per_item = _exp_per_item(item_id)
                if exp_per_item <= 0:
                    rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                    session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
                    return
                costs.append((item_id, q))
                total_exp += q * exp_per_item
        if not character_progression.add_exp(character, total_exp, curve):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
            return

        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK
        with achieve_track.batch(session):
            if costs and not item_mgr.consume_items(
                session.player_id,
                costs,
                pack_notice=notice,
                session=session,
            ):
                # 任一饮料不足: 整单不扣不发
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
                return
            achieve_track.report(
                session, "energy_drink", amount=sum(int(n or 0) for n in nums)
            )

            new_level, new_exp = character.level, character.exp
            db.set_character(
                session.player_id, req.char_id, character.SerializeToString()
            )
            character_progression.unlock_level_heads(session, character, notice)
            character_progression.update_scene_level(session, character)
            # 成就: 分角色等级35 / N个角色达到X级79 /
            # 队长等级36(队长角色升级时判定)。类型35按角色 id 参数匹配。
            achieve_track.report(
                session,
                "character_level",
                match=req.char_id,
                level=new_level,
            )
            achieve_track.character_level_count(session)
            if achieve_track.captain_id(session.player_id) == req.char_id:
                achieve_track.captain_level(session, new_level)

            rsp.char_id = req.char_id
            rsp.level = new_level
            rsp.exp = new_exp
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)  # 1039,1040
            if len(notice.items):
                session.send(MsgId.PackNotice, notice, 0)  # 1400
