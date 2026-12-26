from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import random

from proto.net_pb2 import (
    MakePropReq,
    MakePropRsp,
    PackNotice,
    LifeProficiencyNotice,
    StatusCode,
    LifeBaseInfo,
    LifeType,
)

import utils.db as db
import utils.life_achieve as life_achieve
from utils.res_loader import res
from utils import achieve_track, item_mgr, life_effects, life_rewards, life_skill_store


def _life_level(player_id):
    life_blob = db.get_life(player_id, LifeType.LIFE_TYPE_Making)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


@packet_handler(MsgId.MakePropReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = MakePropReq()
        req.ParseFromString(data)
        with db.player_scope(session.player_id):
            self._handle(session, req, packet_id)

    def _handle(self, session, req, packet_id):
        rsp = MakePropRsp()
        rsp.status = StatusCode.StatusCode_OK
        result = rsp.life_common_result
        result.life_type = LifeType.LIFE_TYPE_Making
        result.is_success = False
        conditions = life_achieve.proficiency_conditions(
            result.life_type, _life_level(session.player_id)
        )
        previous = life_achieve.proficiency_snapshot(session.player_id, conditions)

        # 配方表 Make.make_item: {i_d, need_formula_item_i_d(需拥有配方物品),
        recipe = None
        for e in res["Make"]["make_item"]["datas"]:
            if e.get("i_d") == req.make_id:
                recipe = e
                break
        if not recipe:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.MakePropRsp, rsp, packet_id)  # 1381,1382
            return

        # 制作等级校验(Make.make_item.make_level vs 生活等级)
        if recipe.get("make_level", 0) > _life_level(session.player_id):
            rsp.status = StatusCode.StatusCode_LifeLvNotEnough
            session.send(MsgId.MakePropRsp, rsp, packet_id)  # 1381,1382
            return

        # 配方物品校验(need_formula_item_i_d, 682/699 条配方有此字段)
        formula_id = recipe.get("need_formula_item_i_d")
        if formula_id:
            if item_mgr.get_num(session.player_id, formula_id) < 1:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH  # 未拥有配方
                session.send(MsgId.MakePropRsp, rsp, packet_id)  # 1381,1382
                return

        effects = life_skill_store.active_effects(session.player_id, result.life_type)
        materials = life_effects.material_costs(result.life_type, recipe, effects)
        needs = dict(materials)
        need_item_id = recipe.get("need_item_i_d")
        if need_item_id:
            needs[need_item_id] = needs.get(need_item_id, 0) + recipe.get(
                "need_item_count", 0
            )
        for item_id, count in needs.items():
            if item_mgr.get_num(session.player_id, item_id) < count:
                if item_id == 11:
                    rsp.status = StatusCode.StatusCode_EnergyNotEnough
                else:
                    rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.MakePropRsp, rsp, packet_id)  # 1381,1382
                return

        # 扣除消耗(成功失败均扣; need_time 制作耗时未模拟, 即时完成)
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        if not item_mgr.consume_items(
            session.player_id, list(needs.items()), pack_notice=pack, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.MakePropRsp, rsp, packet_id)
            return

        # 按 successful_probability 判定成败, 成功发放成品 get_item_i_d
        if random.random() < life_effects.success_rate(result.life_type, recipe, effects):
            result.is_success = True
            get_item_id = recipe.get("get_item_i_d", req.make_id)
            item_mgr.grant_items(
                session.player_id, [(get_item_id, 1)],
                rsp_items=result.result_items, pack_notice=pack, session=session,
            )
            # 生活图鉴计数
            if result.is_success:
                db.add_life_craft_count(session.player_id, 3, get_item_id, 1)
                # 成就: 成功制作 + 制作[成品](事件层归族)
                achieve_track.report(session, "craft_furniture", match=get_item_id)
            life_effects.finish_craft(session, result.life_type, effects, materials, result, pack)
            life_rewards.grant_success_bonus(session, pack_notice=pack, rsp_items=result.result_items)
        session.send(MsgId.PackNotice, pack, 0)  # 1400

        # 增加制作熟练度并推送通知
        life_blob = db.get_life(session.player_id, LifeType.LIFE_TYPE_Making)
        info = LifeBaseInfo(life_type=LifeType.LIFE_TYPE_Making, level=1)
        if life_blob:
            info.ParseFromString(life_blob)
        info.proficiency_value += life_achieve.proficiency_gain(
            session.player_id, conditions, previous
        )
        db.set_life(
            session.player_id,
            LifeType.LIFE_TYPE_Making,
            info.SerializeToString(),
        )
        notice = LifeProficiencyNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.life_proficiency.life_type = LifeType.LIFE_TYPE_Making
        notice.life_proficiency.proficiency_value = info.proficiency_value
        session.send(MsgId.LifeProficiencyNotice, notice, 0)  # 1368
        life_achieve.notify(session, LifeType.LIFE_TYPE_Making, previous)

        session.send(MsgId.MakePropRsp, rsp, packet_id)  # 1381,1382
