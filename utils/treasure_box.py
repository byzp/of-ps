# -*- coding: utf-8 -*-
"""宝箱索引解析与状态回放。"""

from config import Config
import time
import threading

from proto.net_pb2 import DungeonData, TreasureBoxData, TreasureBoxState_Open
from proto.net_pb2 import TreasureBoxLocType_DUNGEON
from proto.net_pb2 import TREASURE_BOX_TYPE_DYNAMIC

import utils.db as db
from utils.res_loader import find_row, res, table_rows

_box_locks = {}


def player_box_lock(player_id):
    """同一玩家开箱、领取、重置互斥，避免重复发奖和重复扣体力。"""
    return _box_locks.setdefault(player_id, threading.Lock())


def reset_dungeon_boxes(player_id, dungeon_id):
    """异变秘境仅刷新首领箱；特训本清空本轮箱及扣费标记。"""
    with player_box_lock(player_id):
        config = find_row("Dungeon", "dungeon", dungeon_id)
        if config and config.get("new_mission_type") == 5:
            db.db.run(_reset_mutation_boxes, player_id, dungeon_id)
        else:
            db.reset_dungeon_boxes(player_id, dungeon_id)


def _reset_mutation_boxes(player_id, dungeon_id):
    """保留普通箱、隐藏箱及未领取奖励，兼容旧存档的隐藏箱开启标记。"""
    reward_types = {
        row["i_d"]: row.get("new_treasure_box_reward_type")
        for row in table_rows("TreasureBox", "treasure_box")
        if isinstance(row, dict) and row.get("i_d")
    }
    asset = res.get("ScenesConfigAsset")
    dungeons = asset.get("Dungeons") if isinstance(asset, dict) else None
    if not isinstance(dungeons, (list, tuple)):
        return
    config = next((row for row in dungeons
                   if isinstance(row, dict) and row.get("ID") == dungeon_id), None)
    points = config.get("CollectionTreasureInfos") if config else None
    if not isinstance(points, (list, tuple)):
        return
    blob = db.get_dungeon(player_id, dungeon_id)
    secret_opened = bool(blob and DungeonData.FromString(blob).is_open_secret_box)
    reset_keys = []
    for pos, point in enumerate(points):
        if not isinstance(point, dict) or not point.get("ID"):
            continue
        index, box_id = point.get("Index", pos), point["ID"]
        key = f"dungeon:{dungeon_id}:{int(index)}"
        if reward_types.get(box_id) == 2:
            reset_keys.append(key)
        elif reward_types.get(box_id) == 4 and secret_opened and not load_record(player_id, key, box_id):
            # 旧版可能已清掉箱记录，但 DungeonData 仍记录曾开启隐藏箱。
            saved = TreasureBoxData(index=index, box_id=box_id, state=TreasureBoxState_Open)
            db.set_treasure_box(player_id, key, saved.SerializeToString())
    db.delete_treasure_boxes(player_id, reset_keys)
    db.clear_dungeon_chests(player_id, dungeon_id)


def first_clear_box(session, loc_type, box_id):
    """异变空间的首领箱，首通奖励按副本去重，普通材料每轮照常发。"""
    if loc_type != TreasureBoxLocType_DUNGEON:
        return False
    from utils.dungeon_reward import dungeon_config
    cfg = dungeon_config(session.dungeon[0])
    return bool(cfg and cfg.get("new_mission_type") == 5 and any(
        row.get("i_d") == box_id and row.get("new_treasure_box_reward_type") == 2
        for row in res["TreasureBox"]["treasure_box"]["datas"]
    ))


def first_clear_box_claimed(session):
    return str(session.dungeon[0]) in db.get_claimed(session.player_id, "dungeon_first_box")


def refresh_interval(box_id, is_dungeon=False):
    """Return configured interval, using the observed scene default if absent."""
    for row in res["TreasureBox"]["collection_treasure_box"]["datas"]:
        if row.get("i_d") != box_id:
            continue
        refresh_time = row.get("refresh_time")
        if not isinstance(refresh_time, (list, tuple)) or not refresh_time:
            return 0
        interval = int(refresh_time[0])
        return interval if interval > 0 else 0
    return 0 if is_dungeon else Config.DEFAULT_SCENE_REFRESH_INTERVAL


def expire_due_records(player_id, scene_id=0, dungeon_id=0, now=None):
    """删除目标场景中到期的静态刷新箱记录, 使其回到未开启状态。"""
    now = int(now if now is not None else time.time())
    expired = []
    for store_key, blob in db.get_scoped_treasure_boxes(player_id, scene_id, dungeon_id):
        saved = TreasureBoxData()
        saved.ParseFromString(blob)
        interval = refresh_interval(saved.box_id, is_dungeon=bool(dungeon_id))
        is_expired = interval > 0 and 0 < saved.next_refresh_time <= now
        if is_expired:
            expired.append(store_key)
    db.delete_treasure_boxes(player_id, expired)
    return bool(expired)


def static_store_key(session, index, loc_type=0):
    """返回静态宝箱的场景/副本隔离键。"""
    if loc_type == TreasureBoxLocType_DUNGEON:
        dungeon = getattr(session, "dungeon", None)
        dungeon_id = dungeon[0] if dungeon else 0
        return f"dungeon:{dungeon_id}:{int(index)}"
    return f"scene:{getattr(session, 'scene_id', 0)}:{int(index)}"


def load_record(player_id, store_key, box_id):
    """只读取当前场景/副本键下对应配置的宝箱状态。"""
    blob = db.get_treasure_box(player_id, store_key)
    if blob:
        saved = TreasureBoxData()
        saved.ParseFromString(blob)
        if saved.box_id != box_id:
            return None
    return blob


def resolve(session, box_type, index, loc_type=0):
    """解析失败返回 None(调用方回 TREASURE_BOX_NOT_EXIST)。
    loc_type=TreasureBoxLocType_DUNGEON 且 box_type=STATIC 时, 索引指向
    当前副本 Dungeons[ID].CollectionTreasureInfos(官方 EnterRsp 同源,
    pack0/1772958201 实锤副本箱可开)。"""

    if box_type == TREASURE_BOX_TYPE_DYNAMIC:
        v = db.get_dynamic_chest(session.player_id, int(index))
        if not v:
            return None
        return -int(index), int(v)
    if loc_type == TreasureBoxLocType_DUNGEON:
        cur = getattr(session, "dungeon", None)
        dungeon_id = cur[0] if cur else 0
        if not dungeon_id:
            return None
        for dg in res.get("ScenesConfigAsset", {}).get("Dungeons", ()) or ():
            if not isinstance(dg, dict) or dg.get("ID") != dungeon_id:
                continue
            for pos, c in enumerate(dg.get("CollectionTreasureInfos") or ()):
                if not isinstance(c, dict):
                    continue
                if c.get("Index", pos) == index and c.get("ID"):
                    return static_store_key(session, index, loc_type), c["ID"]
            return None
        return None
    scene_id = getattr(session, "scene_id", 0)
    for sc in res.get("ScenesConfigAsset", {}).get("Scenes", ()) or ():
        if not isinstance(sc, dict) or sc.get("ID") != scene_id:
            continue
        for pos, c in enumerate(sc.get("CollectionTreasureInfos") or ()):
            if not isinstance(c, dict):
                continue
            if c.get("Index", pos) == index and c.get("ID"):
                return static_store_key(session, index), c["ID"]
        return None
    return None
