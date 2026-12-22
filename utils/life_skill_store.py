# 生活技能等级持久化层
# 已迁移到 utils/db.py 的 life_skills 表, 服务器重启不丢失

import time

import utils.db as db
from config import Config
from utils.res_loader import table_rows


def skill_config(life_type, skill_id):
    """返回逐级配置、生活等级键和材料键；未知类型/技能返回空配置。"""
    config = Config.LIFE_SKILL_LEVEL_UP_SKILL_TABLES.get(life_type)
    if not config:
        return (), None, None
    resource, table, items_key, level_key, needs_key = config
    for row in table_rows(resource, table):
        if not isinstance(row, dict) or row.get("i_d") != skill_id:
            continue
        levels = row.get(items_key)
        if not isinstance(levels, (list, tuple)):
            return (), level_key, needs_key
        return tuple(entry for entry in levels if isinstance(entry, dict)), level_key, needs_key
    return (), level_key, needs_key


def fill_skills(player_id, life_type, target):
    """把持久化的完整技能快照写入 repeated SingleLifeSkillInfo。"""
    for skill_id, (level, start_time) in sorted(get_skills(player_id, life_type).items()):
        target.add(skill_id=skill_id, lv=level, start_study_time=start_time)


def remaining_time(levels, level, start_time, now):
    """等级为正在学习的目标等级；时间为秒，0 表示该等级已学成。"""
    row = next((entry for entry in levels if entry.get("level") == level), None)
    if row is None or not start_time:
        return 0
    duration = row.get("need_time")
    if not isinstance(duration, (int, float, str)):
        return 0
    return max(0, start_time + int(duration) - now)


def get_skills(player_id, life_type, now=None):
    """返回技能快照；自然学成时清除学习标记，离线和重启后同样生效。"""
    now = int(time.time()) if now is None else now
    with db.player_scope(player_id):
        skills = db.get_life_skills(player_id, life_type)
        if not isinstance(skills, dict):
            return {}
        for skill_id, (level, start_time) in skills.items():
            levels, _, _ = skill_config(life_type, skill_id)
            if levels and start_time and not remaining_time(levels, level, start_time, now):
                db.set_life_skill(player_id, life_type, skill_id, level, 0)
                skills[skill_id] = (level, 0)
        return skills


def active_effects(player_id, life_type, now=None):
    """返回已学成等级的 {效果类型: (参数1, 参数2)}，学习中沿用上一级。"""
    now = int(time.time()) if now is None else now
    effects = {}
    for skill_id, (level, start_time) in get_skills(player_id, life_type, now).items():
        levels, _, _ = skill_config(life_type, skill_id)
        if remaining_time(levels, level, start_time, now):
            level -= 1
        row = next((entry for entry in levels if entry.get("level") == level), None)
        if row is None:
            continue
        key = "param1" if life_type == 2 else "spell_param1"
        value = row.get(key)
        if not isinstance(value, (int, float, str)):
            continue
        effect_type = row.get("new_life_spell_effect_type", 0)
        if not isinstance(effect_type, (int, str)):
            continue
        second = row.get("param2" if life_type == 2 else "spell_param2", 0)
        if not isinstance(second, (int, float, str)):
            second = 0
        effects[int(effect_type)] = (float(value), float(second))
    return effects


def set_skills(player_id, life_type, skills):
    """持久化技能数据"""
    db.set_life_skills(player_id, life_type, skills)
