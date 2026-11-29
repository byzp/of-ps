"""客户端按CollectionItem点位ID加载大月亮；服务端每天提供可见点位和交互状态。"""

from functools import lru_cache
import random

from config import Config
from utils import db, refresh
from utils.res_loader import table_rows


def scene_id(moon_id):
    region = moon_id // 1000 % 100
    return Config.EMOTION_MOON_REGION_SCENES.get(region, Config.COLLECTION_REGION_SCENES.get(region, region))


@lru_cache(maxsize=1)
def pools():
    result = {}
    for row in table_rows("CollectionItem", "collection_item"):
        if not isinstance(row, dict) or row.get("new_collection_type") != Config.EMOTION_MOON_COLLECTION_TYPE:
            continue
        moon_id = row.get("i_d")
        if not isinstance(moon_id, int) or moon_id <= 0:
            continue
        result.setdefault(scene_id(moon_id), []).append(moon_id)
    return {sid: tuple(sorted(ids)) for sid, ids in result.items()}


def active_ids(scene, day=None):
    """同一天所有玩家和频道使用同一组选点，重登与服务端重启不会重抽。"""
    candidates = pools()
    if scene == Config.EMOTION_MOON_FIXED_SCENE_ID:
        return candidates.get(scene, ())
    worlds = sorted(sid for sid, ids in candidates.items()
                    if sid != Config.EMOTION_MOON_FIXED_SCENE_ID
                    and len(ids) >= Config.EMOTION_MOON_DAILY_COUNT)
    if not worlds:
        return ()
    rng = random.Random(f"emotion-moon:{refresh.day_index() if day is None else day}")
    selected = rng.choice(worlds)
    if scene != selected:
        return ()
    return tuple(sorted(rng.sample(candidates[selected], Config.EMOTION_MOON_DAILY_COUNT)))


def fill_info(rsp, player_id, scene):
    day = refresh.day_index()
    interacted = db.get_emotion_moon_interactions(player_id, day)
    for moon_id in active_ids(scene, day):
        rsp.emotion_moons.add(moon_id=moon_id, interacted=moon_id in interacted)
