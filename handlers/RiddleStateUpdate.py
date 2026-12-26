from utils import achieve_track as _at

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    RiddleStateUpdateReq,
    RiddleStateUpdateRsp,
    StatusCode,
    PackNotice,
    BattleState,
)

import utils.db as db
from utils.res_loader import find_row
from utils.reward_resolver import resolve_reward
from utils import item_mgr, scene_progress

"""
# 谜题状态更新 1323 1324
Riddle.riddle: 100 个场景解谜(翻鼓/铃铛/绣球等, 文案见 string_riddle),
reward_pool_i_d / repeat_reward_pool_i_d 按对应 gain_reward_type 解释：
宝箱类型指向 TreasureBox.riddle_treasure_box，直接发放类型指向奖励池。
"""


@packet_handler(MsgId.RiddleStateUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = RiddleStateUpdateReq()
        req.ParseFromString(data)

        rsp = RiddleStateUpdateRsp()
        rsp.status = StatusCode.StatusCode_BAD_REQ

        cfg = find_row("Riddle", "riddle", req.riddle_id)
        if cfg is None or req.riddle_id not in scene_progress.riddle_ids(session.scene_id):
            session.send(MsgId.RiddleStateUpdateRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK
        riddle_data = rsp.riddle_data
        riddle_data.riddle_id = req.riddle_id
        riddle_data.state = req.battle_state
        riddle_data.is_win = req.is_win

        if req.battle_state != BattleState.Finish or not req.is_win:
            session.send(MsgId.RiddleStateUpdateRsp, rsp, packet_id)
            return

        first = not db.has_riddle_complete(session.player_id, req.riddle_id)
        pool_id = (
            cfg.get("reward_pool_i_d") if first else cfg.get("repeat_reward_pool_i_d")
        )
        gain_type = cfg.get(
            "new_gain_reward_type" if first else "new_repeat_gain_reward_type", 0,
        )
        is_box = gain_type == 1  # 客户端 eGainRewardType.TreasureBox
        if pool_id and is_box:
            box = find_row("TreasureBox", "riddle_treasure_box", pool_id)
            if box is None:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.RiddleStateUpdateRsp, rsp, packet_id)
                return
            index = db.next_dynamic_chest_index(session.player_id)
            db.set_dynamic_chest(session.player_id, index, box["i_d"])
            rsp.dynamic_treasure_box_base_info.box_id = box["i_d"]
            rsp.dynamic_treasure_box_base_info.index = index

        db.mark_riddle_complete(session.player_id, req.riddle_id)
        _at.report(session, "riddle_done", match=req.riddle_id, first=first)
        _at.refresh_degree(session)
        session.send(MsgId.RiddleStateUpdateRsp, rsp, packet_id)
        if not pool_id or is_box:
            return

        row = db.get_players_info(session.player_id, "level")
        reward_list = resolve_reward(pool_id, row[0] if row else 0)
        if not reward_list:
            return
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        item_mgr.grant_items(
            session.player_id,
            reward_list,
            pack_notice=pack,
            session=session,
        )
        session.send(MsgId.PackNotice, pack, 0)
