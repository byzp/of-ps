from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import CollectVoiceRegionReq, CollectVoiceRegionRsp, StatusCode

import utils.db as db


@packet_handler(MsgId.CollectVoiceRegionReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CollectVoiceRegionReq()
        req.ParseFromString(data)

        # 收集到的语音区域持久化于 kv(ns=voice_regions), 重启不丢
        raw = db.get_collectibles(session.player_id, 'voice_region')
        ids = {str(value) for value in raw}
        ids.add(str(req.voice_id))
        db.add_collectible(session.player_id, 'voice_region', req.voice_id)

        rsp = CollectVoiceRegionRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.voice_id = req.voice_id
        session.send(MsgId.CollectVoiceRegionRsp, rsp, packet_id)  # 1951,1952
