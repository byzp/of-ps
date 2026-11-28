"""玩家持有的限时全局 Buff。"""

import utils.db as db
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
    now = int(time.time()) if now is None else int(now)
    return db.get_buffs(player_id, "global", now)


def apply_item(player_id, item_id, count=1, now=None):
    buff = ITEM_BUFFS.get(item_id)
    if buff is None or count <= 0:
        return None
    buff_id, duration = buff
    now = int(time.time()) if now is None else int(now)
    end_time = db.extend_global_buff(player_id, buff_id, duration * count, now)
    return buff_id, end_time
