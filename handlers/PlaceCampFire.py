from config import Config
import threading
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    PlaceCampFireReq,
    PlaceCampFireRsp,
    PlaceCampFireNotice,
    StatusCode,
)
from server.scene_data import broadcast_scene

import utils.db as db
from proto.net_pb2 import CampFire

camp_fire_lock = threading.Lock()


def _load_scene(scene, channel):
    now_ms = int(time.time() * 1000)
    out = {}
    expired = []
    for object_id, raw in db.get_scene_campfires(scene, channel):
        cf = CampFire()
        cf.ParseFromString(raw)
        if cf.place_time + Config.CAMPFIRE_TTL_MS < now_ms:
            expired.append(object_id)
            continue
        out[cf.id] = cf
    db.delete_scene_campfires(scene, channel, expired)
    return out


def _next_id(existing):
    """场景内自增(取现有最大+1), 跨重启不冲突"""
    return max(existing.keys(), default=0) + 1


@packet_handler(MsgId.PlaceCampFireReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlaceCampFireReq()
        req.ParseFromString(data)

        rsp = PlaceCampFireRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.camp_fire.pos.CopyFrom(req.pos)
        rsp.camp_fire.rot.CopyFrom(req.rot)
        rsp.camp_fire.player_id = session.player_id
        rsp.camp_fire.place_time = int(time.time() * 1000)
        rsp.camp_fire.action_id = req.action_id

        with camp_fire_lock:
            fires = _load_scene(session.scene_id, session.channel_id)
            rsp.camp_fire.id = _next_id(fires)
            fires[rsp.camp_fire.id] = rsp.camp_fire
            db.set_scene_campfire(session.scene_id, session.channel_id, rsp.camp_fire.id, rsp.camp_fire.SerializeToString())

        session.send(MsgId.PlaceCampFireRsp, rsp, packet_id)  # 1913,1914

        notice = PlaceCampFireNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.camp_fires.add().CopyFrom(rsp.camp_fire)
        broadcast_scene(
            session.scene_id, session.channel_id, MsgId.PlaceCampFireNotice, notice, source=session
        )
