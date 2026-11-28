"""战令(BattlePass)经验/等级 —— 薄封装, 统一委托 utils/db.py。

经验保存在 battle_pass_progress 表，
真实经验曲线见 db._bp_*。
"""

import utils.db as db


def add_exp(player_id, battle_pass_id, exp):
    return db.bp_add_exp(player_id, battle_pass_id, exp)


def get_exp(player_id, battle_pass_id):
    return db.bp_get_exp(player_id, battle_pass_id)
