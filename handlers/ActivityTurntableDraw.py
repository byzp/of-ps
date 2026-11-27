from config import Config
import random
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ActivityTurntableDrawReq,
    ActivityTurntableDrawRsp,
    StatusCode,
    PackNotice,
    ActivityTurntableDataNotice,
)
import utils.db as db
from utils import achieve_track, activity_state, item_mgr
from utils.res_loader import table_rows

"""
# 活动扭蛋 2635 2636：首个单抽按 TurntableFirstOneNeed 使用菱石，
# 十连不使用单抽折扣；主题款抽完后赠送剩余库存，未使用抽数不扣币。
# 记录兼作库存计数，抽取后同步 ActivityTurntableDataNotice。
"""


def _turntable_cfg(activity_id):
    return activity_state.turntable_config(activity_id)


@packet_handler(MsgId.ActivityTurntableDrawReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActivityTurntableDrawReq()
        req.ParseFromString(data)
        with activity_state.turntable_lock(session.player_id):
            self._draw(session, req, packet_id)

    def _draw(self, session, req, packet_id):
        rsp = ActivityTurntableDrawRsp()
        rsp.activity_id = req.activity_id

        cfg = _turntable_cfg(req.activity_id)
        items = activity_state.turntable_pool_items(cfg)
        if not items:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)  # 2635,2636
            return

        if not 1 <= req.draw_times <= Config.TURNTABLE_MAX_DRAW_TIMES:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
            return
        cost_item, one_num = cfg.get("cost_item_i_d"), cfg.get("one_need_item_num")
        if not isinstance(cost_item, (int, str)) or not isinstance(one_num, (int, str)):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
            return
        cost_item, one_num = int(cost_item), int(one_num)
        if cost_item <= 0 or one_num <= 0:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
            return

        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK

        # 各格已抽次数(以持久化抽奖记录计, 校验 limit_num)
        used = db.get_turntable_used_counts(session.player_id, req.activity_id)
        is_first = not db.has_turntable_drawn(session.player_id, req.activity_id)

        themes = [item for item in items if item["is_special"]]
        # 先规划有偿抽取，主题款耗尽时立即停止，不扣未使用的抽数。
        plan = []
        for _ in range(req.draw_times):
            if themes and all(used.get(it["index"], 0) >= it["limit_num"] for it in themes):
                break
            avail = [
                it
                for it in items
                if used.get(it["index"], 0) < it["limit_num"]
            ]
            if not avail:
                break
            weights = [it.get("weight", 0) for it in avail]
            if sum(weights) > 0:
                hit = random.choices(avail, weights=weights)[0]
            else:
                hit = random.choice(avail)
            used[hit["index"]] = used.get(hit["index"], 0) + 1
            plan.append(hit)

        gifts = []
        if themes and all(used.get(it["index"], 0) >= it["limit_num"] for it in themes):
            for it in items:
                remaining = max(0, it["limit_num"] - used.get(it["index"], 0))
                gifts.extend([it] * remaining)
        if not plan and not gifts:
            rsp.status = StatusCode.StatusCode_TURNTABLE_NO_REWARD_REMAIN
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)  # 2635,2636
            return

        costs = [(cost_item, len(plan) * one_num)] if plan else []
        if plan and is_first and req.draw_times == 1:
            values = next(
                (row.get("values") for row in table_rows("GlobalConfig", "config")
                 if isinstance(row, dict) and row.get("key") == "TurntableFirstOneNeed"),
                None,
            )
            if (
                not isinstance(values, (list, tuple)) or len(values) != 2
                or any(not isinstance(value, (int, str)) for value in values)
            ):
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
                return
            first_item, first_num = map(int, values)
            if first_item <= 0 or first_num <= 0:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
                return
            costs = [(first_item, first_num)]

        with achieve_track.batch(session):
            if not item_mgr.consume_items(session.player_id, costs, pack_notice=pack, session=session):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
                return
            now = int(time.time())
            rewards = []
            for it in plan + gifts:
                db.add_turntable_record(
                    session.player_id, req.activity_id, it["index"], it["item_i_d"], it["item_num"], now
                )
                rewards.append((it["item_i_d"], it["item_num"]))
            rsp.status = StatusCode.StatusCode_OK
            rsp.reward_indexes.extend(it["index"] for it in plan)
            item_mgr.grant_items(
                session.player_id, rewards, rsp_items=rsp.rewards, pack_notice=pack, session=session
            )
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
            session.send(MsgId.PackNotice, pack, 0)
            notice = ActivityTurntableDataNotice(status=StatusCode.StatusCode_OK)
            activity_state.fill_turntable_info(session.player_id, req.activity_id, notice.activities.add())
            session.send(MsgId.ActivityTurntableDataNotice, notice, 0)
