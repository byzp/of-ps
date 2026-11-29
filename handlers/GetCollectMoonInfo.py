from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    GetCollectMoonInfoReq,
    GetCollectMoonInfoRsp,
    StatusCode,
)
from utils import daily_moon

import utils.db as db


@packet_handler(MsgId.GetCollectMoonInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetCollectMoonInfoReq()
        req.ParseFromString(data)

        rsp = GetCollectMoonInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.scene_id = req.scene_id
        # 收集进度(由 CollectMoon/EmotionMoonInteract 写入 player_collectibles)。
        rsp.collected_moon_ids.extend(
            mid for mid in sorted(db.get_collectibles(session.player_id, "moon"))
            if daily_moon.scene_id(mid) == req.scene_id
        )
        daily_moon.fill_info(rsp, session.player_id, req.scene_id)
        session.send(MsgId.GetCollectMoonInfoRsp, rsp, packet_id)
