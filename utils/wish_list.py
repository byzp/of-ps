"""好友心愿单的配置查询及增删；不保存内存副本。"""

import time

from config import Config
from proto.net_pb2 import StatusCode, WishListOperateType
from utils import db
from utils.res_loader import find_row


def find_pool_id(shop_id, grid_id):
    shop = find_row("Shop", "grid", shop_id)
    entries = shop.get("items") if shop else None
    if not isinstance(entries, (list, tuple)):
        return 0
    return next((row.get("shop_pool_i_d", 0) for row in entries
                 if isinstance(row, dict) and row.get("grid_i_d") == grid_id), 0)


@db.operation
def operate(player_id, req, pool_id):
    wish = db.get_wish_list(player_id)
    key = (req.shop_id, req.grid_id)
    if req.operate_type == WishListOperateType.WishListOperateType_Add:
        if key in wish:
            return StatusCode.StatusCode_WISH_LIST_EXIST
        if len(wish) >= Config.WISH_LIST_MAX:
            return StatusCode.StatusCode_WISH_LIST_LIMIT
        db.set_wish_entry(player_id, {
            "shop_id": req.shop_id, "grid_id": req.grid_id,
            "pool_id": pool_id, "create_time": int(time.time()),
        })
    elif req.operate_type == WishListOperateType.WishListOperateType_Del:
        if key not in wish:
            return StatusCode.StatusCode_WISH_LIST_NOT_EXIST
        db.delete_wish_entry(player_id, req.shop_id, req.grid_id)
    return StatusCode.StatusCode_OK
