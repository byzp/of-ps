from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import FriendSearchReq, FriendSearchRsp, FriendStatus, StatusCode

import utils.db as db
from utils.pb_create import make_PlayerBriefInfo
from server import social_service


@packet_handler(MsgId.FriendSearchReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendSearchReq()
        req.ParseFromString(data)

        rsp = FriendSearchRsp()
        rsp.status = StatusCode.StatusCode_OK

        if req.search_args.isdigit():
            player_index = int(req.search_args)
        else:
            player_index = ""

        res = False
        if isinstance(player_index, int):
            player_info = db.get_players_info(player_index, "player_id")
            if player_info:
                player_id = player_index
                res = True
        else:
            player_info = db.get_players_info(req.search_args, "player_id")
            if player_info:
                player_id = player_info[0]
                res = True
        if res:
            make_PlayerBriefInfo(player_id, rsp.data)
            stat = db.get_friend_info(session.player_id, player_id, "friend_status")[0]
            if stat is not None:
                rsp.friend_status = stat
            if db.get_friend_info(player_id, session.player_id, "friend_status")[0] == FriendStatus.FriendStatus_BLACK:
                rsp.friend_status = FriendStatus.FriendStatus_BLACK
            if player_id == session.player_id:
                rsp.friend_status = FriendStatus.FriendStatus_FRIEND
        else:
            matched = social_service.search_remote(session.player_id, req.search_args)
            if matched is not None:
                _alias, brief, stat = matched
                rsp.data.CopyFrom(brief)
                rsp.friend_status = stat

        session.send(MsgId.FriendSearchRsp, rsp, packet_id)  # 1739,1740
