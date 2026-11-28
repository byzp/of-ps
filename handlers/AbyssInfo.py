from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import AbyssInfoRsp, StatusCode, DungeonData

import utils.db as db
from utils.res_loader import res
from utils import dungeon_state, abyss_rank


@packet_handler(MsgId.AbyssInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = AbyssInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        dungeons = db.get_dungeon(session.player_id)
        seasons = [(9000001, 1000)]  # 常规深渊
        current = abyss_rank.current_season()
        if current is not None:
            rsp.in_progress_season_id = current["i_d"]
            seasons.append((current["i_d"], current["season_stage"]))
        for i in seasons:
            rsp.abyss_info.season_info[i[0]].season_id = i[0]
            for ii in res["Abyss"]["abyss_stage"]["datas"]:
                if ii["i_d"] == i[1]:
                    for iii in ii["abyss_stage_group_info"]:
                        if dungeons.get(iii["dungeon_i_d"]):
                            di = rsp.abyss_info.season_info[i[0]].dungeon_info[
                                iii["dungeon_i_d"]
                            ]
                            tmp = DungeonData()
                            tmp.ParseFromString(dungeons[iii["dungeon_i_d"]])
                            di.dungeon_id = tmp.dungeon_id
                            upper, lower = dungeon_state.abyss_teams(tmp)
                            team = di.abyss_teams.add()
                            team.char1, team.char2, team.char3 = upper
                            if iii.get("is_double_team"):
                                team = di.abyss_teams.add()
                                team.char1, team.char2, team.char3 = lower
                            di.finish_time = tmp.last_finish_time
        session.send(MsgId.AbyssInfoRsp, rsp, packet_id)
