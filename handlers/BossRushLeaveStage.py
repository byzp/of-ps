from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    BossRushLeaveStageReq,
    BossRushLeaveStageRsp,
    BossRushStageBattleInfo,
    StatusCode,
)

from utils import achieve_track, boss_rush_state, db, dungeon_state
import time


@packet_handler(MsgId.BossRushLeaveStageReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id), achieve_track.batch(session):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = BossRushLeaveStageReq()
        req.ParseFromString(data)

        rsp = BossRushLeaveStageRsp()
        rsp.status = StatusCode.StatusCode_OK

        info_blob = db.get_boss_rush_info(session.player_id, req.season_id)
        if not info_blob:
            rsp.stage_best_score = 0
            rsp.best_total_score = 0
            rsp.total_rank_ratio = 0
            session.send(MsgId.BossRushLeaveStageRsp, rsp, packet_id)
            return

        config = boss_rush_state.configuration(req.season_id)
        if config is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.BossRushLeaveStageRsp, rsp, packet_id)
            return
        season_data, stage_group = config
        info = boss_rush_state.load_info(session.player_id, req.season_id, stage_group)

        total_damage_hp = req.total_damage_hp
        win = req.win

        stage_index = info.current_stage_index
        if not 0 <= stage_index < len(stage_group):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.BossRushLeaveStageRsp, rsp, packet_id)
            return

        stage_info = boss_rush_state.stage_info(info, stage_index)

        # 获取当前关卡的目标血量
        max_hp = stage_group[stage_index].get("max_h_p", 0)

        # 耗时
        total_consume_time = 0
        battle_start_time = db.get_boss_rush_start(session.player_id, int(str(req.season_id)))
        if battle_start_time > 0:
            total_consume_time = max(0, int(time.time() * 1000) - battle_start_time)
        db.clear_boss_rush_start(session.player_id, int(str(req.season_id)))
        saved_battle = BossRushStageBattleInfo()
        saved_battle.CopyFrom(req.battle_info)
        saved_battle.stage_index = stage_index
        db.set_boss_rush_battle(session.player_id, int(str(req.season_id)), saved_battle.SerializeToString())

        # 更新最后一个team的数据
        if len(stage_info.teams) > 0:
            team = stage_info.teams[-1]
            team.total_damage_hp = total_damage_hp
            team.total_consume_time = total_consume_time
            if max_hp > 0 and team.total_damage_hp > max_hp:
                team.total_damage_hp = max_hp

        # 累加当前对局的分数和伤害（不超过最大值）
        stage_info.total_score += total_damage_hp
        stage_info.total_damage_hp += total_damage_hp
        if max_hp > 0 and stage_info.total_damage_hp > max_hp:
            stage_info.total_damage_hp = max_hp
        stage_info.total_consume_time += total_consume_time

        # 检查是否达到目标血量
        is_passed = False
        if win or (max_hp > 0 and stage_info.total_damage_hp >= max_hp):
            stage_info.is_passed = True
            is_passed = True
            boss_rush_state.finish_dungeon(
                session, stage_group[stage_index]["dungeon_i_d"], stage_info.total_consume_time
            )

        # 更新累计信息
        info.best_total_score = 0
        for si in info.stage_infos:
            info.best_total_score += si.best_score
        info.total_rank_ratio = 0

        # 如果通过，触发结算
        if is_passed:
            info.challenge_end_time = 0
            info.current_stage_index = -1
            info.used_characters.clear()
            # 结算每个stage
            for si in info.stage_infos:
                if si.total_score > si.best_score:
                    si.best_score = si.total_score
                si.total_score = 0
                si.total_damage_hp = 0
                si.teams.clear()

            # 重新计算总最佳分数
            info.best_total_score = 0
            for si in info.stage_infos:
                info.best_total_score += si.best_score

        # 保存并序列化
        db.set_boss_rush_info(
            session.player_id, info.season_id, info.SerializeToString()
        )

        rsp.stage_best_score = stage_info.best_score
        rsp.best_total_score = info.best_total_score
        rsp.total_rank_ratio = info.total_rank_ratio

        session.send(MsgId.BossRushLeaveStageRsp, rsp, packet_id)
