from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import EmotionMoonInteractReq, EmotionMoonInteractRsp, StatusCode
import utils.db as db
from utils import daily_moon, refresh


@packet_handler(MsgId.EmotionMoonInteractReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = EmotionMoonInteractReq()
        req.ParseFromString(data)

        rsp = EmotionMoonInteractRsp()
        day = refresh.day_index()
        scene = daily_moon.scene_id(req.emotion_moon_id)
        if req.emotion_moon_id not in daily_moon.active_ids(scene, day):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.EmotionMoonInteractRsp, rsp, packet_id)
            return
        db.mark_emotion_moon_interacted(session.player_id, day, req.emotion_moon_id)
        rsp.status = StatusCode.StatusCode_OK
        rsp.info.moon_id = req.emotion_moon_id
        rsp.info.interacted = True

        session.send(MsgId.EmotionMoonInteractRsp, rsp, packet_id)
