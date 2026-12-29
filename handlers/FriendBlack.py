from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    FriendBlackReq,
    FriendBlackRsp,
    FriendHandleNotice,
    StatusCode,
    FriendHandleType,
    FriendStatus,
)

import utils.db as db
from server.scene_data import get_session
from network.remote_link import is_remote_player_id
from server import social_service


@packet_handler(MsgId.FriendBlackReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendBlackReq()
        req.ParseFromString(data)

        rsp = FriendBlackRsp()
        rsp.status = StatusCode.StatusCode_OK

        if req.player_id == session.player_id:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.FriendBlackRsp, rsp, packet_id)
            return
        if is_remote_player_id(req.player_id):
            rsp.status = social_service.black_friend(
                session, req.player_id, req.is_remove
            )
            session.send(MsgId.FriendBlackRsp, rsp, packet_id)
            return
        if req.is_remove:
            if db.get_friend_info(session.player_id, req.player_id, "friend_status")[0] == FriendStatus.FriendStatus_BLACK:
                db.set_friend_info(session.player_id, req.player_id, "friend_status", FriendStatus.FriendStatus_NONE)
            session.send(MsgId.FriendBlackRsp, rsp, packet_id)
            return
        if not db.get_players_info(req.player_id, "player_id"):
            rsp.status = StatusCode.StatusCode_PLAYER_NOT_FOUND
            session.send(MsgId.FriendBlackRsp, rsp, packet_id)
            return

        stat = db.get_friend_info(req.player_id, session.player_id, "friend_status")[0]

        if stat != None:
            match stat:
                case 0 | 1 | 3:  # 还不是好友/已发过申请/已在黑名单
                    db.init_friend(session.player_id, req.player_id)
                    db.set_friend_info(
                        session.player_id, req.player_id, "friend_status", 3
                    )
                case 2:  # 好友
                    rsp1 = FriendHandleNotice()
                    rsp1.status = StatusCode.StatusCode_OK
                    # 已方拉黑
                    db.set_friend_info(
                        session.player_id, req.player_id, "friend_status", 3
                    )
                    # 从对方好友删除自己
                    db.set_friend_info(
                        req.player_id, session.player_id, "friend_status", 0
                    )

                    rsp1.type = FriendHandleType.FriendHandleType_DEL
                    rsp1.target_player_id = req.player_id
                    session.send(MsgId.FriendHandleNotice, rsp1, 0)
                    for s in get_session():
                        if s.player_id == req.player_id:
                            rsp1.target_player_id = session.player_id
                            s.send(MsgId.FriendHandleNotice, rsp1, 0)
                            break
        else:
            db.init_friend(req.player_id, session.player_id)
            db.set_friend_info(session.player_id, req.player_id, "friend_status", 3)

        session.send(MsgId.FriendBlackRsp, rsp, packet_id)
