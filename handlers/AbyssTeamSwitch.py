import time

from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    AbyssTeamSwitchReq,
    AbyssTeamSwitchRsp,
    StatusCode,
    DungeonData,
)

from utils.pb_create import make_SceneTeam
from utils import dungeon_state
import utils.db as db


@packet_handler(MsgId.AbyssTeamSwitchReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = AbyssTeamSwitchReq()
        req.ParseFromString(data)

        rsp = AbyssTeamSwitchRsp()
        rsp.status = StatusCode.StatusCode_OK
        if dungeon_state.starting_phase(session.dungeon[0]) != 0:
            rsp.status = StatusCode.StatusCode_PlayerNotInDungeon
            session.send(MsgId.AbyssTeamSwitchRsp, rsp, packet_id)
            return
        dg_b = db.get_dungeon(session.player_id, session.dungeon[0])
        if not dg_b or isinstance(dg_b, dict):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.AbyssTeamSwitchRsp, rsp, packet_id)
            return
        tmp = DungeonData()
        tmp.ParseFromString(dg_b)
        char_ids = dungeon_state.abyss_teams(tmp)[1]
        if not any(char_ids) or any(
            char_id and not db.get_characters(session.player_id, char_id)
            for char_id in char_ids
        ):
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.AbyssTeamSwitchRsp, rsp, packet_id)
            return
        make_SceneTeam(
            session.player_id, char_ids, rsp.team, dungeon_id=session.dungeon[0]
        )
        dungeon_state.apply_abyss_team(session, rsp.team)
        # DungeonOperate uses this phase to distinguish the first team from the lower half.
        session.dungeon[3] = 1
        session.abyss_start_ready_at = (
            time.monotonic() + Config.ABYSS_LOWER_START_PROTECTION_SECONDS
        )
        session.abyss_pending_start = None
        session.send(MsgId.AbyssTeamSwitchRsp, rsp, packet_id)
