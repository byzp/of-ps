from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PhotoSharePaymentAddUploadGridReq,
    PhotoSharePaymentAddUploadGridRsp,
    StatusCode,
)


@packet_handler(MsgId.PhotoSharePaymentAddUploadGridReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PhotoSharePaymentAddUploadGridReq()
        req.ParseFromString(data)

        rsp = PhotoSharePaymentAddUploadGridRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 保留客户端协议响应，扩容固定增加0格，也不创建设置记录。
        session.send(
            MsgId.PhotoSharePaymentAddUploadGridRsp, rsp, packet_id
        )  # 2563,2564
