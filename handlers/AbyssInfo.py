from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import AbyssInfoRsp, StatusCode, BONUS_100, BONUS_50, BONUS_0, CHALLENGE

import utils.db as db
from utils import dungeon_state, abyss_rank, abyss_state


@packet_handler(MsgId.AbyssInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        rsp = AbyssInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        seasons = [9000001]  # 常规深渊
        current = abyss_rank.current_season()
        if current is not None:
            rsp.in_progress_season_id = current["i_d"]
            seasons.append(current["i_d"])
        for season_id in seasons:
            info = rsp.abyss_info.season_info[season_id]
            info.season_id = season_id
            for bonus, target in ((BONUS_100, info.dungeon_info),
                                  (BONUS_50, info.dungeon_info50),
                                  (BONUS_0, info.dungeon_info0),
                                  (CHALLENGE, info.dungeon_info0)):
                ids = abyss_rank.dungeon_ids(season_id, bonus)
                times = db.get_abyss_best_times(session.player_id, ids, bonus)
                for stage in abyss_rank.stage_groups(season_id):
                    did = stage["dungeon_i_d"]
                    if did not in ids:
                        continue
                    blob = db.get_dungeon(session.player_id, did)
                    if not blob and did not in times:
                        continue
                    # 预设队伍仍可显示；计时只取对应难度，不混用其他难度的最佳成绩。
                    if did not in times and bonus not in (BONUS_100, CHALLENGE):
                        continue
                    tmp = dungeon_state.load(session.player_id, did)
                    di = target[did]
                    di.dungeon_id = did
                    di.is_challenge = bonus == CHALLENGE
                    di.finish_time = times.get(did, tmp.last_finish_time if season_id == 9000001 else 0)
                    teams = dungeon_state.abyss_teams(tmp)
                    for characters in teams[:2 if stage.get("is_double_team") else 1]:
                        team = di.abyss_teams.add()
                        team.char1, team.char2, team.char3 = characters
        session.send(MsgId.AbyssInfoRsp, rsp, packet_id)
        for season_id in seasons:
            abyss_state.sync_progress(session, season_id)
