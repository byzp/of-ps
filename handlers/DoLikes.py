from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import DoLikesReq, DoLikesRsp, StatusCode
import utils.db as db
import utils.garden_state as garden_state
from utils import achieve_track

"""
# 花园点赞 1693 1694
"""


@packet_handler(MsgId.DoLikesReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = DoLikesReq()
        req.ParseFromString(data)

        rsp = DoLikesRsp()

        # 玩家当前所在频道即花园主人的 player_id
        target_id = garden_state.channel_owner_id(session)
        left, like_nums = db.give_garden_like(
            session.player_id, target_id, Config.DAILY_LIKE_LIMIT
        )
        if like_nums is None:
            rsp.status = StatusCode.StatusCode_PLAYER_NOT_FOUND
            session.send(MsgId.DoLikesRsp, rsp, packet_id)
            return
        if left is None:
            # 今日点赞次数已用尽
            rsp.status = StatusCode.StatusCode_TIPS_LIKES_NUM_LIMIT
            rsp.left_like_nums = 0
            rsp.like_nums = like_nums
            session.send(MsgId.DoLikesRsp, rsp, packet_id)  # 1693,1694
            return

        rsp.status = StatusCode.StatusCode_OK
        # 成就: 为他人的花园点赞
        achieve_track.report(session, "like_garden")

        rsp.left_like_nums = left
        rsp.like_nums = like_nums

        session.send(MsgId.DoLikesRsp, rsp, packet_id)  # 1693,1694
