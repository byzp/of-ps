"""生活技能的服务端结算；效果编号和参数取各职业的 *_spell 表。"""

import random

from utils import item_mgr


def value(effects, effect_type):
    return effects.get(effect_type, (0, 0))[0]


def success_rate(life_type, recipe, effects, has_camp_fire=False):
    """加工与制作采用各自的成功率技能，加成后限制在 0~1。"""
    effect_type = {
        1: 1 if recipe.get("new_cook_food_type") == 1 else 0,
        3: 18,
        4: 21 if recipe.get("new_handicraft_type") == 1 else 17,
        5: 6 if recipe.get("new_spin_type") == 1 else 7,
    }.get(life_type)
    bonus = value(effects, effect_type)
    if life_type == 1 and has_camp_fire:
        bonus += value(effects, 5)
    return max(0, min(1, float(recipe.get("successful_probability", 1)) + bonus))


def material_costs(life_type, recipe, effects):
    """只减少材料，不减少精力；减免数量向下取整，返还也按实际扣除量。"""
    keys = {
        1: ("cook_food_items", "food_item_i_d", "food_item_count", 4),
        3: ("make_items", "item_i_d", "item_count", 25),
        4: ("handicraft_items", "item_i_d", "item_count", 22),
        5: ("spin_items", "item_i_d", "item_count", 8),
    }
    table_key, id_key, count_key, effect_type = keys[life_type]
    rows = recipe.get(table_key)
    if not isinstance(rows, (list, tuple)):
        return {}
    materials = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id, count = row.get(id_key), row.get(count_key)
        if not isinstance(item_id, (int, str)) or not isinstance(count, (int, str)):
            continue
        item_id, count = int(item_id), int(count)
        if item_id > 0 and count > 0:
            materials[item_id] = materials.get(item_id, 0) + count
    discount = max(0, min(1, value(effects, effect_type)))
    if life_type == 5 and recipe.get("new_spin_type") == 1:
        discount = 0
    return {item_id: count - min(count, int(count * discount + 1e-9))
            for item_id, count in materials.items()}


def finish_craft(session, life_type, effects, materials, result, pack):
    """成功后的精力恢复和幸运返还；失败不触发，不返还未扣除的材料。"""
    energy_effect = {3: 26, 4: 23, 5: 10}.get(life_type)
    energy = max(0, int(value(effects, energy_effect)))
    if energy:
        item_mgr.grant_items(session.player_id, [(11, energy)], pack_notice=pack, session=session)
    refund_effect = {4: 24, 5: 9}.get(life_type)
    chance, count = effects.get(refund_effect, (0, 0))
    eligible = [item_id for item_id, amount in materials.items() if amount > 0]
    if count <= 0 or chance <= 0 or not eligible or random.random() >= chance:
        return
    item_id = random.choice(eligible)
    count = min(materials[item_id], int(count))
    item_mgr.grant_items(session.player_id, [(item_id, count)], pack_notice=pack, session=session)
    result.skill_return_items.add(item_id=item_id, num=count)
    result.is_lucky_return = True
