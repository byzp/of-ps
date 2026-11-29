from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    BossRushTerminateChallengeReq,
    BossRushTerminateChallengeRsp,
    BossRushInfo,
    StatusCode,
)

from utils import boss_rush_state, db, dungeon_state


@packet_handler(MsgId.BossRushTerminateChallengeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = BossRushTerminateChallengeReq()
        req.ParseFromString(data)

        rsp = BossRushTerminateChallengeRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.season_id = req.season_id

        info_blob = db.get_boss_rush_info(session.player_id, req.season_id)
        if info_blob:
            info = BossRushInfo()
            info.ParseFromString(info_blob)
            boss_rush_state.finish_challenge(info)
            boss_rush_state.sync_result(session, info)

        session.send(MsgId.BossRushTerminateChallengeRsp, rsp, packet_id)
        db.clear_boss_rush_challenge(session.player_id, req.season_id)
