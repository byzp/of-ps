"""随机掉落只使用配置、名称和图标完整的正式装备。"""

from functools import lru_cache
import random

from config import Config
from utils import db
from utils.res_loader import res


@lru_cache(maxsize=1)
def random_equipment_ids():
    """返回可随机掉落的装备ID；UI.icon中的目录占位不代表有可用图标。"""
    weapons = {
        row["item_i_d"]
        for row in res["Weapon"]["weapon"]["datas"]
        if row.get("item_i_d") and row.get("new_weapon_system_type") in (1, 2, 3, 4, 5)
    }
    armors = {row["item_i_d"] for row in res["Armor"]["armor"]["datas"]}
    icons = {row["i_d"]: row for row in res["UI"]["icon"]["datas"]}
    texts = {
        row["i_d"]: row for row in res["String_Simplified"]["string_item_text"]["datas"]
    }
    eligible = set()
    for row in res["Item"]["item"]["datas"]:
        item_id = row["i_d"]
        tag = row.get("new_bag_item_tag")
        if tag == 2:
            if item_id not in weapons:
                continue
        elif tag == 3:
            if item_id not in armors:
                continue
        else:
            continue
        icon = icons.get(row.get("icon_i_d"))
        paths = icon.get("asset_full_name") if icon else None
        if not isinstance(paths, (list, tuple)) or not paths:
            continue
        if not all(
            isinstance(path, str)
            and path.strip()
            and not path.strip().endswith(("/", "\\"))
            for path in paths
        ):
            continue
        text = texts.get(row.get("text_i_d"))
        labels = text.get("text") if text else None
        if not isinstance(labels, (list, tuple)) or not labels:
            continue
        name = labels[0]
        if not isinstance(name, str) or not name.strip():
            continue
        if name.strip().casefold().startswith(("测试", "test")):
            continue
        eligible.add(item_id)
    return frozenset(eligible)


@lru_cache(maxsize=1)
def weapon_types():
    return {row["item_i_d"]: row.get("new_weapon_type", 0)
            for row in res["Weapon"]["weapon"]["datas"] if row.get("item_i_d")}


@lru_cache(maxsize=1)
def character_weapon_types():
    return {row["i_d"]: row.get("new_weapon_type", 0)
            for row in res["Character"]["character"]["datas"] if row.get("i_d")}


@lru_cache(maxsize=1)
def item_qualities():
    return {row["i_d"]: row.get("quality", 0)
            for row in res["Item"]["item"]["datas"] if isinstance(row, dict) and row.get("i_d")}


def active_team(player_id, session=None):
    dungeon = getattr(session, "dungeon", None)
    if dungeon and dungeon[0]:
        from proto.net_pb2 import DungeonData
        blob = db.get_dungeon(player_id, dungeon[0])
        if blob:
            data = DungeonData.FromString(blob)
            members = [cid for cid in (data.char1, data.char2, data.char3) if cid in character_weapon_types()]
            if members:
                return members
    player = getattr(session, "scene_player", None)
    if player is not None:
        members = [getattr(player.team, f"char{i}").char_id for i in (1, 2, 3)]
        if any(members):
            return members
    rows = db.get_players_info(player_id, "team")
    return rows[0] if rows and isinstance(rows[0], (list, tuple)) else ()


def choose_weapon(candidates, player_id, team=None):
    """40%先等概率选有效队员，再选其武器类型；菲和缺失类型回退随机。"""
    if random.random() < Config.TEAM_WEAPON_DROP_RATE:
        types = character_weapon_types()
        members = [cid for cid in (active_team(player_id) if team is None else team) if cid in types]
        if members:
            member = random.choice(members)
            if member != Config.UNIVERSAL_WEAPON_CHARACTER_ID and types[member]:
                matches = [iid for iid in candidates if weapon_types().get(iid) == types[member]]
                if matches:
                    return random.choice(matches)
    return random.choice(candidates)
