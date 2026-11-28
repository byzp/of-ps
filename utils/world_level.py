"""世界等级使用 Level.world_level.level；无 level 的基础配置对应 0 级。"""

from proto.net_pb2 import Achieve
import utils.db as db
from utils.res_loader import find_row, table_rows


def config(level):
    return next(
        (row for row in table_rows("Level", "world_level")
         if isinstance(row, dict) and row.get("level", 0) == level), None,
    )


def requirements_met(player_id, level):
    row = config(level)
    if row is None:
        return False
    if level == 0:
        return True
    conditions = row.get("world_level_info")
    if not isinstance(conditions, (list, tuple)) or not conditions:
        return False
    ids = [info["achieve_i_d"] for info in conditions
           if isinstance(info, dict) and info.get("achieve_i_d")]
    if len(ids) != len(conditions):
        return False
    records = db.get_achievement_records(player_id, ids)
    for achieve_id in ids:
        target = find_row("Achieve", "achieve", achieve_id)
        if target is None or not records.get(achieve_id):
            return False
        if Achieve.FromString(records[achieve_id]).count < target.get("count_param", 1):
            return False
    return True
