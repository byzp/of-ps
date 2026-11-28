import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    PlaceMoonSpotReq,
    PlaceMoonSpotRsp,
    PlaceMoonSpotNotice,
    MoonSpotOperateType,
    StatusCode,
)
from server.scene_data import broadcast_scene

import utils.db as db
from proto.net_pb2 import MoonSpotData
from utils.refresh import moon_spot_ttl_ms

def _load_scene(scene, channel):
    """读取该场景频道的存活信标(惰性剔除过期并删除键)"""
    now_ms = int(time.time() * 1000)
    ttl = moon_spot_ttl_ms()
    out = []
    expired = []
    for object_id, raw in db.get_scene_moon_spots(scene, channel):
        m = MoonSpotData()
        m.ParseFromString(raw)
        if m.create_time + ttl < now_ms:
            # 过期信标: 请求时惰性删除(延迟刷新)
            expired.append(object_id)
            continue
        out.append(m)
    db.delete_scene_moon_spots(scene, channel, expired)
    out.sort(key=lambda m: m.create_time)
    return out


@db.operation
def _place(scene, channel, data):
    spots = _load_scene(scene, channel)
    if not data.instance_id:
        data.instance_id = max((spot.instance_id for spot in spots), default=0) + 1
    if not data.create_time:
        data.create_time = int(time.time() * 1000)
    overflow = max(0, len(spots) - 49)
    db.delete_scene_moon_spots(scene, channel, (spot.instance_id for spot in spots[:overflow]))
    db.set_scene_moon_spot(scene, channel, data.instance_id, data.SerializeToString())


@packet_handler(MsgId.PlaceMoonSpotReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlaceMoonSpotReq()
        req.ParseFromString(data)

        rsp = PlaceMoonSpotRsp()
        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.PlaceMoonSpotRsp, rsp, packet_id)  # 2743,2744

        notice = PlaceMoonSpotNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.operate = req.operate
        notice.data.CopyFrom(req.data)
        notice.player_id = session.player_id

        scene, channel = session.scene_id, session.channel_id
        if req.operate == MoonSpotOperateType.OperateType_Place:
            _place(scene, channel, notice.data)
        elif req.operate == MoonSpotOperateType.OperateType_Remove:
            db.del_scene_moon_spot(scene, channel, req.data.instance_id)

        broadcast_scene(scene, channel, MsgId.PlaceMoonSpotNotice, notice, source=session)
