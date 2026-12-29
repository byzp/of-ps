
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PrivateChatMsgRecordReq,
    PrivateChatMsgRecordRsp,
    StatusCode,
)

import utils.db as db
from network import remote_link


@packet_handler(MsgId.PrivateChatMsgRecordReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PrivateChatMsgRecordReq()
        req.ParseFromString(data)

        rsp = PrivateChatMsgRecordRsp()
        target_id = req.target_player_id
        if remote_link.is_remote_player_id(target_id):
            info = remote_link.describe_remote_alias(target_id)
            row = None
            if info and info.get("server_uid"):
                row = db.get_cross_friend(
                    session.player_id, info["server_uid"], info["player_id"]
                )
            exists = row is not None
        else:
            exists = bool(
                db.get_friend_info(session.player_id, target_id, "player_id")[0]
            )
        if not exists:
            rsp.status = StatusCode.StatusCode_FRIEND_NOT_EXIST
            session.send(MsgId.PrivateChatMsgRecordRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK

        a, b = sorted((session.player_id, target_id))
        history = db.get_private_chat(a, b)
        if history:
            for m in history:
                if not isinstance(m, dict):
                    continue
                entry = rsp.msg_record.add()
                entry.player_id = m.get("player_id", 0)
                entry.head = m.get("head", 0)
                entry.badge = m.get("badge", 0)
                entry.name = m.get("name", "")
                entry.text = m.get("text", "")
                entry.expression = m.get("expression", 0)
                entry.send_time = m.get("send_time", 0)
                entry.avatar_frame = m.get("avatar_frame", 0)

        session.send(MsgId.PrivateChatMsgRecordRsp, rsp, packet_id)
