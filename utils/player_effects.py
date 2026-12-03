"""临时背包和跟随宠物效果：登录初始化，效果变化时更新会话缓存。"""

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import ItemDetail, PackNotice, StatusCode
from server import scene_data
from utils import db
from utils.res_loader import table_rows

# 资源里的比例以万分比表达，完整度也是万分比，全程整数计算。
RATE_SCALE = 10000
EFFECT_SCALE = RATE_SCALE * RATE_SCALE
PACK_BUFF_TYPE = 5
BOX_COIN_BUFF_TYPE = 8
_PACK_EFFECTS = None


def pack_effects():
    global _PACK_EFFECTS
    if _PACK_EFFECTS is None:
        _PACK_EFFECTS = {int(row["i_d"]): int(row["para"])
                         for row in table_rows("PlayerAbility", "player_ability")
                         if isinstance(row, dict) and row.get("new_unlock_ability_type") == 103}
    return _PACK_EFFECTS


def pet_rates(player_id):
    """仅跟随宠物生效；天性优点随完整度增强，缺点随完整度减轻。"""
    instance_id = db.get_players_info(player_id, "pet_instance_id")[0]
    blob = db.get_item_detail(player_id, None, instance_id) if instance_id else None
    if not blob:
        return 0, 0
    detail = ItemDetail.FromString(blob)
    if detail.main_item.WhichOneof("item") != "pet":
        return 0, 0
    pet = detail.main_item.pet
    nature = next((row for row in table_rows("Pet", "nature")
                   if row["i_d"] == pet.nature_id), {})
    completeness = next((row for row in table_rows("Pet", "completeness")
                         if row["i_d"] == pet.integrity_id), {})
    species = next((row for row in table_rows("Pet", "pet")
                    if row["i_d"] == detail.main_item.item_id), {})
    rates = {PACK_BUFF_TYPE: 0, BOX_COIN_BUFF_TYPE: 0}
    for prefix, sign, factor in (
        ("skilled", 1, RATE_SCALE + int(completeness.get("positive_effect", 0))),
        ("lack", -1, max(0, RATE_SCALE - int(completeness.get("reverse_effect", 0)))),
    ):
        kind = nature.get(f"new_{prefix}_buff_type")
        values = nature.get(f"{prefix}_buff_value") or ()
        if kind in rates and values:
            rates[kind] += sign * int(values[0]) * factor
    kind, values = species.get("new_special_feature"), species.get("parma") or ()
    if kind in rates and values:
        rates[kind] += int(values[0]) * RATE_SCALE
    return rates[PACK_BUFF_TYPE], rates[BOX_COIN_BUFF_TYPE]


def recalculate(session, notify=True):
    effects = pack_effects()
    slots = Config.TEMP_PACK_BASE_MAX
    for item_id, blob in db.get_stack_items(session.player_id, effects).items():
        item = ItemDetail.FromString(blob)
        slots += effects[item_id] * max(0, item.main_item.base_item.num)
    pack_rate, coin_rate = pet_rates(session.player_id)
    maximum = max(0, (slots * (EFFECT_SCALE + pack_rate) + EFFECT_SCALE - 1) // EFFECT_SCALE)
    previous = getattr(session, "temp_pack_max_size", None)
    session.temp_pack_max_size = maximum
    session.pet_box_coin_rate = coin_rate
    if notify and maximum != previous:
        session.send(MsgId.PackNotice, PackNotice(
            status=StatusCode.StatusCode_OK, temp_pack_max_size=maximum
        ), 0)
    return maximum


def capacity(session):
    maximum = getattr(session, "temp_pack_max_size", None)
    return recalculate(session, notify=False) if maximum is None else maximum


def refresh_player(player_id, session=None):
    targets = [session] if session is not None and session.player_id == player_id else [
        other for other in scene_data.get_session()
        if other.player_id == player_id and not getattr(other, "remote", False)
    ]
    for target in targets:
        recalculate(target)


def items_changed(player_id, item_ids, session=None):
    if any(item_id in pack_effects() for item_id in item_ids):
        refresh_player(player_id, session)


def apply_box_coins(session, items):
    capacity(session)
    rate = session.pet_box_coin_rate
    if not rate:
        return
    for item in items:
        if item.main_item.item_id == 101 and item.main_item.WhichOneof("item") == "base_item":
            value = item.main_item.base_item.num
            item.main_item.base_item.num = max(0, value * (EFFECT_SCALE + rate) // EFFECT_SCALE)
