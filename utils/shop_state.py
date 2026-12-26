"""商店展示、商品池选择与限购周期统一读取当前资源配置。"""

import random
import threading

import utils.db as db
from utils import refresh
from utils.res_loader import find_row, table_rows

_purchase_locks = {}


def purchase_lock(player_id):
    """同一玩家的限购检查、扣款和发奖串行，避免免费礼包并发重复领取。"""
    return _purchase_locks.setdefault(player_id, threading.Lock())


def limit_period(grid):
    """展示与购买使用同一周期计数；日、周、月均沿用配置的刷新时刻。"""
    refresh_type = grid.get("new_shop_refresh_type")
    if refresh_type == 2:
        period = f"d{refresh.day_index()}"
    elif refresh_type == 3:
        period = f"w{refresh.week_index()}"
    elif refresh_type == 4:
        period = f"m{refresh.month_index()}"
    else:
        period = "p"
    return period


def buy_times(player_id, grid):
    return int(db.get_shop_purchase_count(player_id, grid["shop_pool_i_d"], purchase_period(grid)) or 0)


def purchase_period(grid):
    """每日收购按提交物品独立计数，同池的其他物品不共享涨价次数。"""
    period = limit_period(grid)
    item_id = grid.get("acquisition_item_id")
    return f"{period}:item:{item_id}" if item_id else period


def acquisition_cost(currency, bought, times):
    """批量收购逐次累计阶梯消耗，超过阶梯长度后沿用最后一档。"""
    ladder = find_row("Shop", "increasing", currency.get("increasing_i_d"))
    prices = ladder.get("items") if ladder is not None else None
    if not isinstance(prices, (list, tuple)) or not prices:
        return int(currency["price"]) * times
    if any(not isinstance(row, dict) for row in prices):
        return int(currency["price"]) * times
    stop = min(bought + times, len(prices))
    count = max(0, stop - bought)
    cost = sum(int(prices[index].get("price", 0))
               for index in range(min(bought, len(prices)), stop))
    return cost + (times - count) * int(prices[-1].get("price", 0))


def _acquisition_item_id(product):
    """每日收购池以唯一的消耗物品作为去重依据，奖励货币可能相同。"""
    currencies = product.get("shop_currency_item")
    if not isinstance(currencies, (list, tuple)) or len(currencies) != 1:
        return 0
    currency = currencies[0]
    if not isinstance(currency, dict):
        return 0
    item_id = currency.get("currency_i_d", 101)
    return int(item_id) if isinstance(item_id, (int, str)) else 0


def grid_rows(shop_id, player_id):
    """每日收购同一玩家、游戏日固定选品，跨格子按提交物品去重。"""
    row = find_row("Shop", "grid", shop_id)
    if row is None:
        return None
    sources = row.get("items")
    if not isinstance(sources, (list, tuple)):
        return []
    info = find_row("Shop", "info", shop_id)
    acquisition = info is not None and info.get("new_shop_type") == 8
    rng = random.Random(f"shop:{player_id}:{shop_id}:{refresh.day_index()}") if acquisition else None
    used_items = set()
    pools = {pool["i_d"]: pool for pool in table_rows("Shop", "pool")
             if isinstance(pool, dict) and "i_d" in pool}
    result = []
    for source in sources:
        if not isinstance(source, dict) or "shop_pool_i_d" not in source:
            continue
        item = dict(source)
        pool_items = pools.get(source["shop_pool_i_d"], {}).get("items", ())
        if not isinstance(pool_items, (list, tuple)):
            pool_items = ()
        if acquisition:
            candidates = []
            for product in pool_items:
                if not isinstance(product, dict):
                    continue
                item_id = _acquisition_item_id(product)
                if item_id > 0 and item_id not in used_items:
                    candidates.append(product)
            if not candidates:
                continue
            selected = rng.choice(candidates)
            item_id = _acquisition_item_id(selected)
            used_items.add(item_id)
            item["pool_index"] = selected.get("index", 1)
            item["acquisition_item_id"] = item_id
            result.append(item)
            continue
        # grid.index是展示排序，不是商品在pool.items中的index。
        first = pool_items[0] if pool_items and isinstance(pool_items[0], dict) else {}
        item["pool_index"] = first.get("index", 1)
        result.append(item)
    return result
