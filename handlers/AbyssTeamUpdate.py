from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    AbyssTeamUpdateReq,
    AbyssTeamUpdateRsp,
    StatusCode,
    DungeonData,
)

import utils.db as db
from utils import dungeon_state
from utils.algo import char_pack


@packet_handler(MsgId.AbyssTeamUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = AbyssTeamUpdateReq()
        req.ParseFromString(data)

        rsp = AbyssTeamUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK
        stage = dungeon_state.abyss_stage(req.dungeon_id)
        if stage is None or req.team_index > int(bool(stage.get("is_double_team"))):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.AbyssTeamUpdateRsp, rsp, packet_id)
            return
        characters = dungeon_state.abyss_active_team(
            (req.abyss_team.char1, req.abyss_team.char2, req.abyss_team.char3)
        )
        if any(char_id and not db.get_characters(session.player_id, char_id)
               for char_id in characters):
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.AbyssTeamUpdateRsp, rsp, packet_id)
            return
        dg_b = db.get_dungeon(session.player_id, req.dungeon_id)
        dg = DungeonData()
        if dg_b:
            dg.ParseFromString(dg_b)
        else:
            dg.dungeon_id = req.dungeon_id

        teams = dungeon_state.abyss_teams(dg)
        teams[req.team_index] = characters
        for index in range(3):
            setattr(dg, f"char{index + 1}", char_pack(teams[0][index], teams[1][index]))
        db.set_dungeon(session.player_id, dg.dungeon_id, dg.SerializeToString())
        session.send(MsgId.AbyssTeamUpdateRsp, rsp, packet_id)
