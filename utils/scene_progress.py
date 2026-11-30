"""按客户端探索项目读取真实完成记录，不依赖独立累加的探索点数。"""

from collections import Counter

from config import Config
from proto.net_pb2 import AreaData, BattleState, ChallengeData, EMissionType
from utils import collection_state, db
from utils.res_loader import table_rows


def riddle_ids(scene_id):
    """解谜没有scene_i_d字段，按区域关联表确定所属地图。"""
    relations = {r["i_d"]: r for r in table_rows("Area", "area_relation_data")
                 if isinstance(r, dict) and r.get("i_d")}
    result = set()
    for scene in table_rows("Area", "area_data"):
        if not isinstance(scene, dict) or scene.get("i_d") != scene_id:
            continue
        for area in scene.get("area_data_group") or ():
            relation = relations.get(area.get("relevance_pool_i_d"), {})
            for entry in relation.get("area_relation_data_group") or ():
                if entry.get("riddle_i_d"):
                    result.add(entry["riddle_i_d"])
    return result


def counts(player_id, scene_id):
    """返回各探索项目的完成数；每项最多按Scene配置的total计入。"""
    configured = next((r for r in table_rows("Scene", "scene_progress")
                       if isinstance(r, dict) and r.get("i_d") == scene_id), None)
    if configured is None:
        return {}
    # CollectionItem类型与客户端eUISceneProgressType的对应关系。
    collected = collection_state.scene_items(player_id, scene_id)
    done = Counter({progress_type: len(collected.get(collection_type, ()))
                    for collection_type, progress_type in
                    Config.COLLECTION_PROGRESS_TYPES.items()})
    areas = [AreaData.FromString(blob) for blob in db.get_area(player_id, scene_id)]
    done[12] = sum(area.area_state == AreaData.Unlock for area in areas)
    challenges = [ChallengeData.FromString(blob)
                  for blob in db.get_challenge(player_id, scene_id)]
    done[14] = sum(challenge.state == BattleState.Finish for challenge in challenges)
    scenic = set()
    for flag in table_rows("Flag", "flag"):
        if not isinstance(flag, dict) or flag.get("scene_i_d") != scene_id:
            continue
        for group in flag.get("flag_group_info") or ():
            if group.get("new_mission_type") == EMissionType.EMissionType_ScenicSpot:
                battle_id = group.get("relation_i_d")
                if battle_id and db.has_flag_battle(player_id, battle_id):
                    scenic.add(battle_id)
    done[0] = len(scenic)
    done[15] = sum(db.has_riddle_complete(player_id, rid) for rid in riddle_ids(scene_id))
    return {entry.get("new_progress_type", 0):
            min(done[entry.get("new_progress_type", 0)], entry.get("total", 0))
            for entry in configured.get("scene_progress_info") or ()}


def completed(player_id, scene_id):
    """地图与探索成就共用同一份实际完成数，重复游玩不增加探索度。"""
    return sum(counts(player_id, scene_id).values())
