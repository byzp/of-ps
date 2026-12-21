"""在客户端支持的正 int32 UID 范围内均匀选择一个空号。"""

import random


MIN_PLAYER_ID = 1000001
MAX_PLAYER_ID = 0x7FFFFFFF


def random_available_id(occupied_ids):
    """随机选择空位的序号，再跳过占用号；不会因最大 UID 越界而耗尽。"""
    occupied = sorted({uid for uid in occupied_ids if MIN_PLAYER_ID <= uid <= MAX_PLAYER_ID})
    available = MAX_PLAYER_ID - MIN_PLAYER_ID + 1 - len(occupied)
    if available <= 0:
        raise OverflowError("Local player ID space exhausted")
    player_id = MIN_PLAYER_ID + random.randrange(available)
    for uid in occupied:
        if uid > player_id:
            break
        player_id += 1
    return player_id
