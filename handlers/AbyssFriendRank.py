from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import AbyssFriendRankReq, AbyssFriendRankRsp, AbyssSeasonInfo, StatusCode

from utils.rank_service import friend_ids, abyss_season_summary, fill_abyss_season_info
from utils.pb_create import make_PlayerBriefInfo

"""
# 深渊好友榜 2119 2120
榜内为本赛季有有效成绩的自己和双向好友，只返回已参与的难度。
"""


@packet_handler(MsgId.AbyssFriendRankReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = AbyssFriendRankReq()
        req.ParseFromString(data)

        rsp = AbyssFriendRankRsp()
        rsp.status = StatusCode.StatusCode_OK

        entries = []
        for pid in dict.fromkeys([session.player_id] + friend_ids(session.player_id)):
            season_info = AbyssSeasonInfo()
            if not fill_abyss_season_info(pid, req.season_id, season_info):
                continue
            finished, total_time = abyss_season_summary(pid, req.season_id)
            entries.append((finished, total_time, pid, season_info))
        entries.sort(key=lambda e: (not e[0], e[1], e[2]))
        for finished, total_time, pid, season_info in entries:
            info = rsp.rank_list.add()
            make_PlayerBriefInfo(pid, info.player_info)
            info.abyss_info.CopyFrom(season_info)

        session.send(MsgId.AbyssFriendRankRsp, rsp, packet_id)  # 2119,2120
