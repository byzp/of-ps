import random

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    SewingReq,
    SewingRsp,
    PackNotice,
    LifeProficiencyNotice,
    LifeBaseInfo,
    LifeType,
    StatusCode,
)

import utils.db as db
import utils.life_achieve as life_achieve
from utils import achieve_track, item_mgr, life_effects, life_rewards, life_skill_store
from utils.res_loader import res

def _life_level(player_id):
    """当前纺织生活等级(无记录按 1)"""
    life_blob = db.get_life(player_id, LifeType.LIFE_TYPE_Sewing)
    if life_blob and isinstance(life_blob, (bytes, bytearray)):
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


"""
# 纺织(缝纫) 1385 1386 —— 配方表 Spin.spin_item(纺织=Spin)
# {i_d, spin_level, need_item_i_d/need_item_count(精力11),
#  spin_items(材料), successful_probability, get_item_i_d(成品)}
# 行为与早期烹饪/手工艺同口径:
#   校验配方 → 等级 → 汇总精力+材料 → 扣耗(PackNotice) →
#   按概率判定成败 → 成功发放成品并计入图鉴/成就 → 结算本级任务熟练度
"""


@packet_handler(MsgId.SewingReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SewingReq()
        req.ParseFromString(data)
        with db.player_scope(session.player_id):
            self._handle(session, req, packet_id)

    def _handle(self, session, req, packet_id):
        rsp = SewingRsp()
        rsp.status = StatusCode.StatusCode_OK
        result = rsp.life_common_result
        result.life_type = LifeType.LIFE_TYPE_Sewing
        result.is_success = False
        level = _life_level(session.player_id)
        conditions = life_achieve.proficiency_conditions(result.life_type, level)
        previous = life_achieve.proficiency_snapshot(session.player_id, conditions)

        # 查配方
        recipe = None
        for e in res["Spin"]["spin_item"]["datas"]:
            if e.get("i_d") == req.sewing_id:
                recipe = e
                break
        if not recipe:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.SewingRsp, rsp, packet_id)  # 1385,1386
            return

        # 纺织等级校验(spin_level vs 生活等级)
        if recipe.get("spin_level", 0) > _life_level(session.player_id):
            rsp.status = StatusCode.StatusCode_LifeLvNotEnough
            session.send(MsgId.SewingRsp, rsp, packet_id)
            return

        effects = life_skill_store.active_effects(session.player_id, result.life_type)
        materials = life_effects.material_costs(result.life_type, recipe, effects)
        needs = dict(materials)
        need_item_id = recipe.get("need_item_i_d")
        if need_item_id:
            needs[need_item_id] = needs.get(need_item_id, 0) + recipe.get(
                "need_item_count", 0
            )
        # 扣除消耗(成功失败均扣; need_time 织造耗时不延迟下发, 即时完成)
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        if not item_mgr.consume_items(session.player_id, list(needs.items()), pack_notice=pack, session=session):
            rsp.status = (
                StatusCode.StatusCode_EnergyNotEnough
                if item_mgr.get_num(session.player_id, 11) < needs.get(11, 0)
                else StatusCode.StatusCode_ITEM_NOT_ENOUGH
            )
            session.send(MsgId.SewingRsp, rsp, packet_id)
            return

        # 按 successful_probability 判定成败, 成功发放成品 get_item_i_d
        if random.random() < life_effects.success_rate(result.life_type, recipe, effects):
            result.is_success = True
            get_item_id = recipe.get("get_item_i_d", req.sewing_id)
            # 服装使用outfit结构，不能写base_item，否则会清空oneof中的服装数据。
            item_mgr.grant_items(
                session.player_id, [(get_item_id, 1)],
                rsp_items=result.result_items, pack_notice=pack, session=session,
            )
            # 生活图鉴计数
            db.add_life_craft_count(session.player_id, 5, get_item_id, 1)
            # 成就: 成功织造/纺织加工/制作[成品](事件层归族)
            achieve_track.report(session, "craft_sewing", match=get_item_id)
            if recipe.get("new_spin_type") == 1:
                achieve_track.report(session, "craft_sewing_process")
            life_effects.finish_craft(session, result.life_type, effects, materials, result, pack)
            life_rewards.grant_success_bonus(session, pack_notice=pack, rsp_items=result.result_items)

        session.send(MsgId.PackNotice, pack, 0)

        life_blob = db.get_life(session.player_id, LifeType.LIFE_TYPE_Sewing)
        info = LifeBaseInfo(life_type=LifeType.LIFE_TYPE_Sewing, level=1)
        if life_blob and isinstance(life_blob, (bytes, bytearray)):
            info.ParseFromString(life_blob)
        info.proficiency_value += life_achieve.proficiency_gain(
            session.player_id, conditions, previous
        )
        db.set_life(
            session.player_id,
            LifeType.LIFE_TYPE_Sewing,
            info.SerializeToString(),
        )
        notice = LifeProficiencyNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.life_proficiency.life_type = LifeType.LIFE_TYPE_Sewing
        notice.life_proficiency.proficiency_value = info.proficiency_value
        session.send(MsgId.LifeProficiencyNotice, notice, 0)  # 1368
        life_achieve.notify(session, LifeType.LIFE_TYPE_Sewing, previous)

        session.send(MsgId.SewingRsp, rsp, packet_id)  # 1385,1386
