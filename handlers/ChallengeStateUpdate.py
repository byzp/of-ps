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
from utils.res_loader import res


@packet_handler(MsgId.ChallengeStateUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChallengeStateUpdateReq()
        req.ParseFromString(data)

        rsp = ChallengeStateUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK
        if req.battle_state == BattleState.Finish:
            challenge_b = db.get_challenge(
                session.player_id, session.scene_id, req.challenge_id
            )
            if challenge_b:
                rsp.challenge_data.ParseFromString(challenge_b)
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
            asset = ""
            challenge_scene = None
            for i in res["Challenge"]["challenge"]["datas"]:
                if i["i_d"] == req.challenge_id:
                    asset = i.get("asset_full_name", "")
                    challenge_scene = i.get("scene_i_d")
                    # 协议用时为毫秒，配置的星级门槛为秒。
                    rsp.challenge_data.star = 0
                    if 0 < rsp.challenge_data.use_time <= i["star_timer3"] * 1000:
                        rsp.challenge_data.star = 3
                    elif 0 < rsp.challenge_data.use_time <= i["star_timer2"] * 1000:
                        rsp.challenge_data.star = 2
                    elif 0 < rsp.challenge_data.use_time <= i["star_timer1"] * 1000:
                        rsp.challenge_data.star = 1
                    # 挑战配置的奖励形式为宝箱；客户端收到动态箱信息才会生成奖励箱。
                    # 与玩法、遭遇战共用索引，奖励由通用开箱/拾取流程发放。
                    index = db.next_dynamic_chest_index(session.player_id)
                    db.set_dynamic_chest(
                        session.player_id, index, Config.CHALLENGE_TREASURE_BOX_ID
                    )
                    rsp.dynamic_treasure_box_base_info.box_id = Config.CHALLENGE_TREASURE_BOX_ID
                    rsp.dynamic_treasure_box_base_info.index = index
                    break
            # 成就: 完成竞速挑战101(TimeSpeed/TimeStar/TimeRun 竞速族) /
            # 完成世界挑战102(其余玩法), 按当前世界/场景计数

            racing = any(k in asset for k in ("TimeSpeed", "TimeStar", "TimeRun"))
            _at.report(
                session,
                "race_done" if racing else "world_challenge_done",
                match=challenge_scene,
            )
            db.set_challenge(
                session.player_id,
                session.scene_id,
                req.challenge_id,
                rsp.challenge_data.SerializeToString(),
            )
            _at.refresh_degree(session)
        else:
            rsp.challenge_data.challenge_id = req.challenge_id
            rsp.challenge_data.state = req.battle_state

        session.send(MsgId.ChallengeStateUpdateRsp, rsp, packet_id)
