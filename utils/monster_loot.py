"""普通怪本地掉落策略；有明确奖励池的怪物仍使用原池。"""

import random

from config import Config
from proto.net_pb2 import ItemDetail
from utils.pb_create import make_item, _box_equipment_level
from utils.res_loader import res
from utils.equipment_pool import random_equipment_ids, choose_weapon
from utils import world_level as world_rules


def roll(player_id, player_level, world_level, team=None):
    if random.random() >= Config.NORMAL_MONSTER_DROP_CHANCE:
        return []
    equipment = random_equipment_ids()
    material_ids = {
        row["get_item_i_d"]
        for row in res["Spin"]["spin_item"]["datas"]
        if row.get("spin_level") == 1
        and row.get("new_spin_type") == Config.NORMAL_MONSTER_MATERIAL_SPIN_TYPE
    }
    pools = {}
    for row in res["Item"]["item"]["datas"]:
        item_id = row["i_d"]
        tag = row.get("new_bag_item_tag")
        if tag in (2, 3) and item_id not in equipment:
            continue
        if tag == 8 and item_id not in material_ids:
            continue
        if tag in (2, 3, 8):
            pools.setdefault(tag, []).append(item_id)
    categories = [
        (tag, weight)
        for tag, weight in Config.NORMAL_MONSTER_DROP_WEIGHTS
        if pools.get(tag)
    ]
    if not categories:
        return []
    maximum_level = world_rules.equipment_level_cap(world_level, player_level)
    items = []
    for _ in range(random.randint(*Config.NORMAL_MONSTER_DROP_COUNT)):
        tag = random.choices(
            [tag for tag, _ in categories], weights=[weight for _, weight in categories]
        )[0]
        candidates = world_rules.equipment_candidates(pools[tag], world_level) if tag in (2, 3) else pools[tag]
        item_id = choose_weapon(candidates, player_id, team) if tag == 2 else random.choice(candidates)
        count = random.randint(*Config.NORMAL_MONSTER_MATERIAL_COUNT) if tag == 8 else 1
        level = _box_equipment_level(item_id, maximum_level) if tag in (2, 3) else None
        item = make_item(item_id, count, player_id, equipment_level=level)
        item.pack_type = ItemDetail.PackType.PackType_TempStorageArea
        items.append(item)
    return items
