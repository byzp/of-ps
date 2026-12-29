from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import WishListByFriendIdReq, WishListByFriendIdRsp, StatusCode

from utils import db
from network.remote_link import is_remote_player_id
from server import social_service


@packet_handler(MsgId.WishListByFriendIdReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = WishListByFriendIdReq()
        req.ParseFromString(data)
        req_player_id = req.player_id

        rsp = WishListByFriendIdRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = req_player_id
        if is_remote_player_id(req_player_id):
            status, remote_rsp = social_service.fetch_remote_wish_list(
                session.player_id, req_player_id
            )
            if status == StatusCode.StatusCode_OK and remote_rsp is not None:
                rsp.CopyFrom(remote_rsp)
                rsp.player_id = req_player_id
            else:
                rsp.status = status
            session.send(MsgId.WishListByFriendIdRsp, rsp, packet_id)
            return
        for entry in db.get_wish_list(req_player_id).values():
            info = rsp.wish_list.add()
            info.shop_id = entry["shop_id"]
            info.grid_id = entry["grid_id"]
            info.pool_id = entry["pool_id"]
            info.create_time = entry["create_time"]
        rsp.week_send_count = db.get_wish_weekly_count(req_player_id)

        session.send(MsgId.WishListByFriendIdRsp, rsp, packet_id)  # 2685,2686
