from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import random

from proto.net_pb2 import (
    CookingFoodReq,
    CookingFoodRsp,
    PackNotice,
    StatusCode,
    LifeBaseInfo,
    LifeType,
    LifeProficiencyNotice,
)

import utils.db as db
import utils.life_achieve as life_achieve
from utils import item_mgr
from utils.res_loader import res
from utils import achieve_track, life_effects, life_rewards, life_skill_store

_DARK_FOOD_ID = 5013000


def _life_level(player_id):
    life_blob = db.get_life(player_id, LifeType.LIFE_TYPE_Cooking)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


@packet_handler(MsgId.CookingFoodReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CookingFoodReq()
        req.ParseFromString(data)
        with db.player_scope(session.player_id):
            self._handle(session, req, packet_id)

    def _handle(self, session, req, packet_id):
        rsp = CookingFoodRsp()
        rsp.status = StatusCode.StatusCode_OK
        result = rsp.life_common_result
        result.life_type = LifeType.LIFE_TYPE_Cooking
        result.is_success = False

        # 配方表 Cooking.cook_food: {i_d, need_formula_item_i_d(68/89 条有),
        food = None
        for e in res.get("Cooking", {}).get("cook_food", {}).get("datas", ()) or ():
            if e.get("i_d") == req.food_id:
                food = e
                break
        if not food:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CookingFoodRsp, rsp, packet_id)
            return

        # 烹饪等级校验(Cooking.cook_food.cook_level vs 生活等级)
        if food.get("cook_level", 0) > _life_level(session.player_id):
            rsp.status = StatusCode.StatusCode_LifeLvNotEnough
            session.send(MsgId.CookingFoodRsp, rsp, packet_id)
            return

        # 食谱物品校验(need_formula_item_i_d)
        formula_id = food.get("need_formula_item_i_d")
        if formula_id:
            if item_mgr.get_num(session.player_id, formula_id) < 1:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH  # 未拥有食谱
                session.send(MsgId.CookingFoodRsp, rsp, packet_id)
                return

        effects = life_skill_store.active_effects(session.player_id, result.life_type)
        materials = life_effects.material_costs(result.life_type, food, effects)
        # 食材减免后再校验库存；精力仍按配方原数扣除。
        needs = dict(materials)
        need_item_id = food.get("need_item_i_d")
        if need_item_id:
            needs[need_item_id] = needs.get(need_item_id, 0) + food.get(
                "need_item_count", 0
            )

        # 整体校验: 任一物品不足则拒绝
        for item_id, count in needs.items():
            if item_mgr.get_num(session.player_id, item_id) < count:
                if item_id == 11:
                    rsp.status = StatusCode.StatusCode_EnergyNotEnough
                else:
                    rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.CookingFoodRsp, rsp, packet_id)
                return

        # 同一行为先响应，再统一推送成就和任务。
        with achieve_track.batch(session):
            self._cook(session, req, rsp, packet_id, food, needs, materials, effects)

    def _cook(self, session, req, rsp, packet_id, food, needs, materials, effects):
        result = rsp.life_common_result
        # 扣除消耗(成功失败均扣; need_time 烹饪耗时未模拟, 即时完成)
        cost_list = [(iid, cnt) for iid, cnt in needs.items()]
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        if not item_mgr.consume_items(
            session.player_id, cost_list, pack_notice=rsp1, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.CookingFoodRsp, rsp, packet_id)
            return

        # 成功和失败任务都在事件计数递增前保存本级任务进度。
        conditions = life_achieve.proficiency_conditions(
            LifeType.LIFE_TYPE_Cooking, _life_level(session.player_id)
        )
        previous = life_achieve.proficiency_snapshot(session.player_id, conditions)
        # 按 successful_probability 判定成败, 成功发放成品 get_item_i_d
        if random.random() < life_effects.success_rate(result.life_type, food, effects, req.has_camp_fire):
            result.is_success = True
            get_item_id = food["get_item_i_d"]
            extra_chance = life_effects.value(effects, 3)
            count = 2 if extra_chance > 0 and random.random() < extra_chance else 1
            result.is_lucky_return = count > 1
            db.add_life_craft_count(session.player_id, 1, get_item_id, count)
            item_mgr.grant_items(
                session.player_id,
                [(get_item_id, count)],
                rsp_items=result.result_items,
                pack_notice=rsp1,
                session=session,
            )
            # result_items 填本次获得量，PackNotice 填库存总量。
            # 成就: 烹饪成功一次上报(制作/菜谱成品/炉具由事件层归族)
            achieve_track.report(
                session,
                "cook",
                recipe=get_item_id,
                tool=food.get("new_cook_tool_type"),
            )
            life_rewards.grant_success_bonus(session, count, pack_notice=rsp1, rsp_items=result.result_items)

        else:
            # 成就: 烹饪失败
            achieve_track.report(session, "cook_fail")
            # 失败返还食材(精力不返还)，并额外发放一份黑暗料理。
            refunds = []
            for ing_id, ing_count in materials.items():
                if ing_id and ing_count > 0:
                    refunds.append((ing_id, ing_count))
                    returned = result.skill_return_items.add()
                    returned.CopyFrom(item_mgr.base_item(ing_id, ing_count))
            item_mgr.grant_items(
                session.player_id,
                refunds,
                pack_notice=rsp1,
                session=session,
            )
            # 客户端只取 result_items[0] 展示成品；食材返还用专用字段。
            item_mgr.grant_items(
                session.player_id,
                [(_DARK_FOOD_ID, 1)],
                rsp_items=result.result_items,
                pack_notice=rsp1,
                session=session,
            )
            # 黑暗料理属于已获得的烹饪成品，推进其专属菜谱成就；
            # 失败本身不计入普通成功烹饪次数。
            achieve_track.add(session, 20, match=_DARK_FOOD_ID)

        life_blob = db.get_life(session.player_id, LifeType.LIFE_TYPE_Cooking)
        info = LifeBaseInfo(life_type=LifeType.LIFE_TYPE_Cooking, level=1)
        if life_blob:
            info.ParseFromString(life_blob)
        info.proficiency_value += life_achieve.proficiency_gain(
            session.player_id, conditions, previous
        )
        db.set_life(
            session.player_id, LifeType.LIFE_TYPE_Cooking, info.SerializeToString()
        )
        prof_notice = LifeProficiencyNotice(status=StatusCode.StatusCode_OK)
        prof_notice.life_proficiency.life_type = LifeType.LIFE_TYPE_Cooking
        prof_notice.life_proficiency.proficiency_value = info.proficiency_value
        session.send(MsgId.LifeProficiencyNotice, prof_notice, 0)
        life_achieve.notify(session, LifeType.LIFE_TYPE_Cooking, previous)

        session.send(MsgId.CookingFoodRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, rsp1, 0)
        # 教学条件168由成功烹饪事件统一计数；失败不能完成教学任务。
