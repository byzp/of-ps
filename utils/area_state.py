"""地标等级、任务与分级奖励的资源表入口。"""

from config import Config
from proto.net_pb2 import AreaData
from utils import item_mgr
from utils.res_loader import find_row, table_rows
from utils.reward_resolver import resolve_reward


def level_group(scene_id, area_id):
    scene = find_row("Area", "area_data", scene_id)
    entries = scene.get("area_data_group") if scene else None
    if not isinstance(entries, (list, tuple)):
        return ()
    entry = next((row for row in entries if isinstance(row, dict) and row.get("area_i_d") == area_id), None)
    levels = find_row("Area", "area_level_data", entry.get("area_level_i_d")) if entry else None
    group = levels.get("area_level_data_group") if levels else None
    return group if isinstance(group, (list, tuple)) else ()


def missions(level):
    pool = find_row("Area", "area_mission_data", level.get("mission_pool_i_d"))
    entries = pool.get("area_mission_data_group") if pool else None
    return entries if isinstance(entries, (list, tuple)) else ()


def point_ids(scene_id, point_type):
    """按区域关联表返回各地标的挑战或解谜点位，不把场景 ID 当作区域 ID。"""
    scenes = {row["i_d"]: row for row in table_rows("Area", "area_data")
              if isinstance(row, dict) and row.get("i_d")}
    relations = {row["i_d"]: row for row in table_rows("Area", "area_relation_data")
                 if isinstance(row, dict) and row.get("i_d")}
    scene = scenes.get(scene_id)
    entries = scene.get("area_data_group") if scene else None
    if not isinstance(entries, (list, tuple)):
        return {}
    result = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("area_i_d"):
            continue
        relation = relations.get(entry.get("relevance_pool_i_d"))
        points = relation.get("area_relation_data_group") if relation else None
        if not isinstance(points, (list, tuple)):
            continue
        result[entry["area_i_d"]] = {
            point[point_type + "_i_d"] for point in points
            if isinstance(point, dict) and point.get(point_type + "_i_d")
        }
    return result


def rewards(area_id, level, player_level=0):
    """Reward 奖池按区域编号、地标序号、升级前等级排列；城市编号为51~53。"""
    region, index = divmod(area_id, 1000)
    region = Config.AREA_REWARD_REGIONS.get(region, region)
    pool_id = Config.AREA_REWARD_POOL_BASE + region * 1000 + index * 10 + level
    if find_row("Reward", "reward_pool", pool_id) is None:
        return []
    return resolve_reward(pool_id, player_level)


def fill_preview(area, scene_id):
    """场景初始化、解锁和升级共用当前等级的下一次升级奖励预览。"""
    del area.items[:]
    current = next((row for row in level_group(scene_id, area.area_id)
                    if isinstance(row, dict) and row.get("level") == max(1, area.level)), None)
    if area.area_state == AreaData.Unlock and current and current.get("mission_pool_i_d"):
        area.items.extend(item_mgr.base_item(iid, count) for iid, count in rewards(area.area_id, max(1, area.level)))
