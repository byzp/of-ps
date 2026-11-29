from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import ChangePhotoShareTitleReq, ChangePhotoShareTitleRsp, StatusCode

from utils import photo_share


@packet_handler(MsgId.ChangePhotoShareTitleReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangePhotoShareTitleReq()
        req.ParseFromString(data)

        rsp = ChangePhotoShareTitleRsp()

        rsp.status = photo_share.change_title(session.player_id, req)
        if rsp.status != StatusCode.StatusCode_OK:
            session.send(MsgId.ChangePhotoShareTitleRsp, rsp, packet_id)
            return
        rsp.title = req.title
        rsp.tag1 = req.tag1
        rsp.tag2 = req.tag2
        session.send(MsgId.ChangePhotoShareTitleRsp, rsp, packet_id)  # 2553,2554
