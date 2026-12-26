"""收藏进度按资源表中的点位所属场景统计，登录与收集响应共用。"""

import utils.db as db
from config import Config
from proto.net_pb2 import PBCollectionRewardData
from utils.res_loader import res, table_rows


def item_scene(item_id):
    region = item_id // 1000 % 100
    return Config.COLLECTION_REGION_SCENES.get(region, region)


def scene_counts(player_id, collection_type):
    """按有效收藏点位还原各地图数量；不把货币余额当作收集进度。"""
    ids = {row["i_d"] for row in table_rows("CollectionItem", "collection_item")
           if isinstance(row, dict) and row.get("i_d")
           and row.get("new_collection_type") == collection_type}
    counts = {}
    for saved_type, blob in db.get_collection(player_id):
        if saved_type != collection_type:
            continue
        item = PBCollectionRewardData.FromString(blob)
        if item.item_id in ids:
            scene = item_scene(item.item_id)
            counts[scene] = counts.get(scene, 0) + 1
    return counts


def scene_items(player_id, scene_id):
    # CollectionTreasureInfos是宝箱点位，不能当作书籍、水晶等收藏品。
    ids = set()
    for row in res["CollectionItem"]["collection_item"]["datas"]:
        if item_scene(row["i_d"]) == scene_id:
            ids.add(row["i_d"])
    result = {}
    for collection_type, blob in db.get_collection(player_id):
        item = PBCollectionRewardData()
        item.ParseFromString(blob)
        if item.item_id in ids:
            result.setdefault(collection_type, []).append(item)
    return result


def fill_progress(collection, scene_id, count):
    collection.level = 1
    collection.exp = count
    sheet = Config.COLLECTION_LEVEL_SHEETS.get(collection.type)
    if not sheet:
        return
    row = next(
        (row for row in res["Level"][sheet]["datas"] if row["i_d"] == scene_id), None
    )
    if row is None:
        return
    for entry in row.get(sheet + "_info", ()):
        need = entry.get("need_exp", 0)
        if not need or collection.exp < need:
            break
        collection.exp -= need
        collection.level = entry["level"] + 1
