"""星云树能力配置、已解锁列表及解锁通知。"""

import threading

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import ItemDetail, PlayerAbilityUnlockNotice, StatusCode
from server import scene_data
from utils import db
from utils.res_loader import table_rows

_upgrade_locks = {}


def upgrade_lock(player_id):
    return _upgrade_locks.setdefault(player_id, threading.Lock())


def configs():
    result = {}
    for row in table_rows("Ability", "ability"):
        if not isinstance(row, dict):
            continue
        ability_id, item_id = row.get("i_d"), row.get("need_item_i_d")
        if not isinstance(ability_id, (int, str)) or not isinstance(item_id, (int, str)):
            continue
        result[int(ability_id)] = row
    return result


def unlocked_configs(player_id):
    """星云树关联的能力必须先激活节点，持有全物品也不能跳过节点。"""
    tree_items = {
        item_id
        for nodes in Config.BADGE_NODE_REWARDS.values()
        for rewards in nodes.values()
        for item_id, count in rewards if count > 0
    }
    active_items = {
        item_id
        for page, boxes in db.get_ability_tree(player_id).items()
        for box in boxes
        for item_id, count in Config.BADGE_NODE_REWARDS.get(page, {}).get(box, ())
        if count > 0
    }
    return {
        aid: row for aid, row in configs().items()
        if int(row["need_item_i_d"]) not in tree_items
        or int(row["need_item_i_d"]) in active_items
    }


def unlocked_levels(player_id):
    """只返回已激活节点的能力；合并持久等级及解锁道具，查询不写库。"""
    rows = unlocked_configs(player_id)
    saved = db.get_ability_levels(player_id)
    inventory = db.get_stack_items(player_id, (int(row["need_item_i_d"]) for row in rows.values()))
    owned = set()
    for item_id, blob in inventory.items():
        if not isinstance(blob, (bytes, bytearray)) or not blob:
            continue
        detail = ItemDetail.FromString(blob)
        if (detail.main_item.item_id == item_id
                and detail.main_item.WhichOneof("item") == "base_item"
                and detail.main_item.base_item.num > 0):
            owned.add(item_id)
    return {aid: saved.get(aid, 0) for aid, row in rows.items()
            if aid in saved or int(row["need_item_i_d"]) in owned}


def unlock_items(player_id, item_ids, session=None):
    """物品发放完成后登记解锁；重复获得不重置等级、不重复通知。"""
    granted = set(item_ids)
    ids = [aid for aid, row in unlocked_configs(player_id).items()
           if int(row["need_item_i_d"]) in granted]
    if not ids:
        return
    new_ids = db.unlock_abilities(player_id, ids)
    if not new_ids:
        return
    targets = [session] if session is not None and session.player_id == player_id else [
        other for other in scene_data.get_session()
        if other.player_id == player_id and not getattr(other, "remote", False)
    ]
    for ability_id in new_ids:
        notice = PlayerAbilityUnlockNotice(status=StatusCode.StatusCode_OK, ability_id=ability_id)
        for target in targets:
            target.send(MsgId.PlayerAbilityUnlockNotice, notice, 0)


def restore_effect_items(player_id):
    """登录时按节点及持久等级恢复全部已获得的能力效果，不再次发奖或报成就。"""
    from utils.pb_create import make_item

    with upgrade_lock(player_id), db.player_scope(player_id):
        effects = {int(row["i_d"]) for row in table_rows("PlayerAbility", "player_ability")
                   if isinstance(row, dict) and row.get("i_d")}
        expected = {}
        for page, boxes in db.get_ability_tree(player_id).items():
            for box in boxes:
                for item_id, count in Config.BADGE_NODE_REWARDS.get(page, {}).get(box, ()):
                    if item_id in effects and count > 0:
                        expected[item_id] = expected.get(item_id, 0) + count
        rows = configs()
        for ability_id, level in unlocked_levels(player_id).items():
            for info in rows[ability_id].get("level_info") or ():
                item_id = info.get("reward_item_i_d")
                if 0 < int(info["level"]) <= level and item_id in effects:
                    expected[item_id] = expected.get(item_id, 0) + 1
        inventory = db.get_stack_items(player_id, expected)
        records = []
        for item_id, count in expected.items():
            blob = inventory.get(item_id)
            detail = ItemDetail.FromString(blob) if blob else make_item(item_id, 0, player_id)
            if detail.main_item.base_item.num < count:
                detail.main_item.base_item.num = count
                records.append((item_id, detail.SerializeToString()))
        db.set_item_details(player_id, records)
