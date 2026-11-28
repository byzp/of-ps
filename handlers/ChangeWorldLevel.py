from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import ChangeWorldLevelReq, ChangeWorldLevelRsp, StatusCode

import utils.db as db
from utils import world_level


@packet_handler(MsgId.ChangeWorldLevelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeWorldLevelReq.FromString(data)
        rsp = ChangeWorldLevelRsp()
        rsp.world_level = db.get_players_info(session.player_id, "world_level")[0]
        if world_level.config(req.world_level) is None:
            rsp.status = StatusCode.StatusCode_BAD_REQ
        elif req.world_level == rsp.world_level:
            rsp.status = StatusCode.StatusCode_WORLD_LEVEL_NOW_IN
        elif req.world_level and req.world_level not in db.get_unlocked_world_levels(session.player_id):
            rsp.status = StatusCode.StatusCode_WORLD_LEVEL_LOCKED
        else:
            db.set_players_info(session.player_id, "world_level", req.world_level)
            rsp.world_level = req.world_level
            rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.ChangeWorldLevelRsp, rsp, packet_id)
