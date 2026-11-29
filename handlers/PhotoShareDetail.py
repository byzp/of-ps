from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import PhotoShareDetailReq, PhotoShareDetailRsp, StatusCode

from utils import photo_share
import utils.db as db


@packet_handler(MsgId.PhotoShareDetailReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PhotoShareDetailReq()
        req.ParseFromString(data)

        rsp = PhotoShareDetailRsp()

        record = db.get_photo_share(req.code, session.player_id)
        if record is None:
            rsp.status = StatusCode.StatusCode_PS_NOT_EXIST
            session.send(MsgId.PhotoShareDetailRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK
        photo_share.fill_detail(rsp.info, record, session.player_id)

        session.send(MsgId.PhotoShareDetailRsp, rsp, packet_id)  # 2557,2558
