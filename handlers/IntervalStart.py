from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import IntervalStartReq, IntervalStartRsp, PackNotice, StatusCode
import utils.garden_state as garden_state
from utils import item_mgr

"""
# 开启自己的好友间隙 1833 1834
"""


@packet_handler(MsgId.IntervalStartReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = IntervalStartReq()
        req.ParseFromString(data)

        with garden_state.interval_lock(session.player_id):
            self._start(session, packet_id)

    def _start(self, session, packet_id):
        rsp = IntervalStartRsp()
        rsp.status = StatusCode.StatusCode_OK
        pack = PackNotice(status=StatusCode.StatusCode_OK)

        info = garden_state.get_interval(session.player_id)
        if info is None:
            rsp.status = StatusCode.StatusCode_INTERVAL_NOT_EXISTS
            session.send(MsgId.IntervalStartRsp, rsp, packet_id)
            return
        if not info["finish_time"]:
            cfg = garden_state.interval_cfg(info["interval_id"])
            if cfg is None:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.IntervalStartRsp, rsp, packet_id)
                return
            now = garden_state.now_ms()
            if now >= info["create_time"] + cfg["retention_time"] * 1000:
                rsp.status = StatusCode.StatusCode_INTERVAL_OVERDUE
                session.send(MsgId.IntervalStartRsp, rsp, packet_id)
                return
            # captain_count是主人开始调查的消耗数量，不是完成奖励。
            if not item_mgr.consume_items(
                session.player_id, [(cfg["need_item_i_d"], cfg["captain_count"])],
                pack_notice=pack, session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.IntervalStartRsp, rsp, packet_id)
                return
            info["finish_time"] = now + cfg["time"] * 1000
            garden_state.set_interval(session.player_id, info)
        elif info["finish_time"] <= garden_state.now_ms():
            rsp.status = StatusCode.StatusCode_INTERVAL_FINISH

        if rsp.status == StatusCode.StatusCode_OK and not any(
            member["player_id"] == session.player_id for member in info["member"]
        ):
            # 官服成员列表包含主人；join_time与create_time相同，供客户端识别队长。
            info["member"].append({
                "player_id": session.player_id,
                "nick_name": session.player_name,
                "head": session.avatar_id,
                "join_time": info["create_time"],
                "is_reward": False,
            })
            garden_state.set_interval(session.player_id, info)

        rsp.explore_id = info["interval_id"]
        rsp.finish_time = info["finish_time"]

        session.send(MsgId.IntervalStartRsp, rsp, packet_id)  # 1833,1834
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)
        if rsp.status == StatusCode.StatusCode_OK:
            garden_state.notify_interval_change(session.player_id, info)
