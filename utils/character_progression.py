"""角色经验曲线与升级计算，饮料升级和战斗经验使用同一份资源。"""

from proto.net_pb2 import EBagItemTag
from utils import item_mgr
from utils.res_loader import find_row, table_rows


def character_config(character_id):
    return find_row("Character", "character", character_id)


def level_curve(character_id):
    """读取角色 growth_level_i_d 对应的 level/need_exp；配置缺失返回 None。"""
    config = character_config(character_id)
    curve_id = config.get("growth_level_i_d") if config else None
    if not isinstance(curve_id, (int, str)):
        return None
    row = find_row("Character", "level", int(curve_id))
    entries = row.get("level_info") if row else None
    if not isinstance(entries, (list, tuple)) or not entries:
        return None
    curve = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        level, need = entry.get("level"), entry.get("need_exp")
        if not isinstance(level, (int, str)) or not isinstance(need, (int, str)):
            return None
        level, need = int(level), int(need)
        if level <= 0 or need <= 0 or level in curve:
            return None
        curve[level] = need
    return curve


def add_exp(character, amount, curve):
    """在内存中增加经验；缺少所需等级曲线时返回 False 且不改变角色。"""
    if (
        not isinstance(curve, dict) or not curve
        or character.level <= 0
        or character.max_level < character.level
        or amount < 0
        or any(level not in curve for level in range(character.level, character.max_level))
    ):
        return False
    level, exp = character.level, character.exp + amount
    while level < character.max_level and exp >= curve[level]:
        exp -= curve[level]
        level += 1
    character.level = level
    character.exp = 0 if level >= character.max_level else exp
    return True


def unlock_level_heads(session, character, pack_notice=None):
    """按 Head 的角色等级条件发放头像并返回新增道具；已拥有时不重复发放。"""
    conditions = {
        int(row["i_d"]): row for row in table_rows("Achieve", "achieve")
        if isinstance(row, dict) and isinstance(row.get("i_d"), (int, str))
        and row.get("new_achieve_condition") == 35
    }
    rewards = []
    with item_mgr.player_lock(session.player_id):
        for head in table_rows("Head", "head"):
            if not isinstance(head, dict):
                continue
            condition_id, head_id = head.get("achieve_condition_i_d"), head.get("head_i_d")
            if not isinstance(condition_id, (int, str)) or not isinstance(head_id, (int, str)):
                continue
            condition = conditions.get(int(condition_id))
            if not condition:
                continue
            params, target = condition.get("param"), condition.get("count_param")
            if not isinstance(params, (list, tuple)) or len(params) != 1:
                continue
            if not isinstance(params[0], (int, str)) or not isinstance(target, (int, str)):
                continue
            if int(params[0]) != character.character_id or character.level < int(target):
                continue
            head_id = int(head_id)
            item = find_row("Item", "item", head_id)
            if not item or item.get("new_bag_item_tag") != EBagItemTag.EBagItemTag_Head:
                continue
            if item_mgr.get_num(session.player_id, head_id) <= 0:
                rewards.append((head_id, 1))
        return item_mgr.grant_items(
            session.player_id, rewards, pack_notice=pack_notice, session=session,
        )


def update_scene_level(session, character):
    for field in ("char1", "char2", "char3"):
        member = getattr(session.scene_player.team, field)
        if member.char_id == character.character_id:
            member.char_lv = character.level
