"""防具随机属性；词条池按armor_property等级条目指定，数值为客户端插值参数。"""

import random

from config import Config
from utils.res_loader import find_row


def fill_random_properties(armor, level_group):
    """每个已配置的副属性槽抽取一条，副属性间不重复，允许与主属性相同。"""
    used = set()
    for slot in ("random_property1_i_d", "random_property2_i_d", "random_property3_i_d"):
        pool_id = level_group.get(slot)
        if not pool_id:
            continue
        pool = find_row("Armor", "armor_random_property", pool_id)
        rows = pool.get("armor_random_property_group_info") if pool else None
        if not isinstance(rows, (list, tuple)):
            continue
        choices = [row for row in rows if isinstance(row, dict)
                   and row.get("random_value_i_d")
                   and int(row.get("new_property_type", 0)) not in used]
        if not choices:
            continue
        entry = random.choice(choices)
        property_type = int(entry.get("new_property_type", 0))
        armor.random_property.add(property_type=property_type,
                                  value=random.randint(0, Config.ARMOR_PROPERTY_ROLL_MAX))
        used.add(property_type)
