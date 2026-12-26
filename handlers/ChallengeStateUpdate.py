from utils import achieve_track as _at

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import (
    ChallengeStateUpdateReq,
    ChallengeStateUpdateRsp,
    StatusCode,
    BattleState,
)

import utils.db as db
from utils.res_loader import find_row


@packet_handler(MsgId.ChallengeStateUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChallengeStateUpdateReq()
        req.ParseFromString(data)

        rsp = ChallengeStateUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK
        cfg = find_row("Challenge", "challenge", req.challenge_id)
        if cfg is None or (cfg.get("scene_i_d") and cfg["scene_i_d"] != session.scene_id):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ChallengeStateUpdateRsp, rsp, packet_id)
            return
        if req.battle_state == BattleState.Finish:
            challenge_b = db.get_challenge(
                session.player_id, session.scene_id, req.challenge_id
            )
            first = True
            if challenge_b:
                rsp.challenge_data.ParseFromString(challenge_b)
                first = rsp.challenge_data.state != BattleState.Finish
                if req.use_time > 0 and (
                    rsp.challenge_data.state != BattleState.Finish
                    or rsp.challenge_data.use_time == 0
                    or req.use_time < rsp.challenge_data.use_time
                ):
                    rsp.challenge_data.use_time = req.use_time
            else:
                rsp.challenge_data.challenge_id = req.challenge_id
                rsp.challenge_data.use_time = req.use_time
            rsp.challenge_data.state = BattleState.Finish
            # 协议用时为毫秒，配置的星级门槛为秒。
            rsp.challenge_data.star = 0
            if 0 < rsp.challenge_data.use_time <= cfg["star_timer3"] * 1000:
                rsp.challenge_data.star = 3
            elif 0 < rsp.challenge_data.use_time <= cfg["star_timer2"] * 1000:
                rsp.challenge_data.star = 2
            elif 0 < rsp.challenge_data.use_time <= cfg["star_timer1"] * 1000:
                rsp.challenge_data.star = 1
            index = db.next_dynamic_chest_index(session.player_id)
            db.set_dynamic_chest(
                session.player_id, index, Config.CHALLENGE_TREASURE_BOX_ID
            )
            rsp.dynamic_treasure_box_base_info.box_id = Config.CHALLENGE_TREASURE_BOX_ID
            rsp.dynamic_treasure_box_base_info.index = index
            db.set_challenge(
                session.player_id,
                session.scene_id,
                req.challenge_id,
                rsp.challenge_data.SerializeToString(),
            )
            if cfg.get("scene_i_d"):
                _at.report(session, "race_done", match=req.challenge_id, first=first)
            _at.refresh_degree(session)
        else:
            rsp.challenge_data.challenge_id = req.challenge_id
            rsp.challenge_data.state = req.battle_state

        session.send(MsgId.ChallengeStateUpdateRsp, rsp, packet_id)
