"""按客户端探索项目读取真实完成记录，不依赖独立累加的探索点数。"""

from collections import Counter

from config import Config
from proto.net_pb2 import AreaData, BattleState, ChallengeData, EMissionType
from utils import area_state, collection_state, db
from utils.res_loader import table_rows


def riddle_ids(scene_id):
    return riddle_scenes().get(scene_id, set())


def riddle_scenes():
    """优先按区域关联表归属；漏关联点位由资源名的场景编号补足。"""
    result = {scene["i_d"]: set().union(*area_state.point_ids(scene["i_d"], "riddle").values())
              for scene in table_rows("Area", "area_data")
              if isinstance(scene, dict) and scene.get("i_d")}
    linked = set().union(*result.values())
    for row in table_rows("Riddle", "riddle"):
        if not isinstance(row, dict) or not row.get("i_d") or row["i_d"] in linked:
            continue
        asset = row.get("asset_full_name")
        if not isinstance(asset, str):
            continue
        # Riddle..._4001 属于场景4；..._1001001 属于场景1001。
        suffix = asset.rsplit("_", 1)[-1]
        if suffix.isdecimal():
            result.setdefault(int(suffix) // 1000, set()).add(row["i_d"])
    return result


def challenge_ids(scene_id):
    """全部 Challenge 类型都属于限时挑战，地图归属由配置决定。"""
    return {row["i_d"] for row in table_rows("Challenge", "challenge")
            if isinstance(row, dict) and row.get("i_d")
            and row.get("scene_i_d") == scene_id}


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
    valid_challenges = challenge_ids(scene_id)
    done[14] = len({challenge.challenge_id for challenge in challenges
                    if challenge.state == BattleState.Finish
                    and challenge.challenge_id in valid_challenges})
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
    done[15] = len(db.get_completed_riddles(player_id) & riddle_ids(scene_id))
    return {entry.get("new_progress_type", 0):
            min(done[entry.get("new_progress_type", 0)], entry.get("total", 0))
            for entry in configured.get("scene_progress_info") or ()}


def completed(player_id, scene_id):
    """地图与探索成就共用同一份实际完成数，重复游玩不增加探索度。"""
    return sum(counts(player_id, scene_id).values())
