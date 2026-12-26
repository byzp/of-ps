from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import random
import threading

from proto.net_pb2 import (
    FishingReq,
    FishingRsp,
    StatusCode,
    FishingResultNotice,
    LifeBaseInfo,
    LifeProficiencyNotice,
    LifeType,
    EBagItemTag,
)

import utils.db as db
import utils.life_achieve as life_achieve
from utils import item_mgr, life_effects, life_rewards, life_skill_store
from utils.res_loader import find_row, res
from utils import achieve_track
from utils.pb_create import make_Achieve


def _fishing_level(player_id):
    life_blob = db.get_life(player_id, LifeType.LIFE_TYPE_Fishing)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


def _cast_cost(level):
    """每次垂钓消耗查 Fishing.fishing_level(i_d=垂钓等级) 的
    need_item_i_d/need_item_count(全表 1~10 级均为精力11 x1)"""
    row = find_row("Fishing", "fishing_level", level)
    if row is None or not row.get("need_item_i_d") or not row.get("need_item_count"):
        return None
    return row["need_item_i_d"], row["need_item_count"]


@packet_handler(MsgId.FishingReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FishingReq()
        req.ParseFromString(data)
        with db.player_scope(session.player_id):
            self._handle(session, req, packet_id)

    def _handle(self, session, req, packet_id):
        rsp = FishingRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.is_cancel = req.is_cancel
        if req.is_cancel:
            session.fishing = False
            session.fishing_cast = None
            timer = getattr(session, "fishing_timer", None)
            if timer is not None:
                timer.cancel()
            session.fishing_timer = None
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return
        if getattr(session, "fishing", False):
            rsp.status = StatusCode.StatusCode_IS_FISHING
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return
        bait = find_row("Item", "item", req.fishing_box_id)
        if bait is None or bait.get("new_bag_item_tag") != EBagItemTag.EBagItemTag_Baitbox:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return

        fishing_level = _fishing_level(session.player_id)
        cost = _cast_cost(fishing_level)
        if cost is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return
        cost_item_id, cost_count = cost
        costs = [(cost_item_id, cost_count), (req.fishing_box_id, 1)]
        if any(item_mgr.get_num(session.player_id, item_id) < count for item_id, count in costs):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return
        session.fishing = True
        cast = object()
        session.fishing_cast = cast
        rsp.fishing_event_result.cost_endurance = cost_count
        effects = life_skill_store.active_effects(session.player_id, LifeType.LIFE_TYPE_Fishing)
        base_time = random.randint(3, 20)
        time_reduction = max(0, min(1, life_effects.value(effects, 13)))
        total_time = max(1, base_time - int(base_time * time_reduction + 1e-9))
        rsp.fishing_event_result.cost_time = total_time
        while total_time > 1:
            event = rsp.fishing_event_result.fishing_event_list.add()
            event_s = random.sample(res["Fishing"]["fishing_event"]["datas"], 1)[0]
            event.i_d = event_s["i_d"]
            event.index = random.sample(event_s["fishing_event_items"], 1)[0]["index"]
            total_time -= 5
        # 保留原有 50% 基础成功率；技能以百分点加成，仅在原本失败时补判。
        has_fish = random.randint(0, 1)
        success_bonus = max(0, min(0.5, life_effects.value(effects, 11)))
        if not has_fish and success_bonus:
            has_fish = random.random() < success_bonus * 2
        fish_id = 0
        fish_count = 1
        if (
            has_fish
        ):  # 鱼获计入任务/成就进度(见捕获后 make_Achieve); 额外鱼竿耐久表无配置
            # 鱼按 Fishing.fishing_info 的 need_level<=垂钓等级 且 is_show 过滤,
            # 长度取该鱼 min_size~max_size
            candidates = [
                f
                for f in res["Fishing"]["fishing_info"]["datas"]
                if f.get("is_show") and f.get("need_level", 1) <= fishing_level
            ]
            if not candidates:
                candidates = list(res["Fishing"]["fishing_info"]["datas"])
            # u_i_type_i_d 的 1/2/3 分别对应小/中/大型鱼；classify 是鱼/海产/杂物分类。
            size_effects = {1: 14, 2: 15, 3: 16}
            weights = [1 + max(0, life_effects.value(effects, size_effects.get(f.get("u_i_type_i_d"))))
                       for f in candidates]
            if any(weight > 1 for weight in weights):
                fish_s = random.choices(candidates, weights=weights, k=1)[0]
            else:
                fish_s = random.sample(candidates, 1)[0]
            fish_id = fish_s["i_d"]
            fish = rsp.fishing_event_result.fish_infos.add()
            fish.i_d = fish_id
            fish.length = random.uniform(
                fish_s.get("min_size", 1), fish_s.get("max_size", 200)
            )
            extra_chance = life_effects.value(effects, 12)
            if extra_chance > 0 and random.random() < extra_chance:
                fish_count = 2
                rsp.fishing_event_result.fish_infos.add().CopyFrom(fish)
        session.send(MsgId.FishingRsp, rsp, packet_id)  # 1397,1398

        # 等待上钩时间不阻塞包处理队列(否则心跳/其他请求被饿死):
        # FishingRsp 已即时返回, 结果通知按 cost_time 延迟下发
        def _finish():
            with db.player_scope(session.player_id):
                if (not session.fishing or session.running is False
                        or getattr(session, "fishing_cast", None) is not cast):
                    return
                session.fishing = False
                session.fishing_cast = None
                session.fishing_timer = None
                result = FishingResultNotice()
                if not item_mgr.consume_items(session.player_id, costs,
                        pack_notice=result, session=session):
                    result.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                    session.send(MsgId.FishingResultNotice, result, 0)
                    return
                # 经验只来自当前等级任务；成功、失败都按任务配置结算。
                conditions = life_achieve.proficiency_conditions(
                    LifeType.LIFE_TYPE_Fishing, _fishing_level(session.player_id)
                )
                previous = life_achieve.proficiency_snapshot(session.player_id, conditions)
                if has_fish:
                    item_mgr.grant_items(session.player_id, [(fish_id, fish_count)],
                        pack_notice=result, session=session)
                    db.add_life_craft_count(session.player_id, LifeType.LIFE_TYPE_Fishing, fish_id, fish_count)
                    life_rewards.grant_success_bonus(session, fish_count, pack_notice=result)
                result.status = StatusCode.StatusCode_OK
                session.send(MsgId.FishingResultNotice, result, 0)
                # 只有有效结算才更新鱼获、熟练度和成就。
                if has_fish:
                    make_Achieve(session, fish_id)
                    achieve_track.report(session, "fish", fish=fish_id, day=fish_s.get("new_day_type"),
                                         classify=fish_s.get("new_fish_classify_type"))
                else:
                    achieve_track.report(session, "fish_fail")
                life_blob = db.get_life(session.player_id, LifeType.LIFE_TYPE_Fishing)
                life_info = LifeBaseInfo(life_type=LifeType.LIFE_TYPE_Fishing, level=1)
                if life_blob:
                    life_info.ParseFromString(life_blob)
                gain = life_achieve.proficiency_gain(session.player_id, conditions, previous)
                if gain:
                    life_info.proficiency_value += gain
                    db.set_life(session.player_id, LifeType.LIFE_TYPE_Fishing, life_info.SerializeToString())
                    prof_notice = LifeProficiencyNotice(status=StatusCode.StatusCode_OK)
                    prof_notice.life_proficiency.life_type = LifeType.LIFE_TYPE_Fishing
                    prof_notice.life_proficiency.proficiency_value = life_info.proficiency_value
                    session.send(MsgId.LifeProficiencyNotice, prof_notice, 0)
                life_achieve.notify(session, LifeType.LIFE_TYPE_Fishing, previous)

        _timer = threading.Timer(rsp.fishing_event_result.cost_time, _finish)
        session.fishing_timer = _timer
        _timer.daemon = True
        _timer.start()
