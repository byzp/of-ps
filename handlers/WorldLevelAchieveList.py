from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import WorldLevelAchieveListRsp, StatusCode
from utils.res_loader import table_rows
import utils.db as db
from utils import flag_state


@packet_handler(MsgId.WorldLevelAchieveListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = WorldLevelAchieveListRsp()
        rsp.status = StatusCode.StatusCode_OK
        flag_state.unlock_world_level_challenges(session)
        rsp.unlock_world_levels.extend(db.get_unlocked_world_levels(session.player_id))
        condition_ids = []
        for row in table_rows("Level", "world_level"):
            if not isinstance(row, dict):
                continue
            conditions = row.get("world_level_info")
            if not isinstance(conditions, (list, tuple)):
                continue
            condition_ids.extend(
                info["achieve_i_d"] for info in conditions
                if isinstance(info, dict) and info.get("achieve_i_d")
            )
        records = db.get_achievement_records(session.player_id, condition_ids)
        for achieve_id in dict.fromkeys(condition_ids):
            tmp = rsp.achieves.add(achieve_id=achieve_id)
            if records.get(achieve_id):
                tmp.ParseFromString(records[achieve_id])

        session.send(MsgId.WorldLevelAchieveListRsp, rsp, packet_id)  # 1523,1524
