"""玩家持有的限时全局 Buff。"""

import pickle
import time

ITEM_BUFFS = {
    481: (481, 1 * 86400),
    482: (481, 3 * 86400),
    483: (481, 7 * 86400),
    484: (481, 30 * 86400),
    485: (481, 15 * 86400),
    491: (491, 1 * 86400),
    492: (491, 3 * 86400),
    493: (491, 7 * 86400),
    494: (491, 30 * 86400),
    495: (491, 15 * 86400),
}


def active(player_id, now=None):
    import utils.db as db

    raw = db.get_kv(player_id, "buffs", "global", b"")
    store = pickle.loads(raw) if raw else {}
    if not isinstance(store, dict):
        return {}
    now = int(time.time()) if now is None else int(now)
    live = {int(buff_id): int(end) for buff_id, end in store.items() if int(end) > now}
    if live != store:
        db.set_kv(player_id, "buffs", "global", pickle.dumps(live))
    return live


def apply_item(player_id, item_id, count=1, now=None):
    import utils.db as db

    buff = ITEM_BUFFS.get(item_id)
    if buff is None or count <= 0:
        return None
    buff_id, duration = buff
    now = int(time.time()) if now is None else int(now)
    store = active(player_id, now)
    end_time = max(now, store.get(buff_id, 0)) + duration * count
    store[buff_id] = end_time
    db.set_kv(player_id, "buffs", "global", pickle.dumps(store))
    return buff_id, end_time
