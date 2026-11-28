from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    AbyssAllServerRankReq,
    AbyssAllServerRankRsp,
    StatusCode,
)

from utils import abyss_rank
from utils.pb_create import make_PlayerBriefInfo

"""
# 深渊全服榜 2661 2662
按赛季和难度分别聚合全部所需关卡的最短用时，前 50 名；挑战榜单独使用挑战关卡。
entry.total_time = 赛季各副本最佳用时之和。
"""


@packet_handler(MsgId.AbyssAllServerRankReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = AbyssAllServerRankReq()
        req.ParseFromString(data)

        rsp = AbyssAllServerRankRsp()
        rsp.status = StatusCode.StatusCode_OK

        for pid, total_time in abyss_rank.board(req.season_id, req.bonus_type):
            info = rsp.rank_list.add()
            info.season_id = req.season_id
            info.total_time = total_time
            make_PlayerBriefInfo(pid, info.player_info)

        session.send(MsgId.AbyssAllServerRankRsp, rsp, packet_id)  # 2661,2662
