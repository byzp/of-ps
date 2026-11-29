from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PhotoSharePaymentAddUploadGridReq,
    PhotoSharePaymentAddUploadGridRsp,
    StatusCode,
)

from config import Config
import utils.db as db


@packet_handler(MsgId.PhotoSharePaymentAddUploadGridReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PhotoSharePaymentAddUploadGridReq()
        req.ParseFromString(data)

        rsp = PhotoSharePaymentAddUploadGridRsp()
        rsp.status = StatusCode.StatusCode_OK

        db.add_photo_upload_grid(session.player_id, Config.PHOTO_UPLOAD_GRID_INCREMENT)

        session.send(
            MsgId.PhotoSharePaymentAddUploadGridRsp, rsp, packet_id
        )  # 2563,2564
