from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GmCodeReq, GmCodeRsp, StatusCode
import utils.db as db


@packet_handler(MsgId.GmCodeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GmCodeReq()
        req.ParseFromString(data)

        rsp = GmCodeRsp()
        rsp.status = StatusCode.StatusCode_OK

        session.send(MsgId.GmCodeRsp, rsp, packet_id)
