"""social 组共享内存态模块(照片分享墙 / 实物奖品收货地址 / 心愿单 / SP密码)。

本模块不含 Handler 类, 仅被 social 组 handler import。
业务状态写入对应领域表，内存字典只用于协议查询缓存。
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)


# ---------------- 照片分享墙 ----------------
photos = {}
lock_photo = threading.Lock()

_next_code = [int(time.time()) * 100]  # 分享码, 用时间戳做基数避免重启后重复


def new_photo_code():
    """分配一个新的照片分享码(调用方无需持锁)"""
    with lock_photo:
        _next_code[0] += 1
        return _next_code[0]


# 每人额外购买的上传格子数 {player_id: int}
extra_upload_grid = {}

# 上传上限基础值(未知, 暂定)
UPLOAD_MAX_BASE = 30
TODAY_UPLOAD_LIMIT = 10


def fill_preview(info, record, viewer_id):
    """用内存记录填充 PhotoPreviewInfo"""
    info.code = record["code"]
    info.player_label = record["player_id"]
    info.player_id = record["player_id"]
    info.player_name = record["player_name"]
    info.head = record["head"]
    info.title = record["title"]
    info.likes_total = len(record["likes"])
    info.likes_status = viewer_id in record["likes"]
    info.activity_id = record["activity_id"]
    info.status = 1  # AuditStatus_SUCCESS


def fill_detail(info, record, viewer_id):
    """用内存记录填充 PhotoDetailInfo"""
    info.code = record["code"]
    info.player_label = record["player_id"]
    info.player_id = record["player_id"]
    info.player_name = record["player_name"]
    info.head = record["head"]
    info.upload_time = record["upload_time"]
    info.title = record["title"]
    info.tag1 = record["tag1"]
    info.tag2 = record["tag2"]
    info.tag3 = record["tag3"]
    info.likes_total = len(record["likes"])
    info.favorite_total = len(record["favorites"])
    info.dye_download_total = record["dye_download_total"]
    info.likes_status = viewer_id in record["likes"]
    info.favorite_status = viewer_id in record["favorites"]
    info.character_id = record["character_id"]
    info.weapon_id = record["weapon_id"]
    info.activity_id = record["activity_id"]
    if record["camera_param"]:
        info.camera_param.ParseFromString(record["camera_param"])
    info.status = 1  # AuditStatus_SUCCESS


# ---------------- 实物奖品收货地址 ----------------
express_address = {}
lock_express = threading.Lock()

# ---------------- 心愿单 ----------------
wish_lists = {}
# 本周为好友赠送次数 {player_id: int}（读取时按周切换）
week_send_count = {}
lock_wish = threading.Lock()

WISH_LIST_MAX = 10  # 心愿单容量上限(未知, 暂定)


def find_wish_pool_id(shop_id, grid_id):
    """由商店格子反查奖池 id, 查不到返回 0"""
    try:
        from utils.res_loader import res

        for grid in res["Shop"]["grid"]["datas"]:
            if grid.get("i_d") == shop_id:
                for items in grid.get("items", []):
                    if items.get("grid_i_d") == grid_id:
                        return items.get("shop_pool_i_d", 0)
    except Exception:
        pass
    return 0


# ---------------- SP(二级密码) ----------------
# {player_id: {"password": str, "open": bool}}
sp_state = {}
lock_sp = threading.Lock()


# ---------------- 领域表持久化 ----------------


def load():
    """从领域表恢复缓存，不启动周期快照线程。"""
    import utils.db as db

    with lock_photo:
        photos.clear()
        photos.update(db.load_social_photos())
        _next_code[0] = max([_next_code[0], *photos])
        extra, addresses, wishes, weekly, passwords = db.load_social_accounts(time.strftime("%G-W%V"))
        extra_upload_grid.clear()
        extra_upload_grid.update(extra)
    with lock_express:
        express_address.clear()
        express_address.update(addresses)
    with lock_wish:
        wish_lists.clear()
        wish_lists.update(wishes)
        week_send_count.clear()
        week_send_count.update(weekly)
    with lock_sp:
        sp_state.clear()
        sp_state.update(passwords)


def persist_photo(code):
    import utils.db as db
    record = photos.get(code)
    if record is None:
        db.del_photo_share(str(code))
    else:
        db.save_social_photo(record)


def persist_address(player_id):
    import utils.db as db
    db.set_express_address(player_id, express_address[player_id])


def persist_wish(player_id):
    import utils.db as db
    db.set_wish_list(player_id, wish_lists.get(player_id, {}))


def persist_week_count(player_id):
    import utils.db as db
    db.set_wish_weekly_count(player_id, time.strftime("%G-W%V"), week_send_count.get(player_id, 0))


def persist_sp(player_id):
    import utils.db as db
    db.set_secondary_password(player_id, sp_state[player_id])


def save():
    """业务变更已经写入内存数据库，磁盘保存由顶层 db.save 负责。"""



_week_token = time.strftime("%G-W%V")


def refresh_wish_week():
    global _week_token
    current = time.strftime("%G-W%V")
    if current != _week_token:
        import utils.db as db
        week_send_count.clear()
        week_send_count.update(db.get_wish_weekly_counts(current))
        _week_token = current
