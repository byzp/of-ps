from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GetActivityBattlePassLevelRewardReq,
    GetActivityBattlePassLevelRewardRsp,
    StatusCode,
    PackNotice,
)
from utils.res_loader import find_row
import utils.db as db
from utils import activity_state, item_mgr
from utils.activity_state import send_reward_notice, template_id


def _find_battle_pass(bp_id):
    """BattlePass.battle_pass 按 i_d 查找; 客户端可能传活动 id,
    此时经 Activity.activity(i_d → activity_i_d) 映射到战令 i_d"""
    return find_row("BattlePass", "battle_pass", template_id(bp_id))


@packet_handler(MsgId.GetActivityBattlePassLevelRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetActivityBattlePassLevelRewardReq()
        req.ParseFromString(data)

        rsp = GetActivityBattlePassLevelRewardRsp()
        rsp.status = StatusCode.StatusCode_OK

        if not any(aid == req.activity_battle_pass_id and kind == 3
                   for aid, kind, _, _, _ in activity_state.active_instances()):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id)
            return

        # BattlePass.battle_pass.battle_pass_level_ups[level].battle_pass_reward
        # 每级固定两条 [{item_i_d,item_num}x2]: 第1条为免费奖励, 第2条为付费奖励
        bp = _find_battle_pass(req.activity_battle_pass_id)
        levels = bp.get("battle_pass_level_ups") if bp else None
        if not isinstance(levels, (list, tuple)) or not levels:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(
                MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
            )  # 2133,2134
            return

        configured = {row["level"]: row for row in levels
                      if isinstance(row, dict) and row.get("level")}
        if req.level and req.level not in configured:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id)
            return
        current_level, _, _ = db.bp_get_exp(session.player_id, req.activity_battle_pass_id)
        if req.level > current_level:
            rsp.status = StatusCode.StatusCode_BattlePass_LevelLimit
            session.send(MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id)
            return

        idx = 0 if req.is_get_free_reward else 1
        reward_list = []
        # level=0 表示当前等级内一键领取；每一级仍使用原领取键独立去重。
        for level in (req.level,) if req.level else sorted(configured):
            if level > current_level:
                continue
            reward_cfgs = configured[level].get("battle_pass_reward")
            if not isinstance(reward_cfgs, (list, tuple)) or idx >= len(reward_cfgs):
                continue
            reward = reward_cfgs[idx]
            if not isinstance(reward, dict) or not reward.get("item_i_d"):
                continue
            if not db.try_claim(
                session.player_id, "bp_level_reward",
                f"{req.activity_battle_pass_id}:{level}:{req.is_get_free_reward}",
            ):
                if req.level:
                    rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
                continue
            reward_list.append((reward["item_i_d"], reward.get("item_num", 1)))
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        item_mgr.grant_items(
            session.player_id, reward_list, rsp_items=rsp.rewards,
            pack_notice=pack, session=session,
        )

        session.send(
            MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
        )  # 2133,2134
        session.send(MsgId.PackNotice, pack, 0)
        send_reward_notice(session, req.activity_battle_pass_id)
