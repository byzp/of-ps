"""补给箱冷却自注册/上次领取起计算，查询不重新计时。"""

import random

from config import Config
import utils.db as db


def interval_seconds():
    low, high = Config.SUPPLY_BOX_COOLDOWN_MINUTES
    return random.randint(min(low, high), max(low, high)) * 60


def next_reward_time(player_id):
    value = db.get_supply_box_next(player_id)
    if value is None:
        created = db.get_players_info(player_id, "create_time")[0]
        value = int(created) + interval_seconds()
        db.set_supply_box_next(player_id, value)
    return int(value)
