from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    OperatePhotoShareReq,
    OperatePhotoShareRsp,
)

from utils import photo_share


@packet_handler(MsgId.OperatePhotoShareReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OperatePhotoShareReq()
        req.ParseFromString(data)

        rsp = OperatePhotoShareRsp()
        rsp.code = req.code

        rsp.status = photo_share.operate(session.player_id, req)

        session.send(MsgId.OperatePhotoShareRsp, rsp, packet_id)  # 2559,2560
