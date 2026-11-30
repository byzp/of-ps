"""装备随机属性；词条池按等级条目指定，数值为客户端插值参数。"""

import random

from config import Config
from utils.res_loader import find_row


def fill_random_properties(equipment, level_group, resource="Armor"):
    """每个已配置的副属性槽抽取一条，副属性间不重复，允许与主属性相同。"""
    used = set()
    prefix = resource.lower()
    maximum = (Config.ARMOR_PROPERTY_ROLL_MAX if resource == "Armor"
               else Config.WEAPON_PROPERTY_ROLL_MAX)
    for slot in ("random_property1_i_d", "random_property2_i_d", "random_property3_i_d"):
        pool_id = level_group.get(slot)
        if not isinstance(pool_id, (int, str)) or not pool_id:
            continue
        pool = find_row(resource, f"{prefix}_random_property", int(pool_id))
        rows = pool.get(f"{prefix}_random_property_group_info") if pool else None
        if not isinstance(rows, (list, tuple)):
            continue
        choices = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            property_type, value_id = row.get("new_property_type", 0), row.get("random_value_i_d")
            if not isinstance(property_type, (int, str)) or not isinstance(value_id, (int, str)):
                continue
            if int(value_id) and int(property_type) not in used:
                choices.append(row)
        if not choices:
            continue
        entry = random.choice(choices)
        property_type = int(entry.get("new_property_type", 0))
        equipment.random_property.add(property_type=property_type,
                                      value=random.randint(0, maximum))
        used.add(property_type)
    return bool(equipment.random_property)
