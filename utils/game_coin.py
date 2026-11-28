"""游戏币的惰性恢复与消耗，读改写共用玩家物品锁。"""

import time

from config import Config
from proto.net_pb2 import ItemDetail
from utils import db, item_mgr
from utils.pb_create import make_item
from utils.res_loader import table_rows


def _config_int(key, fallback):
    row = next((row for row in table_rows("GlobalConfig", "config")
                if isinstance(row, dict) and row.get("key") == key), None)
    values = row.get("values") if row else None
    if not isinstance(values, (list, tuple)) or not values:
        return fallback
    if not isinstance(values[0], (int, str)):
        return fallback
    return int(values[0])


def spend_up_to(player_id, maximum):
    """恢复游戏币后最多消耗maximum枚，返回(实际消耗量, 扣除后的物品详情)。"""
    coin_max = _config_int("GameCoinMax", Config.GAME_COIN_MAX_FALLBACK)
    initial = _config_int("GameCoinIni", Config.GAME_COIN_INITIAL_FALLBACK)
    recover_seconds = _config_int("GameCoinTimeRecover", Config.GAME_COIN_RECOVER_SECONDS_FALLBACK)
    if recover_seconds <= 0:
        recover_seconds = Config.GAME_COIN_RECOVER_SECONDS_FALLBACK
    now = int(time.time())
    with item_mgr.player_lock(player_id):
        detail = ItemDetail()
        blob = db.get_item_detail(player_id, Config.GAME_COIN_ITEM_ID)
        if blob:
            detail.ParseFromString(blob)
        else:
            make_item(Config.GAME_COIN_ITEM_ID, 0, player_id, detail)
        held = detail.main_item.base_item.num
        last = db.get_game_coin_recover_time(player_id)
        if last is None:
            held = max(held, initial)
            db.set_game_coin_recover_time(player_id, now)
        elif held >= coin_max:
            db.set_game_coin_recover_time(player_id, now)
        else:
            recovered = max(0, (now - last) // recover_seconds)
            if recovered:
                held = min(coin_max, held + recovered)
                db.set_game_coin_recover_time(
                    player_id, now if held >= coin_max else last + recovered * recover_seconds
                )
        spent = min(max(0, held), max(0, maximum))
        detail.main_item.base_item.num = held - spent
        detail.main_item.is_new = False
        db.set_item_detail(player_id, detail.SerializeToString(), Config.GAME_COIN_ITEM_ID)
    return spent, detail
