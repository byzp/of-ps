"""每日疲劳掉落率：显示、实际掉落和次日恢复共用持久化计数。"""

import random

from config import Config
from network.msg_id import MsgId
from proto import net_pb2 as pb
from utils import db, refresh


def _rates(counts):
    kills, treasures = counts
    return (
        max(Config.DROP_RATE_MINIMUM, Config.DROP_RATE_DEFAULT - kills // Config.KILL_DROP_RATE_STEP_KILLS),
        max(Config.DROP_RATE_MINIMUM,
            Config.DROP_RATE_DEFAULT - max(0, treasures - Config.TREASURE_DROP_RATE_FREE_OPENS)),
    )


def rates(player_id):
    """返回当前游戏日的(击杀掉落率, 宝箱掉落率)，单位为百分数。"""
    return _rates(db.get_drop_counts(player_id, refresh.day_index()))


def record_kill(player_id):
    return _rates(db.add_drop_counts(player_id, refresh.day_index(), kills=1))


def record_treasure(player_id):
    return _rates(db.add_drop_counts(player_id, refresh.day_index(), treasures=1))


def filter_items(items, rate):
    """每条奖励独立判定；金币、装备、材料等全部使用同一个掉落率。"""
    if rate >= Config.DROP_RATE_DEFAULT:
        return items
    return [item for item in items if random.random() < rate / Config.DROP_RATE_DEFAULT]


def fill_info(player_id, info, values=None):
    values = rates(player_id) if values is None else values
    info.kill_drop_rate, info.treasure_drop_rate = values
    return values


def sync(session, values=None):
    """数值改变或跨日恢复时下发通知；返回本次使用的掉落率。"""
    values = rates(session.player_id) if values is None else values
    if getattr(session, "drop_rate_values", None) != values:
        notice = pb.PlayerTiredDropNotice(status=pb.StatusCode_OK)
        fill_info(session.player_id, notice.drop_rate_info, values)
        session.drop_rate_values = values
        session.send(MsgId.PlayerTiredDropNotice, notice, 0)
    return values
