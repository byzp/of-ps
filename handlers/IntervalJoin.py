from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    IntervalJoinReq,
    IntervalJoinRsp,
    FriendStatus,
    PackNotice,
    StatusCode,
)
import utils.garden_state as garden_state
from utils import db, item_mgr

"""
# 加入好友的间隙帮忙加速 1835 1836 -> 1832
配置来源 Explore.json explore_interval:
- retention_time(秒): 间隙保留时长, 超过后不可再加入(INTERVAL_OVERDUE)
- member_count: 成员加入时消耗的need_item_i_d数量，不作为人数上限
- 每人帮忙缩短 time/member_count 秒: 表中无单次加速字段,
  按"满员恰好加速完整个 time"推算(机制为推测, 数值来自表)
"""


@packet_handler(MsgId.IntervalJoinReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = IntervalJoinReq()
        req.ParseFromString(data)

        with garden_state.interval_lock(req.friend_id):
            self._join(session, req, packet_id)

    def _join(self, session, req, packet_id):
        rsp = IntervalJoinRsp()
        rsp.friend_id = str(req.friend_id)

        if req.friend_id == session.player_id or any(
            db.get_friend_info(player_id, friend_id, "friend_status")[0] != FriendStatus.FriendStatus_FRIEND
            for player_id, friend_id in ((session.player_id, req.friend_id), (req.friend_id, session.player_id))
        ):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)
            return

        info = garden_state.get_interval(req.friend_id)
        if info is None or not info["finish_time"]:
            rsp.status = StatusCode.StatusCode_INTERVAL_NOT_EXISTS
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)
            return
        cfg = garden_state.interval_cfg(info["interval_id"])
        rsp.explore_id = info["interval_id"]
        rsp.finish_time = info["finish_time"]

        now = garden_state.now_ms()
        if info["finish_time"] <= now:
            # 已完成的间隙不能再帮忙
            rsp.status = StatusCode.StatusCode_INTERVAL_FINISH
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)  # 1835,1836
            return

        # 保留期校验(explore_interval.retention_time, 秒)
        retention_ms = (cfg.get("retention_time", 0) if cfg else 0) * 1000
        if retention_ms and now >= info["create_time"] + retention_ms:
            rsp.status = StatusCode.StatusCode_INTERVAL_OVERDUE
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)  # 1835,1836
            return

        if any(m["player_id"] == session.player_id for m in info["member"]):
            # 已参与过: 幂等返回当前状态, 不重复加速
            rsp.status = StatusCode.StatusCode_OK
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)  # 1835,1836
            return

        if cfg is None or not cfg.get("time") or not cfg.get("member_count"):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)
            return

        pack = PackNotice(status=StatusCode.StatusCode_OK)
        if not item_mgr.consume_items(
            session.player_id, [(cfg["need_item_i_d"], cfg["member_count"])],
            pack_notice=pack, session=session,
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.IntervalJoinRsp, rsp, packet_id)
            return

        # 加速: 每人缩短 time/member_count 秒(见文件头注释)
        speed_up_ms = cfg["time"] * 1000 // cfg["member_count"]
        info["finish_time"] = max(now, info["finish_time"] - speed_up_ms)

        info["member"].append(
            {
                "player_id": session.player_id,
                "nick_name": session.player_name,
                "head": session.avatar_id,
                "join_time": now,
                "is_reward": False,
            }
        )

        rsp.status = StatusCode.StatusCode_OK
        rsp.finish_time = info["finish_time"]
        garden_state.set_interval(req.friend_id, info)

        session.send(MsgId.IntervalJoinRsp, rsp, packet_id)  # 1835,1836
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)

        garden_state.notify_interval_change(req.friend_id, info)
