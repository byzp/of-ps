"""物品按玩家粒度加锁的统一收支入口。

堆叠物品的数量、增减、扣费和经验结算共用 STACKABLE_ITEM_LIMITS 配置，
STACKABLE_ITEM_UNSIGNED_IDS 中的物品余额另以 0 为下限。
实例物品保持独立的创建和成长逻辑。
"""

from config import Config

import logging

from proto.net_pb2 import (
    Character,
    BaseItem,
    EBagItemTag,
    ItemDetail,
    PackNotice,
    PlayerUnlockFunctionNotice,
    PlayerLevelExpNotice,
    StatusCode,
)
from network.msg_id import MsgId
from server import scene_data

import utils.db as db
from utils import achieve_track, action_unlock, chat_expression, player_ability, player_effects
from utils import stamina
from utils import pb_create
from utils.res_loader import find_row, res, table_rows

logger = logging.getLogger(__name__)


def limits(item_id=None):
    """读取全局数量边界；按配置中的物品 ID 应用无符号协议边界。"""
    values = Config.STACKABLE_ITEM_LIMITS
    if not isinstance(values, list) or len(values) != 2:
        raise ValueError("STACKABLE_ITEM_LIMITS must be [minimum, maximum]")
    lower, upper = values
    if (type(lower) is not int or type(upper) is not int
            or not -9_223_372_036_854_775_807 - 1 <= lower <= 0 <= upper <= 9_223_372_036_854_775_807):
        raise ValueError("STACKABLE_ITEM_LIMITS must contain signed int64 bounds including zero")
    unsigned_ids = Config.STACKABLE_ITEM_UNSIGNED_IDS
    if (not isinstance(unsigned_ids, list)
            or any(type(identity) is not int or not 0 < identity <= (1 << 32) - 1
                   for identity in unsigned_ids)):
        raise ValueError("STACKABLE_ITEM_UNSIGNED_IDS must be a list of positive uint32 item IDs")
    if item_id in unsigned_ids:
        lower, upper = 0, min(upper, (1 << 32) - 1)
    return lower, upper


def quantity(value, *, item_id=None, unsigned=False):
    lower, upper = limits(item_id)
    if unsigned:
        lower = 0
    return max(lower, min(upper, value))


def experience(value):
    """玩家级内经验由经验道具产生，协议为无符号数。"""
    # 经验协议为 uint32，配置不能使其超过协议的可表示范围。
    return min((1 << 32) - 1, quantity(value, unsigned=True))


def parse_quantity(value):
    """解析 GM 有符号数量；任意长度数字在转换前按统一配置截断。"""
    if not isinstance(value, str) or not value.isascii():
        return None
    digits = value[1:] if value[:1] in ("+", "-") else value
    if not digits or not digits.isdecimal():
        return None
    normalized = digits.lstrip("0")
    if not normalized:
        return None
    sign = -1 if value.startswith("-") else 1
    lower, upper = limits()
    limit = str(upper) if sign > 0 else str(lower).lstrip("-")
    if len(normalized) > len(limit) or len(normalized) == len(limit) and normalized >= limit:
        return upper if sign > 0 else lower
    return sign * int(normalized)


def resource_cap(player_id, item_id):
    """体力、精力和游戏币的业务持有上限；同时服从全局无符号数量边界。"""
    if item_id == Config.GAME_COIN_ITEM_ID:
        return quantity(Config.GAME_COIN_MAX, unsigned=True)
    if item_id not in (Config.VITALITY_ITEM_ID, Config.ENERGY_ITEM_ID):
        raise ValueError(f"Item {item_id} has no recovery cap")
    info = db.get_players_info(player_id, "level")
    row = find_row("Level", "player_level", info[0]) if info else None
    row = row or {}
    if item_id == Config.VITALITY_ITEM_ID:
        return quantity(row.get("player_vitality", Config.BASE_VITALITY_MAX), unsigned=True)
    return quantity(row.get("player_energy", Config.BASE_ENERGY_MAX), unsigned=True)


def resource_full(player_id, item_id, detail=None):
    count = detail.main_item.base_item.num if detail is not None else get_num(player_id, item_id)
    return count >= resource_cap(player_id, item_id)


def fitting_count(player_id, item_id, requested, bundle_size):
    """按剩余容量确定购买份数；业务上限不由调用方传入。"""
    if bundle_size <= 0:
        raise ValueError("Item bundle size must be positive")
    remaining = max(0, resource_cap(player_id, item_id) - get_num(player_id, item_id))
    return min(max(0, requested), (remaining + bundle_size - 1) // bundle_size)


def set_count(base_item, value):
    """设置 BaseItem 数量，返回实际数量；由物品自身 ID 确定边界。"""
    base_item.num = quantity(value, item_id=base_item.item_id)
    return base_item.num


def change_count(base_item, delta):
    """GM 增减与奖励叠加共用；增量和最终余额分别受限。"""
    # 无符号策略只约束余额，负增量仍用于正常减少该物品。
    current, delta = quantity(base_item.num, item_id=base_item.item_id), quantity(delta)
    lower, upper = limits(base_item.item_id)
    if delta > 0 and current > upper - delta:
        return set_count(base_item, upper)
    if delta < 0 and current < lower - delta:
        return set_count(base_item, lower)
    return set_count(base_item, current + delta)


def deduct(base_item, amount):
    """按完整价格扣除；负数配置边界只约束 GM 增减，不缩减正常消耗。"""
    if amount < 0:
        raise ValueError("Item cost must not be negative")
    current = quantity(base_item.num, item_id=base_item.item_id)
    if current < amount:
        return False
    set_count(base_item, current - amount)
    return True


def normalize(detail):
    """规范库存及附带的堆叠物品；实例装备、角色、ID 和未知字段原样保留。"""
    changed = False
    for item in (detail.main_item, *detail.extras, *detail.transformed_item):
        if item.WhichOneof("item") == "base_item":
            previous = item.base_item.num
            changed = set_count(item.base_item, previous) != previous or changed
    return changed


def normalize_blob(blob):
    detail = ItemDetail.FromString(blob)
    return detail.SerializeToString() if normalize(detail) else blob


def base_item(item_id, amount):
    """构造已应用数量范围的展示物品，不改变库存。"""
    return BaseItem(item_id=item_id, num=quantity(amount, item_id=item_id))


def display_item(detail, amount):
    """返回本次获得量的副本，库存总量和实例字段不受影响。"""
    result = ItemDetail()
    result.CopyFrom(detail)
    if result.main_item.WhichOneof("item") == "base_item":
        set_count(result.main_item.base_item, amount)
    return result


def scale_reward(detail, numerator, denominator):
    """奖励倍率的数量计算集中处理，返回可直接回包或发放的副本。"""
    if detail.main_item.WhichOneof("item") != "base_item":
        return display_item(detail, 0)
    return display_item(detail, max(0, detail.main_item.base_item.num * numerator // denominator))


def project_total(detail, available, occupied):
    """家具拥有总量的展示投影，不修改持久库存。"""
    return display_item(detail, available + occupied)


def initialize_items(player_id, counts):
    """新建存档的物品快照；普通收支使用 grant/consume，不覆盖已有余额。"""
    db.set_item_details(player_id, (
        (item_id, pb_create.make_item(item_id, count, player_id).SerializeToString())
        for item_id, count in counts.items()
    ))


def _stack_detail(player_id, item_id, detail=None):
    if detail is None:
        blob = db.get_item_detail(player_id, item_id)
        detail = ItemDetail.FromString(blob) if blob else pb_create.make_item(item_id, 0, player_id)
    if not isinstance(detail, ItemDetail) or detail.main_item.WhichOneof("item") != "base_item":
        raise ValueError(f"Item {item_id} is not stackable")
    return detail


def add(player_id, item_id, delta, *, detail=None):
    """堆叠增减，返回已保存的余额详情；数量边界从配置统一读取。"""
    return _add(player_id, item_id, delta, detail=detail)


def _add(player_id, item_id, delta, *, detail=None, maximum=None):
    """在玩家锁内读取、增减并保存一个堆叠；可传入已读出的详情避免重复查询。"""
    with db.player_scope(player_id):
        detail = _stack_detail(player_id, item_id, detail)
        previous = detail.main_item.base_item.num
        change_count(detail.main_item.base_item, delta)
        if maximum is not None and delta > 0:
            set_count(detail.main_item.base_item, max(previous, min(maximum, detail.main_item.base_item.num)))
        db.set_item_detail(player_id, detail.SerializeToString(), item_id)
        return detail


def add_many(player_id, entries):
    """批量 [(物品模板详情, 增量)]，统一读改写并返回各项余额，保留批量查询。"""
    with db.player_scope(player_id):
        entries = list(entries)
        inventory = db.get_stack_items(player_id, (item.main_item.item_id for item, delta in entries))
        results, records = [], []
        for template, delta in entries:
            item_id = template.main_item.item_id
            blob = inventory.get(item_id)
            detail = ItemDetail.FromString(blob) if blob else display_item(template, 0)
            detail = _stack_detail(player_id, item_id, detail)
            change_count(detail.main_item.base_item, delta)
            blob = detail.SerializeToString()
            inventory[item_id] = blob
            records.append((item_id, blob))
            results.append(detail)
        db.set_item_details(player_id, records)
        return results


def recover_stack(player_id, item_id, amount, *, initial=False, create=False):
    """恢复指定点数并返回 (余额详情, 是否变化)；已有超额余额不降低。"""
    with db.player_scope(player_id):
        maximum = resource_cap(player_id, item_id)
        minimum = Config.GAME_COIN_INITIAL if initial and item_id == Config.GAME_COIN_ITEM_ID else 0
        blob = db.get_item_detail(player_id, item_id)
        if not blob and not create:
            return None, False
        if blob and not create and ItemDetail.FromString(blob).main_item.WhichOneof("item") != "base_item":
            return None, False
        detail = _stack_detail(player_id, item_id, ItemDetail.FromString(blob) if blob else None)
        previous = detail.main_item.base_item.num
        current = max(minimum, previous)
        count = current if current >= maximum else min(maximum, current + max(0, amount))
        set_count(detail.main_item.base_item, count)
        changed = previous != detail.main_item.base_item.num
        if changed or not blob:
            detail.main_item.is_new = False
            db.set_item_detail(player_id, detail.SerializeToString(), item_id)
        return detail, changed


def ensure_counts(player_id, expected):
    """恢复缺失的能力堆叠下限，保留已有超量；返回实际发生变化的详情。"""
    changed = []
    with db.player_scope(player_id):
        inventory = db.get_stack_items(player_id, expected)
        records = []
        for item_id, count in expected.items():
            blob = inventory.get(item_id)
            detail = _stack_detail(player_id, item_id, ItemDetail.FromString(blob) if blob else None)
            target = quantity(count, item_id=item_id)
            if detail.main_item.base_item.num < target:
                set_count(detail.main_item.base_item, target)
                records.append((item_id, detail.SerializeToString()))
                changed.append(detail)
        db.set_item_details(player_id, records)
    return changed


def take(player_id, item_id, amount):
    """足额扣除单项，返回余额详情；不足返回 None，不产生写入。"""
    if amount <= 0:
        raise ValueError("Item cost must be positive")
    details = consume(player_id, [(item_id, amount)])
    return details[0] if details else None


def take_up_to(player_id, item_id, amount):
    """最多扣除请求数量，返回 (实际消耗量, 余额详情)。"""
    with db.player_scope(player_id):
        detail = _stack_detail(player_id, item_id)
        spent = min(max(0, detail.main_item.base_item.num), max(0, amount))
        deduct(detail.main_item.base_item, spent)
        detail.main_item.is_new = False
        db.set_item_detail(player_id, detail.SerializeToString(), item_id)
        return spent, detail


def consume(player_id, costs, *, substitute=None):
    """合并同类价格并原子扣费；不足返回 None，成功返回余额详情列表。

    substitute=(原币种, 替代币种) 时按 1:1 补差。价格不可裁剪到数量上限，
    以免超大价格或同物品多条价格被折价。
    """
    merged = {}
    for item_id, amount in costs:
        if item_id and amount > 0:
            merged[item_id] = merged.get(item_id, 0) + amount
    with db.player_scope(player_id):
        if substitute is not None and substitute[0] in merged:
            original, replacement = substitute
            available = min(merged[original], max(0, get_num(player_id, original)))
            shortfall = merged[original] - available
            merged[original] = available
            if shortfall:
                merged[replacement] = merged.get(replacement, 0) + shortfall
        details = []
        for item_id, amount in merged.items():
            if not amount:
                continue
            blob = db.get_item_detail(player_id, item_id)
            if not blob:
                return None
            detail = ItemDetail.FromString(blob)
            if (detail.main_item.WhichOneof("item") != "base_item"
                    or detail.main_item.base_item.num < amount):
                return None
            details.append((item_id, amount, detail))
        for item_id, amount, detail in details:
            deduct(detail.main_item.base_item, amount)
            detail.main_item.is_new = False
            db.set_item_detail(player_id, detail.SerializeToString(), item_id)
        return [detail for item_id, amount, detail in details]


def add_player_exp(player_id, amount):
    """经验道具结算升级，满级后的累计经验也服从物品边界。"""
    with db.player_scope(player_id):
        row = db.db.execute("SELECT level,exp FROM players WHERE player_id=?", (player_id,)).fetchone()
        level, exp = (row[0], experience(row[1])) if row else (1, 0)
        exp += experience(amount)
        levels = {row["i_d"]: row.get("need_exp", 0) for row in table_rows("Level", "player_level")}
        while level < len(levels) and exp >= levels.get(level, float("inf")):
            exp -= levels[level]
            level += 1
        exp = experience(exp)
        db.db.execute("UPDATE players SET level=?,exp=? WHERE player_id=?", (level, exp, player_id))
        return level, exp


def player_lock(player_id):
    """共用顶层数据库管理的玩家写锁，可在完整处理器内重入。"""
    return db.player_scope(player_id)


def _load(player_id, item_id):
    """锁内使用: 读出或构造 ItemDetail(带资源缺失兜底)"""
    detail = ItemDetail()
    raw = db.get_item_detail(player_id, item_id)
    if raw:
        detail.ParseFromString(raw)
    else:
        pb_create.make_item(item_id, 0, player_id, detail)
        if detail.main_item.WhichOneof("item") is None:
            detail.main_item.item_id = item_id
            detail.main_item.base_item.item_id = item_id
    mark_new_item(player_id, detail)
    return detail


def get_num(player_id, item_id):
    """当前持有数量"""
    if item_id in (Config.VITALITY_ITEM_ID, Config.ENERGY_ITEM_ID):
        stamina.sync_player(player_id)
    blob = db.get_item_detail(player_id, item_id)
    if not blob:
        return 0
    detail = ItemDetail.FromString(blob)
    return detail.main_item.base_item.num if detail.main_item.WhichOneof("item") == "base_item" else 0


def grant_character(player_id, char_id, item, pack_notice=None, repeat_num=1) -> bool:
    """获得角色: 未拥有则入库并填入 item(角色分支), 返回 False;
    已拥有则按 Character.repeat_item_i_d 发 repeat_num 份碎片填入 item，返回 True。"""
    with db.player_scope(player_id):
        return _grant_character(player_id, char_id, item, pack_notice, repeat_num)


def _grant_character(player_id, char_id, item, pack_notice, repeat_num):
    _mark_got(player_id, char_id)
    owned = False
    for blob in db.get_characters(player_id):
        c = Character()
        c.ParseFromString(blob)
        if c.character_id == char_id:
            owned = True
            break

    if not owned:
        known_items = set(db.get_claimed(player_id, "got_ids"))
        item.main_item.item_id = char_id
        item.main_item.item_tag = EBagItemTag.EBagItemTag_Card
        db.add_character(player_id, char_id, item.main_item.character)
        item.main_item.is_new = True
        if pack_notice is not None:
            _append_character_default_items(
                player_id, item.main_item.character, pack_notice, known_items
            )
        return False

    # 重复角色 → 碎片(Character.repeat_item_i_d), 缺配置回退金币101
    repeat = 0
    for e in res["Character"]["character"]["datas"]:
        if e.get("i_d") == char_id:
            repeat = int(e.get("repeat_item_i_d", 0) or 0)
            break
    item.CopyFrom(grant_single_item(player_id, repeat or 101, repeat_num))
    return True


_item_tags = None


def _tag_of(item_id):
    global _item_tags
    if _item_tags is None:
        _item_tags = {
            e.get("i_d"): e.get("new_bag_item_tag")
            for e in res.get("Item", {}).get("item", {}).get("datas", ())
        }
    return _item_tags.get(item_id)


_character_ids = None

_player_unlock_item_ids = None


def _unlock_item_ids():
    """PlayerUnlock 中作为背包道具发放的 id。"""
    global _player_unlock_item_ids
    if _player_unlock_item_ids is None:
        rows = res["PlayerUnlock"]["player_unlock"]["datas"]
        _player_unlock_item_ids = {
            row["item_i_d"]
            for row in rows
            if isinstance(row, dict) and row.get("item_i_d")
        }
    return _player_unlock_item_ids


def unlock_functions(player_id, item_ids, session=None):
    """按 PlayerUnlock 道具持久化功能；仅新增功能发送通知，且先于背包同步。"""
    function_ids = [iid for iid in item_ids if iid in _unlock_item_ids()]
    if not function_ids:
        return []
    with db.player_scope(player_id):
        new_ids = db.add_unlock_functions(player_id, function_ids)
        if session is not None:
            for function_id in new_ids:
                notice = PlayerUnlockFunctionNotice(status=StatusCode.StatusCode_OK)
                notice.unlock_functions.append(function_id)
                session.send(MsgId.PlayerUnlockFunctionNotice, notice, 0)
        return new_ids


def _is_character_item(item_id) -> bool:
    """角色 id 判定(Character.character 表存在该行): 官方对角色类奖励
    (如签到第7天 401001)下发完整 character 块, 不能按普通物品叠加。"""
    global _character_ids
    if _character_ids is None:
        _character_ids = {
            e.get("i_d")
            for e in res.get("Character", {}).get("character", {}).get("datas", ())
        }
    return _tag_of(item_id) == Config.ITEM_MGR_CARD_TAG and item_id in _character_ids


def _is_instance(detail: ItemDetail) -> bool:
    which = detail.main_item.WhichOneof("item")
    if not which:
        return False
    sub = getattr(detail.main_item, which)
    return hasattr(sub, "instance_id") and bool(sub.instance_id)


def _mark_got(player_id, item_id):
    """历史获得登记(ns=got_ids): 官方收藏界面为"曾获得过"(消耗后仍计),
    背包推导会随消耗丢失。insert-or-ignore 幂等, 天然并发安全。"""
    if not item_id:
        return False
    return db.try_claim(player_id, "got_ids", str(item_id))


def mark_new_item(player_id, detail):
    """按物品模板的历史获得记录标记本次首获，不按库存余量或实例号判断。"""
    detail.main_item.is_new = _mark_got(player_id, detail.main_item.item_id)


def _append_character_default_items(player_id, character, pack_notice, known_items):
    """把新角色创建时同时生成的默认装备/时装同步到 PackNotice。"""
    entries = []

    def _add_entry(item_id=None, instance_id=None):
        if not item_id and not instance_id:
            return
        entry = (item_id, instance_id)
        if entry not in entries:
            entries.append(entry)

    equipment = character.equipment_presets[0] if character.equipment_presets else None
    if equipment is not None:
        _add_entry(instance_id=equipment.weapon)
        for armor in equipment.armors:
            _add_entry(instance_id=armor.armor_id)
        for poster in equipment.posters:
            _add_entry(instance_id=poster.poster_id)

    outfit = character.outfit_presets[0] if character.outfit_presets else None
    if outfit is not None:
        for item_id in (
            outfit.clothes,
            outfit.ornament,
            outfit.hat,
            outfit.hair,
            outfit.pend_top,
            outfit.pend_chest,
            outfit.pend_pelvis,
            outfit.pend_up_face,
            outfit.pend_down_face,
            outfit.pend_left_hand,
            outfit.pend_right_hand,
            outfit.pend_left_foot,
            outfit.pend_right_foot,
        ):
            _add_entry(item_id=item_id)

    for item_id, instance_id in entries:
        blob = (
            db.get_item_detail(player_id, item_id)
            if item_id
            else db.get_item_detail(player_id, None, instance_id)
        )
        if not blob:
            continue
        detail = ItemDetail()
        detail.ParseFromString(blob)
        key = str(detail.main_item.item_id)
        detail.main_item.is_new = key not in known_items
        known_items.add(key)
        pack_notice.items.add().CopyFrom(detail)


def _unlock_outfit_schemes(detail, count):
    """每件重复时装解锁一个染色槽，保留已有方案并遵守槽位上限。"""
    schemes = detail.main_item.outfit.dye_schemes
    for scheme in schemes[:Config.MAX_DYE_SCHEME_NUM]:
        if count <= 0:
            return
        if not scheme.is_un_lock:
            scheme.is_un_lock = True
            count -= 1
    for _ in range(min(count, max(0, Config.MAX_DYE_SCHEME_NUM - len(schemes)))):
        schemes.add(scheme_index=len(schemes), is_un_lock=True)


def _upgrade_inscription(detail, count):
    """每件重复铭文提升一级，保留武器绑定并遵守该铭文的配置上限。"""
    if count <= 0:
        return
    config = next((row for row in table_rows("Inscription", "inscription")
                   if isinstance(row, dict)
                   and row.get("item_i_d") == detail.main_item.item_id), None)
    groups = config.get("inscription_group_info") if config is not None else None
    if not isinstance(groups, (list, tuple)):
        return
    levels = [int(group["level"]) for group in groups
              if isinstance(group, dict) and isinstance(group.get("level"), (int, str))]
    if not levels:
        return
    limit = max(levels)
    inscription = detail.main_item.inscription
    if inscription.level < limit:
        inscription.level = min(limit, max(1, inscription.level) + count)


def grant_single_item(player_id, item_id, num=1, pack_notice=None, rsp_items=None, *, equipment_level=None, session=None):
    """礼包/商店等奖励的安全发放入口:
    可堆叠物品合并入背包；重复铭文升级；实例类新分配 instance_id 单独落库。"""
    with db.player_scope(player_id):
        return _grant_single_item(player_id, item_id, num, pack_notice, rsp_items, equipment_level, session, None)


def grant_resource(player_id, item_id, amount, *, session=None):
    """购买体力、精力或游戏币；内部读取持有上限，返回已保存余额。"""
    with db.player_scope(player_id):
        return _grant_single_item(player_id, item_id, amount, None, None, None, session,
                                  resource_cap(player_id, item_id))


def _grant_single_item(player_id, item_id, num, pack_notice, rsp_items, equipment_level, session, maximum):
    detail = ItemDetail()
    with player_lock(player_id):
        if item_id in (Config.VITALITY_ITEM_ID, Config.ENERGY_ITEM_ID):
            if pack_notice is None:
                stamina.sync_player(player_id)
            else:
                stamina.recover(player_id, pack_notice=pack_notice)
        raw = db.get_item_detail(player_id, item_id)
        if raw:
            detail.ParseFromString(raw)
        gained_new = _mark_got(player_id, item_id)
        if raw and not _is_instance(detail):
            detail.main_item.is_new = gained_new
            # 可堆叠: 数量合并
            if detail.main_item.WhichOneof("item") == "base_item":
                detail = _add(player_id, item_id, num, detail=detail, maximum=maximum)
            else:
                if detail.main_item.WhichOneof("item") == "outfit":
                    _unlock_outfit_schemes(detail, num)
                elif detail.main_item.WhichOneof("item") == "inscription":
                    _upgrade_inscription(detail, num)
                db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)
        else:
            pb_create.make_item(item_id, num, player_id, detail, equipment_level=equipment_level)
            detail.main_item.is_new = gained_new
            which = detail.main_item.WhichOneof("item")
            if which == "base_item":
                set_count(detail.main_item.base_item, 0)
                detail = _add(player_id, item_id, num, detail=detail, maximum=maximum)
            if which == "outfit":
                # 首件已包含默认槽位，同批多件中的其余件按重复获取处理。
                _unlock_outfit_schemes(detail, num - 1)
            elif which == "inscription":
                _upgrade_inscription(detail, num - 1)
            if which and _is_instance(detail):
                db.set_item_detail(
                    player_id,
                    detail.SerializeToString(),
                    None,
                    getattr(detail.main_item, which).instance_id,
                )
            elif which != "base_item":
                db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)

    if rsp_items is not None or pack_notice is not None:
        if rsp_items is not None:
            show = ItemDetail()
            show.CopyFrom(detail)
            if detail.main_item.WhichOneof("item") == "base_item":
                set_count(show.main_item.base_item, num)
            show.main_item.is_new = gained_new
            rsp_items.add().CopyFrom(show)
        if pack_notice is not None:
            total = ItemDetail()
            total.CopyFrom(detail)
            total.main_item.is_new = gained_new
            pack_notice.items.add().CopyFrom(total)
    if detail.main_item.item_tag == EBagItemTag.EBagItemTag_PlayerExp:
        _add_player_exp(player_id, num, session)
    if _tag_of(item_id) == EBagItemTag.EBagItemTag_Expression:
        chat_expression.notify_granted(player_id, [item_id])
    if num > 0 and _tag_of(item_id) == EBagItemTag.EBagItemTag_UnlockAbilityItem:
        player_ability.unlock_items(player_id, [item_id])
    if num > 0:
        action_unlock.notify_granted(player_id, [item_id])
        player_effects.items_changed(player_id, [item_id])
    return detail


def _add_player_exp(player_id, amount, session=None):
    """锁内结算玩家经验；离线照常升级，在线仅向本人同步等级和级内经验。"""
    if amount <= 0:
        return
    level, exp = add_player_exp(player_id, amount)
    if session is None:
        session = next((target for target in scene_data.get_session()
                        if target.player_id == player_id and not getattr(target, "remote", False)), None)
    if session is None or session.player_id != player_id or getattr(session, "remote", False):
        return
    notice = PlayerLevelExpNotice(status=StatusCode.StatusCode_OK, level=level, exp=exp)
    session.send(MsgId.PlayerLevelExpNotice, notice, 0)
    achieve_track.report(session, "player_level", level=level)


_character_ids = None


def grant_items(
    player_id,
    reward_list,
    rsp_items=None,
    pack_notice=None,
    session=None,
    unlock_function_ids=None,
):
    """发放 [(item_id, num), ...]。

    rsp_items:    Rsp 中的 repeated ItemDetail, 每条填 num=本次获得数量(展示用)
    pack_notice:  PackNotice, items 填叠加后的背包总量(同步背包用);
                  传 None 且给了 session 时自动构造并 session.send(PackNotice)
    session:      推送库存、经验及解锁通知，并报告成就事件；不影响经验落库
    unlock_function_ids: None 表示按 reward_list 中的 PlayerUnlock 道具自动
                         开启功能；传入序列时只开启该序列(用于初始教程
                         奖励中同时存在“道具已发放但功能不新增”的条目)
    返回 [叠加后的 ItemDetail, ...]
    """
    with db.player_scope(player_id):
        return _grant_items(player_id, reward_list, rsp_items, pack_notice,
                            session, unlock_function_ids)


def _grant_items(player_id, reward_list, rsp_items, pack_notice, session, unlock_function_ids):
    totals = []
    if not reward_list:
        return totals
    unlock_order = None
    if unlock_function_ids is None:
        unlock_candidates = _unlock_item_ids()
    else:
        unlock_order = tuple(dict.fromkeys(unlock_function_ids))
        unlock_candidates = set(unlock_order)
    unlock_ids = []
    auto_notice = None
    if pack_notice is None and session is not None:
        auto_notice = PackNotice()
        auto_notice.status = StatusCode.StatusCode_OK
        pack_notice = auto_notice
    # 角色走角色表，实例分配 instance_id；嵌套发放共用可重入玩家锁。
    stackables = []
    for item_id, num in reward_list:
        if not item_id or num <= 0:
            continue
        if item_id in unlock_candidates and item_id not in unlock_ids:
            unlock_ids.append(item_id)
        if _is_character_item(item_id):
            det = ItemDetail()
            grant_character(
                player_id,
                item_id,
                det,
                pack_notice=pack_notice,
            )
            totals.append(det)
            if rsp_items is not None:
                gain = ItemDetail()
                gain.CopyFrom(det)
                rsp_items.add().CopyFrom(gain)
            if pack_notice is not None:
                pack_notice.items.add().CopyFrom(det)
            continue
        if _tag_of(item_id) in (EBagItemTag.EBagItemTag_Fashion, EBagItemTag.EBagItemTag_Inscription):
            totals.append(
                grant_single_item(
                    player_id, item_id, num,
                    pack_notice=pack_notice, rsp_items=rsp_items,
                )
            )
            continue
        if _tag_of(item_id) in Config.ITEM_MGR_INSTANCE_TAGS:
            for _ in range(num):
                totals.append(
                    grant_single_item(
                        player_id,
                        item_id,
                        1,
                        pack_notice=pack_notice,
                        rsp_items=rsp_items,
                    )
                )
            continue
        stackables.append((item_id, num))
    exp_gain = 0
    with player_lock(player_id):
        if any(item_id in (Config.VITALITY_ITEM_ID, Config.ENERGY_ITEM_ID)
               for item_id, num in stackables):
            if pack_notice is None:
                stamina.sync_player(player_id)
            else:
                stamina.recover(player_id, pack_notice=pack_notice)
        for item_id, num in stackables:
            detail = _load(player_id, item_id)
            if detail.main_item.item_tag == EBagItemTag.EBagItemTag_PlayerExp:
                exp_gain += num
            gained_new = detail.main_item.is_new
            if detail.main_item.WhichOneof("item") == "base_item":
                detail = add(player_id, item_id, num, detail=detail)
            else:
                db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)
            totals.append(detail)
            if rsp_items is not None:
                gain = ItemDetail()
                gain.CopyFrom(detail)
                if gain.main_item.WhichOneof("item") == "base_item":
                    set_count(gain.main_item.base_item, num)
                gain.main_item.is_new = gained_new
                rsp_items.add().CopyFrom(gain)
            if pack_notice is not None:
                pack_notice.items.add().CopyFrom(detail)
    _add_player_exp(player_id, exp_gain, session)
    # 物品先落库再推进任务；即时奖励可重入同一玩家锁，完整操作保持串行。
    if session is not None:
        for item_id, num in reward_list:
            achieve_track.report(session, "gain_item", match=item_id, amount=num)
    if unlock_order is not None:
        unlock_ids = [
            function_id for function_id in unlock_order if function_id in unlock_ids
        ]
    unlock_functions(player_id, unlock_ids, session)
    if auto_notice is not None and auto_notice.items:
        session.send(MsgId.PackNotice, auto_notice, 0)
    expressions = [
        item_id for item_id, num in reward_list
        if num > 0 and _tag_of(item_id) == EBagItemTag.EBagItemTag_Expression
    ]
    if expressions:
        chat_expression.notify_granted(player_id, expressions, session)
    ability_items = [item_id for item_id, num in reward_list
                     if num > 0 and _tag_of(item_id) == EBagItemTag.EBagItemTag_UnlockAbilityItem]
    if ability_items:
        player_ability.unlock_items(player_id, ability_items, session)
    action_unlock.notify_granted(
        player_id, (item_id for item_id, num in reward_list if num > 0), session,
    )
    player_effects.items_changed(player_id, (iid for iid, num in reward_list if num > 0), session)
    return totals


def needs_temp_pack(detail):
    """世界掉落的装备实例和材料占临时背包；货币、衣装等直接到账。"""
    return (
        _is_instance(detail)
        or detail.main_item.item_tag == EBagItemTag.EBagItemTag_Material
    )


def pickup_rewards(session, items, rsp_items, pack_notice, to_inventory=False):
    """保留掉落实例与属性，统一拾取同步；扫荡可直接入仓库。"""
    for source in items:
        item = ItemDetail()
        item.CopyFrom(source)
        item.pack_type = ItemDetail.PackType.PackType_Inventory
        instance_id = 0
        if _is_instance(item):
            mark_new_item(session.player_id, item)
            which = item.main_item.WhichOneof("item")
            instance_id = getattr(item.main_item, which).instance_id
            db.set_item_detail(
                session.player_id, item.SerializeToString(), None, instance_id
            )
            achieve_track.report(session, "gain_item", match=item.main_item.item_id)
        else:
            count = (
                item.main_item.base_item.num
                if item.main_item.WhichOneof("item") == "base_item"
                else 1
            )
            if to_inventory or not needs_temp_pack(item):
                grant_items(
                    session.player_id,
                    [(item.main_item.item_id, count)],
                    rsp_items=rsp_items,
                    pack_notice=pack_notice,
                    session=session,
                )
                continue
            # 材料先存实际库存，客户端本次只显示临时包中的获得量。
            totals = grant_items(
                session.player_id,
                [(item.main_item.item_id, count)],
                pack_notice=PackNotice(),
                session=session,
            )
            item.main_item.is_new = totals[0].main_item.is_new
        if to_inventory:
            rsp_items.add().CopyFrom(item)
            pack_notice.items.add().CopyFrom(item)
            continue
        item.pack_type = ItemDetail.PackType.PackType_TempPack
        item.main_item.temp_pack_index = len(session.temp_pack) + 1
        rsp_items.add().CopyFrom(item)
        pack_notice.items.add().CopyFrom(item)
        # 首获提示只属于本次拾取；排序、入库等临时包回放不再提示。
        item.main_item.is_new = False
        session.temp_pack.append((instance_id, item.SerializeToString()))


def consume_items(player_id, cost_list, pack_notice=None, session=None):
    """扣除 [(item_id, num), ...]: 先整体校验后统一落库(要么全扣要么不扣)。

    同种物品多条会先合并。足够则扣除并返回 True(pack_notice 填扣除后总量);
    星石不足时按1:1用菱石补差；任一不足返回 False 且不产生任何扣除。
    """
    with db.player_scope(player_id):
        return _consume_items(player_id, cost_list, pack_notice, session)


def _consume_items(player_id, cost_list, pack_notice, session):
    with player_lock(player_id):
        if any(item_id in (Config.VITALITY_ITEM_ID, Config.ENERGY_ITEM_ID) and num > 0
               for item_id, num in cost_list):
            # 恢复独立同步，后续余额校验失败时调用方可能不会发送 pack_notice。
            stamina.sync_player(player_id)
        details = consume(
            player_id, cost_list,
            substitute=(Config.STAR_STONE_ITEM_ID, Config.DIAMOND_ITEM_ID),
        )
        if details is None:
            return False
        if pack_notice is not None:
            for detail in details:
                pack_notice.items.add().CopyFrom(detail)
    player_effects.items_changed(player_id, (detail.main_item.item_id for detail in details), session)
    if session is not None:
        for item_id, num in cost_list:
            if item_id == 101 and num > 0:
                achieve_track.report(session, "spend_coin", amount=num)
    return True
