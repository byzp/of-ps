import time
from datetime import datetime

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import BossRushStartChallengeReq, BossRushStartChallengeRsp, PackNotice, StatusCode
from utils import boss_rush_state, db, dungeon_state, item_mgr


@packet_handler(MsgId.BossRushStartChallengeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = BossRushStartChallengeReq.FromString(data)
        rsp = BossRushStartChallengeRsp(season_id=req.season_id)
        config = boss_rush_state.configuration(req.season_id)
        if config is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.BossRushStartChallengeRsp, rsp, packet_id)
            return
        season, groups = config
        if not 0 <= req.stage_index < len(groups):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.BossRushStartChallengeRsp, rsp, packet_id)
            return
        boss_rush_state.refresh_tickets(session, season)
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        if not item_mgr.consume_items(
            session.player_id, [(season["battle_cost_item"], 1)], pack_notice=pack, session=session,
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.BossRushStartChallengeRsp, rsp, packet_id)
            return
        info = boss_rush_state.load_info(session.player_id, req.season_id, groups)
        info.current_stage_index = req.stage_index
        info.challenge_end_time = int(time.time()) + int(season.get("battle_time", 3600))
        for field in ("start_time", "end_time", "show_rank_time"):
            value = season.get(field)
            if isinstance(value, str):
                date = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                setattr(info, field, int(date.timestamp() * 1000))
        stage = boss_rush_state.stage_info(info, req.stage_index)
        stage.total_score = 0
        stage.total_damage_hp = 0
        stage.total_consume_time = 0
        stage.ClearField("teams")
        info.ClearField("used_characters")
        db.clear_boss_rush_challenge(session.player_id, req.season_id)
        boss_rush_state.save(info, session.player_id)
        rsp.status = StatusCode.StatusCode_OK
        rsp.stage_info.CopyFrom(stage)
        session.send(MsgId.BossRushStartChallengeRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, pack, 0)
