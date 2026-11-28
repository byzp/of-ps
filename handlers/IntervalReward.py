from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import IntervalRewardReq, IntervalRewardRsp, PackNotice, StatusCode
import utils.garden_state as garden_state
from utils import item_mgr

"""
# 领取好友间隙的奖励 1839 1840
Explore.explore_interval的need_item_i_d、captain_count、member_count是进入消耗。
完成奖励由garden_state.interval_rewards提供，不能把体力消耗当成奖励发放。
"""


@packet_handler(MsgId.IntervalRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = IntervalRewardReq()
        req.ParseFromString(data)

        with garden_state.interval_lock(req.friend_id):
            self._reward(session, req, packet_id)

    def _reward(self, session, req, packet_id):
        rsp = IntervalRewardRsp()
        rsp.friend_id = req.friend_id

        info = garden_state.get_interval(req.friend_id)
        if info is None or not info["finish_time"]:
            rsp.status = StatusCode.StatusCode_INTERVAL_NOT_EXISTS
            session.send(MsgId.IntervalRewardRsp, rsp, packet_id)
            return
        rsp.explore_id = info["interval_id"]
        member = next((m for m in info["member"] if m["player_id"] == session.player_id), None)
        if member is None:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.IntervalRewardRsp, rsp, packet_id)
            return

        if info["finish_time"] > garden_state.now_ms():
            # 间隙尚未完成, 不能领奖
            rsp.status = StatusCode.StatusCode_INTERVAL_NOT_FINISH
            session.send(MsgId.IntervalRewardRsp, rsp, packet_id)  # 1839,1840
            return

        if member["is_reward"]:
            # 已经领取过
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            session.send(MsgId.IntervalRewardRsp, rsp, packet_id)  # 1839,1840
            return

        rsp.status = StatusCode.StatusCode_OK
        member["is_reward"] = True
        garden_state.set_interval(req.friend_id, info)

        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        item_mgr.grant_items(
            session.player_id, garden_state.interval_rewards(),
            rsp_items=rsp.rewards, pack_notice=pack, session=session,
        )

        session.send(MsgId.IntervalRewardRsp, rsp, packet_id)  # 1839,1840
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)  # 背包变化通知
