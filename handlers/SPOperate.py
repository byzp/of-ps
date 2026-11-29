from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import SPOperateReq
from utils import secondary_password


@packet_handler(MsgId.SPOperateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SPOperateReq()
        req.ParseFromString(data)
        rsp = secondary_password.operate(session.player_id, req)
        session.send(MsgId.SPOperateRsp, rsp, packet_id)
