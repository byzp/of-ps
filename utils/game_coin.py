"""游戏币恢复时钟；库存余额及消耗全部由 item_mgr 结算。"""

import time

from config import Config
from utils import db, item_mgr


def recover(player_id, *, now=None):
    """结算恢复时钟，返回统一物品接口给出的当前余额。"""
    now = int(time.time()) if now is None else now
    interval = Config.GAME_COIN_RECOVER_SECONDS
    if interval <= 0:
        raise ValueError("GameCoinTimeRecover must be positive")
    with item_mgr.player_lock(player_id):
        last = db.get_game_coin_recover_time(player_id)
        ticks = max(0, (now - last) // interval) if last is not None else 0
        detail, _ = item_mgr.recover_stack(
            player_id, Config.GAME_COIN_ITEM_ID, ticks,
            initial=last is None, create=True,
        )
        if last is None or item_mgr.resource_full(player_id, Config.GAME_COIN_ITEM_ID, detail):
            db.set_game_coin_recover_time(player_id, now)
        elif ticks:
            db.set_game_coin_recover_time(player_id, last + ticks * interval)
        return detail


def spend_up_to(player_id, maximum):
    """返回 (实际消耗量, 扣除后的物品详情)。"""
    with item_mgr.player_lock(player_id):
        recover(player_id)
        return item_mgr.take_up_to(player_id, Config.GAME_COIN_ITEM_ID, maximum)
