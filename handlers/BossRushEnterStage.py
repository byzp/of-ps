from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    BossRushEnterStageReq,
    BossRushEnterStageRsp,
    BossRushStageBattleInfo,
    StatusCode,
)

from utils import boss_rush_state, db, dungeon_state


@packet_handler(MsgId.BossRushEnterStageReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = BossRushEnterStageReq()
        req.ParseFromString(data)

        rsp = BossRushEnterStageRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.season_id = req.season_id

        # BossRushStartChallenge/开始->(BossRushEnterStage->BossRushStartBattle->BossRushLeaveStage)/多次分段小战斗->BossRushTerminateChallenge/结束

        # 保存队伍信息到BossRushInfo.stage_infos[stage_index].teams
        info_blob = db.get_boss_rush_info(session.player_id, req.season_id)
        config = boss_rush_state.configuration(req.season_id)
        if not info_blob or config is None:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.BossRushEnterStageRsp, rsp, packet_id)
            return
        if (
            not req.characters or len(req.characters) > 3
            or any(not db.get_characters(session.player_id, char_id)
                   for char_id in req.characters)
        ):
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.BossRushEnterStageRsp, rsp, packet_id)
            return
        if info_blob:
            info = boss_rush_state.load_info(session.player_id, req.season_id, config[1])

            # 根据current_stage_index确定当前关卡
            stage_index = info.current_stage_index
            if not 0 <= stage_index < len(config[1]):
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.BossRushEnterStageRsp, rsp, packet_id)
                return

            # 获取对应的stage_info
            stage_info = boss_rush_state.stage_info(info, stage_index)

            # 添加新的队伍信息
            team = stage_info.teams.add()
            team.characters.extend(req.characters)
            team.total_damage_hp = 0
            team.total_consume_time = 0

            # 累积记录角色
            for char_id in req.characters:
                if char_id not in info.used_characters:
                    info.used_characters.append(char_id)

            db.set_boss_rush_info(
                session.player_id, req.season_id, info.SerializeToString()
            )

        # 初始化空的battle_info
        battle_info = BossRushStageBattleInfo()
        saved_battle = db.get_boss_rush_battle(session.player_id, int(str(req.season_id)))
        if saved_battle:
            battle_info.ParseFromString(saved_battle)
        battle_info.stage_index = stage_index
        rsp.battle_info.CopyFrom(battle_info)

        session.send(MsgId.BossRushEnterStageRsp, rsp, packet_id)
