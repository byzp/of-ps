from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import AbyssQuestRewardReq, AbyssQuestRewardRsp, StatusCode

from utils import abyss_state, dungeon_state, item_mgr
from utils.reward_resolver import resolve_reward
import utils.db as db


def _player_level(player_id):
    row = db.get_players_info(player_id, "level")
    return row[0] if row else 0


"""
# 深渊赛季成就领奖 2113 2114
奖励链路(已对表验证): Abyss.abyss_season.season_achieve -> Abyss.season_achieve
.season_achieve_group_info{achieve_i_d, reward_i_d} -> Reward.reward_pool
(如 season 1 achieve 17010001 -> reward 5010010 -> 金币x2000/大瓶能量饮料x2 等)。
领取状态经 db.try_claim 去重(claime d_rewards 表)
"""


@packet_handler(MsgId.AbyssQuestRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = AbyssQuestRewardReq()
        req.ParseFromString(data)

        rsp = AbyssQuestRewardRsp()

        reward_id = next((row.get("reward_i_d") for row in abyss_state.reward_rows(req.season_id)
                          if row["achieve_i_d"] == req.condition_id), None)

        if reward_id is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.AbyssQuestRewardRsp, rsp, packet_id)
            return

        progress = abyss_state.sync_progress(session, req.season_id).get(req.condition_id)
        if progress is None or progress[0] < progress[1]:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.AbyssQuestRewardRsp, rsp, packet_id)
            return

        if not db.try_claim(
            session.player_id, "abyss_quest", f"{req.season_id}:{req.condition_id}"
        ):
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            session.send(MsgId.AbyssQuestRewardRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK
        reward_list = resolve_reward(reward_id, _player_level(session.player_id))
        item_mgr.grant_items(
            session.player_id, reward_list, rsp_items=rsp.rewards, session=session
        )

        session.send(MsgId.AbyssQuestRewardRsp, rsp, packet_id)  # 2113,2114
        abyss_state.sync_progress(session, req.season_id)
