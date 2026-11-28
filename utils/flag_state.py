"""玩家场景旗标状态及通知。"""

from config import Config

from network.msg_id import MsgId
from proto.net_pb2 import (
    Achieve,
    FlagUnlockAddNotice,
    FlagUnLockRemoveNotice,
    StatusCode,
)

import utils.db as db
from utils import flag_config
from utils.res_loader import res


def _read_ids(player_id, namespace):
    return db.get_flags(player_id, namespace)


def _write_ids(player_id, namespace, values):
    db.add_flags(player_id, namespace, values)


def get_ids(player_id, namespace):
    return _read_ids(player_id, namespace)


def notify_added(session, flag_ids):
    if not flag_ids:
        return
    notice = FlagUnlockAddNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.flag_ids.extend(flag_ids)
    session.send(MsgId.FlagUnlockAddNotice, notice, 0)


def unlock_flags(session, flag_ids, namespace=Config.SCENE_FLAGS_NS, notify=True):
    current = _read_ids(session.player_id, namespace)
    added = []
    for flag_id in flag_ids:
        if flag_id and flag_id not in current:
            current.add(flag_id)
            added.append(flag_id)
    if not added:
        return added

    _write_ids(session.player_id, namespace, current)
    if notify:
        notify_added(session, added)
    return added


def unlock_for_quest(session, quest):
    condition_ids = [condition.condition_id for condition in quest.conditions]
    flag_ids = flag_config.flag_ids_for_conditions(condition_ids)
    return unlock_flags(session, flag_ids)


def unlock_world_level_challenges(session, notify=True):
    """Reveal each breakthrough challenge after its preceding level condition is met."""
    levels = res.get("Level", {}).get("world_level", {}).get("datas", ())
    achieves = res.get("Achieve", {}).get("achieve", {}).get("datas", ())
    if not isinstance(levels, (list, tuple)) or not isinstance(achieves, (list, tuple)):
        return []
    targets = {
        row.get("i_d"): row.get("count_param", 1)
        for row in achieves
        if isinstance(row, dict) and row.get("i_d")
    }
    to_unlock = []
    completed_flags = []
    prior_condition_ids = []
    for level in levels:
        if not isinstance(level, dict):
            continue
        conditions = level.get("world_level_info")
        if not isinstance(conditions, (list, tuple)):
            continue
        for index, condition in enumerate(conditions):
            if (
                not isinstance(condition, dict)
                or not condition.get("flag_i_d")
                or index == 0
            ):
                continue
            required_ids = list(prior_condition_ids)
            required_ids.extend(
                previous.get("achieve_i_d")
                for previous in conditions[:index]
                if isinstance(previous, dict) and previous.get("achieve_i_d")
            )
            target_id = condition.get("achieve_i_d")
            required_complete = True
            for required_id in required_ids:
                previous_blob = db.get_achieve(session.player_id, required_id)
                if not previous_blob:
                    required_complete = False
                    break
                previous = Achieve()
                previous.ParseFromString(previous_blob)
                if previous.count < targets.get(required_id, 1):
                    required_complete = False
                    break
            if not required_complete:
                continue
            target_blob = (
                db.get_achieve(session.player_id, target_id) if target_id else None
            )
            if target_blob:
                target = Achieve()
                target.ParseFromString(target_blob)
                if target.count >= targets.get(target_id, 1):
                    completed_flags.append(condition["flag_i_d"])
                    continue
            flag_id = condition["flag_i_d"]
            if any(
                db.has_flag_battle(session.player_id, relation_id)
                for relation_id in flag_config.flag_relations(flag_id)
            ):
                completed_flags.append(flag_id)
                continue
            to_unlock.append(flag_id)
        prior_condition_ids.extend(
            condition["achieve_i_d"]
            for condition in conditions
            if isinstance(condition, dict) and condition.get("achieve_i_d")
        )
    visible = _read_ids(session.player_id, Config.SCENE_FLAGS_NS)
    removed = sorted(visible.intersection(completed_flags))
    if removed:
        remove_scene_flags(session.player_id, removed)
        if notify:
            notice = FlagUnLockRemoveNotice(status=StatusCode.StatusCode_OK)
            notice.flag_ids.extend(removed)
            session.send(MsgId.FlagUnLockRemoveNotice, notice, 0)
    return unlock_flags(session, to_unlock, notify=notify)


def finish_quest(session, quest):
    """任务结束时撤掉临时战斗入口，包括通过对话跳过战斗的分支。"""
    condition_ids = [condition.condition_id for condition in quest.conditions]
    candidates = set(flag_config.flag_ids_for_conditions(condition_ids))
    visible = _read_ids(session.player_id, Config.SCENE_FLAGS_NS)
    removed = [
        row["i_d"]
        for row in flag_config.flag_rows()
        if row["i_d"] in candidates & visible and row.get("icon_i_d") == 1
    ]
    if removed:
        remove_scene_flags(session.player_id, removed)
        notice = FlagUnLockRemoveNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.flag_ids.extend(removed)
        session.send(MsgId.FlagUnLockRemoveNotice, notice, 0)


def remove_scene_flags(player_id, flag_ids):
    db.remove_flags(player_id, Config.SCENE_FLAGS_NS, flag_ids)


def _battle_finished(player_id, flag_id):
    row = next((row for row in flag_config.flag_rows() if row["i_d"] == flag_id), None)
    if not row or row.get("icon_i_d") not in (1, 2):
        return False  # 景点播放后入口保留，完成状态另由SceneData.flags回放。
    for relation_id in flag_config.flag_relations(flag_id):
        if db.has_flag_battle(player_id, relation_id):
            return True
    return False


def is_battle_finished(player_id, flag_id):
    return _battle_finished(player_id, flag_id)


def visible_ids(player_id):
    result = _read_ids(player_id, Config.MANUAL_FLAGS_NS)
    result.update(_read_ids(player_id, Config.SCENE_FLAGS_NS))
    return {flag_id for flag_id in result if not _battle_finished(player_id, flag_id)}
