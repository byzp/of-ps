from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GetActivityBattlePassQuestRewardReq,
    GetActivityBattlePassQuestRewardRsp,
    StatusCode,
)
from utils.res_loader import find_row, table_rows
import utils.db as db
from utils import achieve_track, activity_state, refresh
from utils.activity_state import template_id, bp_claim_key, send_reward_notice


def _quest_exp(bp_id, achieve_id):
    """任务经验查 BattlePass.battle_pass_queset.battle_pass_queset_item
    ({achieve_i_d, exp}); 优先在该战令的 day/week/season 任务组
    (battle_pass.day_quest_i_d/week_quest_i_d/season_quest_i_d)中找,
    只允许领取该模板的任务。"""
    bp = find_row("BattlePass", "battle_pass", template_id(bp_id))
    if bp is None:
        return None
    group_ids = {bp.get(key) for key in ("day_quest_i_d", "week_quest_i_d", "season_quest_i_d")}
    for group in table_rows("BattlePass", "battle_pass_queset"):
        if not isinstance(group, dict) or group.get("i_d") not in group_ids:
            continue
        items = group.get("battle_pass_queset_item")
        if not isinstance(items, (list, tuple)):
            continue
        for item in items:
            if isinstance(item, dict) and item.get("achieve_i_d") == achieve_id:
                return int(item.get("exp", 0))
    return None


@packet_handler(MsgId.GetActivityBattlePassQuestRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetActivityBattlePassQuestRewardReq()
        req.ParseFromString(data)

        rsp = GetActivityBattlePassQuestRewardRsp()
        rsp.status = StatusCode.StatusCode_OK

        if not any(aid == req.activity_battle_pass_id and kind == 3
                   for aid, kind, _, _, _ in activity_state.active_instances()):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.GetActivityBattlePassQuestRewardRsp, rsp, packet_id)
            return

        add_exp = _quest_exp(req.activity_battle_pass_id, req.achieve_id)
        if add_exp is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(
                MsgId.GetActivityBattlePassQuestRewardRsp, rsp, packet_id
            )  # 2135,2136
            return

        target = achieve_track.target_of(req.achieve_id)
        if target is None or activity_state.condition_progress(session.player_id, req.achieve_id) < target:
            rsp.status = StatusCode.StatusCode_Quest_Not_Finish
            session.send(MsgId.GetActivityBattlePassQuestRewardRsp, rsp, packet_id)
            return

        if not db.try_claim(
            session.player_id,
            "bp_quest_reward",
            bp_claim_key(req.activity_battle_pass_id, req.achieve_id),
        ):
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            session.send(
                MsgId.GetActivityBattlePassQuestRewardRsp, rsp, packet_id
            )  # 2135,2136
            return

        lv, total, cur = db.bp_add_exp(
            session.player_id, req.activity_battle_pass_id, add_exp
        )
        rsp.add_exp = add_exp
        rsp.current_lv = lv
        # 周经验与周任务沿用同一游戏周(battle_pass_weekly 表)。
        rsp.current_week_exp = db.add_battle_pass_week_exp(session.player_id, str(refresh.week_index()), add_exp)
        rsp.current_total_exp = total
        rsp.current_exp = cur

        session.send(
            MsgId.GetActivityBattlePassQuestRewardRsp, rsp, packet_id
        )  # 2135,2136
        send_reward_notice(session, req.activity_battle_pass_id)
