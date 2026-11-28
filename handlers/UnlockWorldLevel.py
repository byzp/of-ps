from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import UnlockWorldLevelReq, UnlockWorldLevelRsp, StatusCode

import utils.db as db
from utils import world_level


@packet_handler(MsgId.UnlockWorldLevelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UnlockWorldLevelReq.FromString(data)
        rsp = UnlockWorldLevelRsp()
        rsp.world_level = db.get_players_info(session.player_id, "world_level")[0]
        unlocked = db.get_unlocked_world_levels(session.player_id)
        if req.world_level <= 0 or world_level.config(req.world_level) is None:
            rsp.status = StatusCode.StatusCode_BAD_REQ
        elif req.world_level in unlocked:
            rsp.status = StatusCode.StatusCode_WORLD_LEVEL_ALREADY_UNLOCK
        elif (
            req.world_level > 1 and req.world_level - 1 not in unlocked
        ) or not world_level.requirements_met(session.player_id, req.world_level):
            rsp.status = StatusCode.StatusCode_WORLD_LEVEL_ACHIEVE_NOT_FINISH
        else:
            db.unlock_world_level(session.player_id, req.world_level)
            rsp.world_level = req.world_level
            rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.UnlockWorldLevelRsp, rsp, packet_id)
