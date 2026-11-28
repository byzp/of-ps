"""角色纪念日进阶奖励组的配置与购买；调用方统一使用商店购买锁。"""

from proto.net_pb2 import Character, EBagItemTag, ItemDetail, StatusCode
import utils.db as db
from utils import item_mgr, shop_state
from utils.res_loader import find_row, table_rows


def character_for_shop(shop_id):
    return next(
        (row for row in table_rows("Character", "character")
         if isinstance(row, dict) and row.get("shop_i_d") == shop_id),
        None,
    )


def payment_config(character_id, grid_id=None):
    character = find_row("Character", "character", character_id)
    if character is None or not character.get("shop_i_d"):
        return None
    shop = find_row("Shop", "grid", character["shop_i_d"])
    grids = shop.get("items") if shop is not None else None
    if not isinstance(grids, (list, tuple)) or not grids:
        return None
    source = next(
        (row for row in grids if isinstance(row, dict) and row.get("grid_i_d")
         and (grid_id is None or row["grid_i_d"] == grid_id)), None,
    )
    if source is None or not source.get("shop_pool_i_d"):
        return None
    pool = find_row("Shop", "pool", source["shop_pool_i_d"])
    items = pool.get("items") if pool is not None else None
    if not isinstance(items, (list, tuple)) or not items:
        return None
    product = items[0]
    if not isinstance(product, dict):
        return None
    grid = dict(source, pool_index=product.get("index", 1))
    currencies = product.get("shop_currency_item")
    if not isinstance(currencies, (list, tuple)) or not currencies:
        return None
    costs = []
    for currency in currencies:
        if not isinstance(currency, dict) or "price" not in currency:
            return None
        item_id, price = int(currency.get("currency_i_d", 101)), int(currency["price"])
        if item_id <= 0 or price < 0:
            return None
        costs.append((item_id, price))
    return grid, costs


def unlock_payment(player_id, character_id, pack_notice, grid_id=None):
    """购买该角色的一整组进阶奖励；已解锁不再扣费，奖励由领奖请求领取。"""
    characters = db.get_characters(player_id, character_id)
    if not characters:
        return StatusCode.StatusCode_BAD_REQ, None, None
    config = payment_config(character_id, grid_id)
    if config is None:
        return StatusCode.StatusCode_CFG_NOT_FOUND, None, None
    grid, costs = config
    character = Character.FromString(characters[0])
    if not character.is_unlock_payment:
        if not item_mgr.consume_items(player_id, costs, pack_notice=pack_notice):
            return StatusCode.StatusCode_ITEM_NOT_ENOUGH, None, grid
        character = db.unlock_character_payment(
            player_id, character_id, grid["shop_pool_i_d"], shop_state.limit_period(grid)
        )
    updated = ItemDetail()
    updated.main_item.item_id = character_id
    updated.main_item.item_tag = EBagItemTag.EBagItemTag_Card
    updated.main_item.character.CopyFrom(character)
    return StatusCode.StatusCode_OK, updated, grid
