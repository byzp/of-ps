from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    FriendAddReq,
    FriendAddRsp,
    FriendHandleNotice,
    StatusCode,
    FriendHandleType,
)

import utils.db as db
from server.scene_data import get_session
from utils import friend_state
from network.remote_link import is_remote_player_id
from server import social_service


@packet_handler(MsgId.FriendAddReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendAddReq()
        req.ParseFromString(data)

        rsp = FriendAddRsp()
        rsp.status = StatusCode.StatusCode_OK

        if req.player_id == session.player_id:
            rsp.status = StatusCode.StatusCode_FRIEND_EXIST
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            return

        if is_remote_player_id(req.player_id):
            rsp.status, _accepted = social_service.request_friend(session, req.player_id)
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            return

        if not db.get_players_info(req.player_id, "player_id"):
            rsp.status = StatusCode.StatusCode_PLAYER_NOT_FOUND
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            return

        rsp.status, accepted = db.request_friend(session.player_id, req.player_id)
        if accepted:
            friend_state.notify_accepted(session, req.player_id)
        session.send(MsgId.FriendAddRsp, rsp, packet_id)
        if accepted or rsp.status != StatusCode.StatusCode_OK:
            return

        for s in get_session():
            if s.player_id == req.player_id:
                rsp = FriendHandleNotice()
                rsp.status = StatusCode.StatusCode_OK
                rsp.type = FriendHandleType.FriendHandleType_APPLY
                rsp.target_player_id = session.player_id
                s.send(MsgId.FriendHandleNotice, rsp, 0)
                return
