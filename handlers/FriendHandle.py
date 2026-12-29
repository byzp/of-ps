from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    FriendHandleReq,
    FriendHandleRsp,
    FriendHandleNotice,
    StatusCode,
    FriendHandleType,
)

import utils.db as db
from utils import friend_state
from network.remote_link import is_remote_player_id
from server import social_service


@packet_handler(MsgId.FriendHandleReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendHandleReq()
        req.ParseFromString(data)

        rsp = FriendHandleRsp()
        rsp.status = StatusCode.StatusCode_OK

        if req.player_id == session.player_id:
            rsp.status = StatusCode.StatusCode_FRIEND_NOT_APPLY
            session.send(MsgId.FriendHandleRsp, rsp, packet_id)
            return

        if is_remote_player_id(req.player_id):
            rsp.status = social_service.handle_friend_request(
                session, req.player_id, req.is_agree
            )
            session.send(MsgId.FriendHandleRsp, rsp, packet_id)
            return

        stat = db.get_friend_info(session.player_id, req.player_id, "friend_status")[0]

        if stat is None:
            rsp.status = StatusCode.StatusCode_FRIEND_NOT_APPLY
        else:
            match stat:
                case 0:  # 非好友
                    rsp.status = StatusCode.StatusCode_FRIEND_NOT_APPLY
                case 1:  # 已发过申请
                    rsp1 = FriendHandleNotice()
                    rsp1.status = StatusCode.StatusCode_OK
                    if req.is_agree:
                        if db.accept_friend_request(session.player_id, req.player_id):
                            friend_state.notify_accepted(session, req.player_id)
                        else:
                            rsp.status = StatusCode.StatusCode_FRIEND_NOT_APPLY
                    else:
                        db.set_friend_info(
                            session.player_id, req.player_id, "friend_status", 0
                        )
                        # 对方不需要知道被拒绝
                        rsp1.type = FriendHandleType.FriendHandleType_DEL
                        rsp1.target_player_id = req.player_id
                        session.send(MsgId.FriendHandleNotice, rsp1, 0)
                case 2 | 3:  # 好友/黑名单
                    if req.is_agree:
                        rsp.status = StatusCode.StatusCode_FRIEND_NOT_APPLY
                    else:
                        rsp1 = FriendHandleNotice()
                        rsp1.status = StatusCode.StatusCode_OK
                        rsp1.type = FriendHandleType.FriendHandleType_DEL
                        rsp1.target_player_id = req.player_id
                        session.send(MsgId.FriendHandleNotice, rsp1, 0)

        session.send(MsgId.FriendHandleRsp, rsp, packet_id)
