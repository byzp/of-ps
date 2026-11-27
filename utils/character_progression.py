"""角色经验曲线与升级计算，饮料升级和战斗经验使用同一份资源。"""

from utils.res_loader import find_row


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


def update_scene_level(session, character):
    for field in ("char1", "char2", "char3"):
        member = getattr(session.scene_player.team, field)
        if member.char_id == character.character_id:
            member.char_lv = character.level
