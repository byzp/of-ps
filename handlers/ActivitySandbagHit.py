from config import Config
import random
import time
import threading
from threading import Lock

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ActivitySandbagHitReq,
    ActivitySandbagHitRsp,
    ActivitySandbagDropNotice,
    StatusCode,
)
import utils.db as db
from utils import achieve_track, refresh
from utils.res_loader import res

"""
# 打沙袋: 上报打击 4503 4504 -> 掉落宝箱通知 4508
配置来源 InteractionActivity.json activity_interaction(表内仅 i_d=10001, object_i_d=10301):
activity_interaction_item: {index, reward_pool_group_i_d 宝箱奖池(Reward.reward_pool),
output_ceiling 产出上限, reset_type 1=每日重置(缺省不重置), special_type}
每次打击最多掉 1 个宝箱, 从未达上限的池里随机; 宝箱经 ActivitySandbagReward 领取
"""

# 两个沙袋请求共用业务锁；数据库执行和持锁由顶层 db 对象负责。
lock_sandbag = Lock()


def interaction_cfg(activity_id):
    """activity_interaction 行; 活动 id 不匹配时容错取表内第一条(表内仅一条)"""
    rows = res["InteractionActivity"]["activity_interaction"]["datas"]
    for row in rows:
        if row.get("i_d") == activity_id:
            return row
    if rows:
        return rows[0]
    return None


def player_state(player_id):
    """取(必要时创建)玩家沙袋内存态并处理每日重置; 须在 lock_sandbag 内调用"""
    day = str(refresh.day_index())
    st = db.get_sandbag_state(player_id, include_history=False)
    if st is None:
        st = {
            "day": day,
            "daily_drops": {},
            "life_drops": {},
            "boxes": [],
            "next_seq": 1,
            "server_claimed": set(),
        }
    elif st["day"] != day:
        st["day"] = day
        st["daily_drops"] = {}  # reset_type=1 的池每日重置
    return st


@packet_handler(MsgId.ActivitySandbagHitReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActivitySandbagHitReq()
        req.ParseFromString(data)

        rsp = ActivitySandbagHitRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.activity_id = req.activity_id
        rsp.npc_id = req.npc_id
        rsp.hit_count = req.hit_count

        cfg = interaction_cfg(req.activity_id)
        items = cfg.get("activity_interaction_item", ()) if cfg else ()
        hits = (
            min(req.hit_count, Config.SANDBAG_MAX_HIT_PER_REQUEST)
            if req.hit_count > 0
            else 0
        )

        new_boxes = []
        if items:
            now = int(time.time())
            with lock_sandbag:
                st = player_state(session.player_id)
                for _ in range(hits):
                    avail = []
                    for it in items:
                        idx = it.get("index", 0)
                        ceiling = it.get("output_ceiling", 0)
                        drops = (
                            st["daily_drops"]
                            if it.get("reset_type", 0) == 1
                            else st["life_drops"]
                        )
                        if drops.get(idx, 0) < ceiling:
                            avail.append((it, drops))
                    if not avail:
                        break  # 全部池达产出上限
                    it, drops = random.choice(avail)
                    idx = it.get("index", 0)
                    drops[idx] = drops.get(idx, 0) + 1
                    box = {
                        "seq": st["next_seq"],
                        "pool_id": it.get("reward_pool_group_i_d", 0),
                        "create_time": now,
                        "used": False,
                    }
                    st["next_seq"] += 1
                    st["boxes"].append(box)
                    new_boxes.append(box)
                db.set_sandbag_state(session.player_id, st, boxes=new_boxes, claims=())

        session.send(MsgId.ActivitySandbagHitRsp, rsp, packet_id)  # 4503,4504

        # 成就按成功处理的攻击次数计数，而不是按掉落宝箱数计数。每日首击
        # 使用带日期的持久化领取键去重，避免重试请求重复推进184。
        object_id = cfg.get("object_i_d") if cfg else 0
        if object_id and req.npc_id == object_id and hits:
            first_today = db.try_claim(
                session.player_id,
                "ach_sandbag_day",
                f"{cfg.get('i_d', req.activity_id)}:{refresh.day_index()}",
            )
            with achieve_track.batch(session):
                achieve_track.report(
                    session, "sandbag_hit", match=req.npc_id, amount=hits
                )
                if first_today:
                    achieve_track.report(session, "sandbag_day", match=req.npc_id)

        if new_boxes:
            notice = ActivitySandbagDropNotice()
            notice.status = StatusCode.StatusCode_OK
            notice.activity_id = req.activity_id
            for box in new_boxes:
                b = notice.box_list.add()
                b.seq = box["seq"]
                b.pool_id = box["pool_id"]
                b.create_time = box["create_time"]
                b.use_status = False
            session.send(MsgId.ActivitySandbagDropNotice, notice, 0)  # 4508
