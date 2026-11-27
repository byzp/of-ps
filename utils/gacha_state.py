"""普通、角色 UP、映像 UP 分组保底；金映像与金角色使用相同基础概率。"""

import pickle
import random
import threading
from functools import lru_cache

from config import Config
from proto.net_pb2 import EBagItemTag
from utils import db
from utils.equipment_pool import random_equipment_ids
from utils.res_loader import find_row, table_rows

_locks = {}


def player_lock(player_id):
    """串行处理同一玩家的抽取和旧保底拆分。"""
    return _locks.setdefault(player_id, threading.RLock())


@lru_cache(maxsize=1)
def item_rows():
    result = {}
    for row in table_rows("Item", "item"):
        if not isinstance(row, dict) or not isinstance(row.get("i_d"), (int, str)):
            continue
        tag, quality = row.get("new_bag_item_tag", 0), row.get("quality", 0)
        if not isinstance(tag, (int, str)) or not isinstance(quality, (int, str)):
            continue
        item_id = int(row["i_d"])
        result[item_id] = dict(row, i_d=item_id, new_bag_item_tag=int(tag), quality=int(quality))
    return result


def info_rows():
    result = {}
    for row in table_rows("Gacha", "info"):
        if not isinstance(row, dict) or not isinstance(row.get("i_d"), (int, str)):
            continue
        kind = row.get("new_u_i_gacha_type", 0)
        if not isinstance(kind, (int, str)):
            continue
        result[int(row["i_d"])] = dict(row, new_u_i_gacha_type=int(kind))
    return result


def counter_id(gacha_id, info=None):
    """同类卡池共享计数：普通 0、角色 UP 3000、映像 UP 5000、服装独立。"""
    if not isinstance(info, dict) or not info:
        info = info_rows().get(gacha_id, {})
    kind = info.get("new_u_i_gacha_type", 0)
    if kind in (3, 6, 10):
        return 3000
    if kind == 4:
        return 5000
    return gacha_id if kind == 5 else 0


def _primary_tag(info):
    pool_id = info.get("big_guarantee_pool_i_d")
    pool = (
        find_row("Gacha", "reward_pool", int(pool_id))
        if isinstance(pool_id, (int, str)) and pool_id else None
    )
    entries = pool.get("items") if pool else None
    if isinstance(entries, (list, tuple)) and entries:
        first = entries[0]
        item_id = first.get("item_i_d") if isinstance(first, dict) else None
        item = item_rows().get(int(item_id)) if isinstance(item_id, (int, str)) else None
        if item:
            return item.get("new_bag_item_tag")
    return EBagItemTag.EBagItemTag_Card


def ensure_pity_groups(player_id):
    """首次使用时按抽取记录拆分旧全池计数；没有记录则保留已有计数。"""
    with player_lock(player_id):
        if db.get_kv(player_id, "gacha_state", "pity_groups", 0):
            return
        history = db.get_gacha_history(player_id)
        if history:
            infos = info_rows()
            counts = {key: [0, 0] for key in (0, 3000, 5000)}
            for gacha_id, item_id in history:
                info = infos.get(gacha_id)
                if not info or info.get("new_u_i_gacha_type") == 5:
                    continue
                key = counter_id(gacha_id, info)
                five, four = counts[key]
                five, four = five + 1, four + 1
                meta = item_rows().get(item_id, {})
                tag, quality = meta.get("new_bag_item_tag"), meta.get("quality", 0)
                if quality == 4 and tag == _primary_tag(info):
                    five, four = 0, 0
                elif tag == EBagItemTag.EBagItemTag_Card and quality >= 3:
                    four = 0
                counts[key] = [five, four]
            for key, (five, four) in counts.items():
                db.set_gacha_guarantee(player_id, key, five)
                db.set_kv(player_id, "gacha_guarantee_four", str(key), four)
        db.set_kv(player_id, "gacha_state", "pity_groups", 1)


def extra_rewards(item_id, duplicate, star=0):
    """首次获得角色无附赠；重复角色/映像按品质发放附赠奖励。"""
    item = item_rows().get(item_id)
    if not item:
        return []
    tag = item.get("new_bag_item_tag")
    if tag == EBagItemTag.EBagItemTag_Card:
        if not duplicate:
            return []
        rewards = [(107, 500)]
        kind = "Character_"
        stars = find_row("Character", "character_star", item_id)
        levels = stars.get("star_info") if stars else None
        if isinstance(levels, (list, tuple)) and levels:
            max_star = max(
                (int(row.get("star", 0)) for row in levels
                 if isinstance(row, dict) and isinstance(row.get("star", 0), (int, str))),
                default=0,
            )
            if max_star and star >= max_star:
                kind = "Character_FullStar"
    elif tag == EBagItemTag.EBagItemTag_Poster:
        rewards = [(107, 50)]
        kind = "Poster_"
    else:
        return []
    if not duplicate:
        return rewards
    key = f"Gacha_{kind}Quality{item.get('quality', 0)}_Reward"
    values = next(
        (row.get("values") for row in table_rows("GlobalConfig", "config")
         if isinstance(row, dict) and row.get("key") == key),
        None,
    )
    if not isinstance(values, (list, tuple)):
        return rewards
    for value in values:
        if not isinstance(value, str):
            continue
        reward_id, count = value.split(":", 1)
        reward_id, count = int(reward_id), int(count)
        if reward_id and count > 0:
            rewards.append((reward_id, count))
    return rewards


def selection(player_id, gacha_id):
    """返回心愿物品和选择的子卡池；两种选择请求都参与实际抽取。"""
    raw = db.get_kv(player_id, "gacha_optional_up", str(gacha_id))
    optional = pickle.loads(raw) if isinstance(raw, (bytes, bytearray)) and raw else {}
    if not isinstance(optional, dict):
        optional = {}
    chosen = db.get_kv(player_id, "gacha_choose", str(gacha_id))
    if chosen is None:
        chosen = optional.get("pool_id", 0)
    item_id = optional.get("item_id", 0)
    if not isinstance(item_id, (int, str)):
        item_id = 0
    if not isinstance(chosen, (int, str)):
        chosen = 0
    return int(item_id), int(chosen)


def banner(player_id, gacha_id):
    """解析当前卡池的消耗、奖励和自选；配置缺失时返回 None。"""
    infos = info_rows()
    info = infos.get(gacha_id)
    if not info:
        return None
    optional, chosen = selection(player_id, gacha_id)
    draw_id = gacha_id
    choices = info.get("card_pool_range", ())
    if not isinstance(choices, (list, tuple)):
        return None
    if choices:
        if chosen not in choices:
            return None
        draw_id = chosen
    draw_info = infos.get(draw_id)
    pool_id = draw_info.get("method1_i_d", draw_id) if draw_info else draw_id
    if not isinstance(pool_id, (int, str)):
        return None
    pool_id = int(pool_id)
    pool = find_row("Gacha", "pool", pool_id)
    if not draw_info or not pool:
        return None
    links = pool.get("items")
    if not isinstance(links, (list, tuple)) or not links:
        return None
    allowed = {
        int(row["free_gacha_pool_i_d"]) for row in links
        if isinstance(row, dict) and isinstance(row.get("free_gacha_pool_i_d"), (int, str))
    }
    pools = {}
    for row in table_rows("Gacha", "reward_pool"):
        if not isinstance(row, dict) or not isinstance(row.get("i_d"), (int, str)):
            continue
        reward_pool_id = int(row["i_d"])
        if reward_pool_id not in allowed:
            continue
        entries = row.get("items")
        if not isinstance(entries, (list, tuple)):
            return None
        items = []
        for reward in entries:
            if not isinstance(reward, dict) or not isinstance(reward.get("item_i_d"), (int, str)):
                continue
            item_id = int(reward["item_i_d"])
            item = item_rows().get(item_id)
            if not item:
                continue
            if item.get("new_bag_item_tag") in (2, 3):
                if item_id not in random_equipment_ids():
                    continue
            items.append(item_id)
        if items:
            pools[reward_pool_id] = items
    fashion = draw_info.get("new_u_i_gacha_type") == 5
    big_pool = draw_info.get("big_guarantee_pool_i_d", 0)
    if not isinstance(big_pool, (int, str)):
        return None
    big_pool = int(big_pool)
    primary_tag = _primary_tag(draw_info)
    normal, golden_posters, golden_characters = [], [], []
    if fashion:
        if any(pool_id not in pools for pool_id in (40000, 40001, 40002, 40003, 40004)):
            return None
        if optional not in pools[40004]:
            optional = 0
    else:
        # 按真实物品类型/品质分支；所有金映像都不能混入普通映像分支。
        for item_id in dict.fromkeys(item for items in pools.values() for item in items):
            meta = item_rows()[item_id]
            tag, quality = meta.get("new_bag_item_tag"), meta.get("quality", 0)
            if tag == EBagItemTag.EBagItemTag_Poster:
                if quality == 4:
                    golden_posters.append(item_id)
                elif quality == 3:
                    normal.append(item_id)
            elif tag == EBagItemTag.EBagItemTag_Card and quality == 4:
                golden_characters.append(item_id)
        if (
            not normal or not golden_posters or not golden_characters
            or not pools.get(300) or not pools.get(big_pool)
            or primary_tag not in (EBagItemTag.EBagItemTag_Card, EBagItemTag.EBagItemTag_Poster)
        ):
            return None
    return {
        "info": info,
        "pools": pools,
        "big_pool": big_pool,
        "normal": normal,
        "golden_posters": golden_posters,
        "golden_characters": golden_characters,
        "primary_tag": primary_tag,
        "counter_id": counter_id(gacha_id, info),
        "fashion": fashion,
        "optional": optional,
    }


def remaining(player_id, gacha_id, info):
    """列表、抽取和自选响应读取同一分组的持久化保底。"""
    ensure_pity_groups(player_id)
    key = counter_id(gacha_id, info)
    return max(
        0,
        Config.GACHA_FIVE_STAR_PITY - db.get_gacha_guarantee(player_id, key),
    )


def fill_info(player_id, gacha_id, info, target):
    target.gacha_id = gacha_id
    target.gacha_times = db.get_total_gacha_num(player_id, gacha_id)
    target.guarantee = remaining(player_id, gacha_id, info)
    target.optional_up_item, target.choose_pool_id = selection(player_id, gacha_id)


def draw_item(player_id, gacha_id, current, fixed_item=0):
    """抽取并保存一次保底进度；由调用方先完成配置与消耗检查。"""
    ensure_pity_groups(player_id)
    key = current["counter_id"]
    five = db.get_gacha_guarantee(player_id, key) + 1
    four = int(db.get_kv(player_id, "gacha_guarantee_four", str(key), 0)) + 1
    pools = current["pools"]
    if current["fashion"]:
        optional = current["optional"]
        if optional and five >= Config.GACHA_FIVE_STAR_PITY:
            item_id = optional
        elif four >= Config.GACHA_FOUR_STAR_PITY:
            item_id = random.choice(pools[40004])
        else:
            # 桌面版本的扭蛋分池权重：服装、家具、金武器、紫武器、染剂。
            pool_id = random.choices(
                (40004, 40001, 40003, 40002, 40000), weights=(2, 50, 4, 35, 9)
            )[0]
            item_id = random.choice(pools[pool_id])
        if item_id in pools[40004]:
            four = 0
        if item_id == optional:
            five = 0
    else:
        big_items = pools[current["big_pool"]]
        if fixed_item:
            item_id = fixed_item
        elif five >= Config.GACHA_FIVE_STAR_PITY:
            item_id = random.choice(big_items)
        else:
            roll = random.random()
            if roll < Config.GACHA_FIVE_STAR_RATE:
                # 目标金角色/映像与其常驻候选各占一半；硬保底使用当前池。
                primary = (
                    current["golden_characters"]
                    if current["primary_tag"] == EBagItemTag.EBagItemTag_Card
                    else current["golden_posters"]
                )
                standard = [item for item in primary if item not in big_items]
                candidates = [big_items]
                if standard:
                    candidates.append(standard)
                item_id = random.choice(random.choice(candidates))
            elif (
                four >= Config.GACHA_FOUR_STAR_PITY
                or roll < Config.GACHA_FIVE_STAR_RATE + Config.GACHA_FOUR_STAR_RATE
            ):
                item_id = random.choice(pools[300])
            elif roll < 2 * Config.GACHA_FIVE_STAR_RATE + Config.GACHA_FOUR_STAR_RATE:
                secondary = (
                    current["golden_posters"]
                    if current["primary_tag"] == EBagItemTag.EBagItemTag_Card
                    else current["golden_characters"]
                )
                item_id = random.choice(secondary)
            else:
                item_id = random.choice(current["normal"])
        meta = item_rows()[item_id]
        if meta.get("quality") == 4 and meta.get("new_bag_item_tag") == current["primary_tag"]:
            five = 0
            four = 0
        elif meta.get("new_bag_item_tag") == EBagItemTag.EBagItemTag_Card and meta.get("quality", 0) >= 3:
            four = 0
    db.set_gacha_guarantee(player_id, key, five)
    db.set_kv(player_id, "gacha_guarantee_four", str(key), four)
    return item_id
