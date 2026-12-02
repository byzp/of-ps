"""过期对象与每日重置的惰性刷新助手。"""

from config import Config

import time

from utils.res_loader import res


def day_index(now=None):
    """当前游戏日序号，按配置的固定 UTC 时差及每日刷新小时计算。"""
    now = time.time() if now is None else now
    offset = (Config.SERVER_TIMEZONE_UTC_OFFSET_HOURS - Config.DAY_RESET_HOUR) * 3600
    return int((now + offset) // 86400)


def moon_spot_ttl_ms():
    """祈愿石信标存活期 MoonSpot.moon_spot.recycle_seconds"""
    row = res["MoonSpot"]["moon_spot"]["datas"][0]
    return int(row.get("recycle_seconds", 3600)) * 1000
