"""每日疲劳额度：内部保留溢出额度，下发客户端时封顶100%。"""

import random

from config import Config
from network.msg_id import MsgId
from proto import net_pb2 as pb
from utils import db, refresh


def _rates(counts):
    kill_cost, treasures = counts
    return (
        max(Config.DROP_RATE_MINIMUM, Config.KILL_DROP_RATE_MAXIMUM - kill_cost),
        max(Config.DROP_RATE_MINIMUM, Config.TREASURE_DROP_RATE_MAXIMUM - treasures),
    )


def rates(player_id):
    """返回当前游戏日的内部(击杀掉落率, 宝箱掉落率)，单位为百分数。"""
    return _rates(db.get_drop_counts(player_id, refresh.day_index()))


def record_kill(player_id, monster_tag):
    """调用方确认实际掉落后，按怪物级别扣减一次额度。"""
    cost = Config.KILL_DROP_RATE_COSTS.get(monster_tag, Config.KILL_DROP_RATE_COSTS[1])
    return _rates(db.add_drop_counts(player_id, refresh.day_index(), kills=cost))


def record_lucky_drop(player_id):
    """幸运怪物实际生成动态宝箱时，额外扣减击杀额度。"""
    return _rates(db.add_drop_counts(player_id, refresh.day_index(), kills=Config.LUCKY_DROP_RATE_COST))


def record_treasure(player_id):
    return _rates(db.add_drop_counts(player_id, refresh.day_index(), treasures=1))


def filter_items(items, rate):
    """每条奖励独立判定；金币、装备、材料等全部使用同一个掉落率。"""
    if rate >= Config.DROP_RATE_DEFAULT:
        return items
    return [item for item in items if random.random() < rate / Config.DROP_RATE_DEFAULT]


def fill_info(player_id, info, values=None):
    values = rates(player_id) if values is None else values
    values = tuple(min(Config.DROP_RATE_DEFAULT, value) for value in values)
    info.kill_drop_rate, info.treasure_drop_rate = values
    return values


def sync(session, values=None):
    """显示数值改变或跨日恢复时下发通知；返回内部掉落率。"""
    values = rates(session.player_id) if values is None else values
    displayed = tuple(min(Config.DROP_RATE_DEFAULT, value) for value in values)
    if getattr(session, "drop_rate_values", None) != displayed:
        notice = pb.PlayerTiredDropNotice(status=pb.StatusCode_OK)
        fill_info(session.player_id, notice.drop_rate_info, values)
        session.drop_rate_values = displayed
        session.send(MsgId.PlayerTiredDropNotice, notice, 0)
    return values
