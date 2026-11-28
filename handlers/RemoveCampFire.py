from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    RemoveCampFireReq,
    RemoveCampFireNotice,
    StatusCode,
)
from server.scene_data import broadcast_scene
import utils.db as db
from handlers.PlaceCampFire import camp_fire_lock


@packet_handler(MsgId.RemoveCampFireReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = RemoveCampFireReq()
        req.ParseFromString(data)

        with camp_fire_lock:
            db.del_scene_campfire(session.scene_id, session.channel_id, req.camp_fire_id)

        notice = RemoveCampFireNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.camp_fire_id.append(req.camp_fire_id)
        broadcast_scene(
            session.scene_id, session.channel_id, MsgId.RemoveCampFireNotice, notice, source=session
        )
