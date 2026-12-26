"""地图事件每图最多两个；跨日保留待领奖项，补充任务时保留累计完成次数。"""

from functools import lru_cache
import random

from config import Config
from network.msg_id import MsgId
from proto import net_pb2 as pb
from utils import db, flag_config, flag_state, pb_create, refresh
from utils.res_loader import find_row, table_rows


@lru_cache(maxsize=1)
def quest_scenes():
    """事件地图取 Quest.quest_resource_items.scene_i_d，不按任务ID推算。"""
    ids = {row["i_d"] for row in table_rows("Quest", "quest")
           if isinstance(row, dict) and row.get("i_d") and row.get("new_type") == pb.EQuestType_SideQuest}
    result = {}
    for row in table_rows("Quest", "quest_resource"):
        if not isinstance(row, dict) or row.get("i_d") not in ids:
            continue
        items = row.get("quest_resource_items")
        if not isinstance(items, (list, tuple)):
            continue
        scenes = {item["scene_i_d"] for item in items
                  if isinstance(item, dict) and item.get("scene_i_d")}
        if len(scenes) == 1:
            result[row["i_d"]] = scenes.pop()
    return result


def is_event(quest_id):
    return quest_id in quest_scenes()


def _unlocked(player_id, scene_id):
    row = find_row("Scene", "scene", scene_id)
    if row is None:
        return False
    if not Config.SKIP_QUESTS and not db.is_quest_completed(player_id, Config.MAP_EVENT_UNLOCK_QUEST_ID):
        return False
    gate = row.get("para1") if row.get("new_scene_unlock_type") in (4, 5) else None
    return Config.SKIP_QUESTS or not gate or db.is_quest_completed(player_id, gate)


def is_active(player_id, quest_id):
    return any(qid == quest_id for _, _, qid, _ in db.get_map_event_quests(player_id))


def _retire(session, quest, notice):
    # Locked 回显让客户端删除昨日未完成的任务及其点位；累计完成次数仍保留。
    flag_ids = flag_config.flag_ids_for_conditions(c.condition_id for c in quest.conditions)
    visible = flag_state.get_ids(session.player_id, Config.SCENE_FLAGS_NS)
    removed = sorted(visible.intersection(flag_ids))
    if removed:
        flag_state.remove_scene_flags(session.player_id, removed)
        session.send(MsgId.FlagUnLockRemoveNotice,
                     pb.FlagUnLockRemoveNotice(status=pb.StatusCode_OK, flag_ids=removed), 0)
    quest.status = pb.QuestStatus_Locked
    for condition in quest.conditions:
        condition.status = pb.QuestStatus_Locked
        condition.progress = 0
    db.set_quest(session.player_id, quest.quest_id, quest.SerializeToString())
    session.quests.pop(quest.quest_id, None)
    notice.quests.add().CopyFrom(quest)


def _start(session, quest_id, notice):
    previous = db.get_quest(session.player_id, quest_id)
    total = pb.Quest.FromString(previous).complete_count if previous else 0
    quest = pb_create.make_Quest(session.player_id, quest_id)
    if quest is None:
        raise ValueError(f"Map event {quest_id} has no quest conditions")
    quest.complete_count = total
    ids = [condition.condition_id for condition in quest.conditions]
    db.reset_achievement_records(session.player_id, ids)
    for condition in quest.conditions:
        condition.progress = 0
    # 重复出现的事件必须重新开放战斗，不能沿用上次的已完成战斗记录。
    for flag_id in flag_config.flag_ids_for_conditions(ids):
        for battle_id in flag_config.flag_relations(flag_id):
            db.clear_flag_battle(session.player_id, battle_id)
    db.set_quest(session.player_id, quest_id, quest.SerializeToString())
    session.quests[quest_id] = quest
    notice.quests.add().CopyFrom(quest)
    flag_state.unlock_for_quest(session, quest)


def refresh_tasks(session, *, force=False, send=True):
    """补足事件并返回本轮通知；同一天的普通请求命中缓存时返回 None。"""
    day = refresh.day_index()
    if not force and getattr(session, "event_quest_day", None) == day:
        return None
    with db.player_scope(session.player_id):
        notice = pb.QuestNotice(status=pb.StatusCode_OK)
        _refresh(session, day, notice)
        session.event_quest_day = day
        if send and notice.quests:
            session.send(MsgId.QuestNotice, notice, 0)
        return notice


def _refresh(session, day, notice):
    if not isinstance(getattr(session, "quests", None), dict):
        session.quests = {}
    pools = {}
    for qid, sid in quest_scenes().items():
        pools.setdefault(sid, []).append(qid)
    slots = {(sid, slot): (qid, assigned_day)
             for sid, slot, qid, assigned_day in db.get_map_event_quests(session.player_id)}
    assigned = {qid for qid, _day in slots.values()}
    for blob in db.get_quest(session.player_id):
        quest = pb.Quest.FromString(blob)
        if (quest.quest_id in quest_scenes() and quest.quest_id not in assigned
                and quest.status == pb.QuestStatus_InProgress):
            _retire(session, quest, notice)
    for sid, pool in pools.items():
        if not _unlocked(session.player_id, sid):
            continue
        used = set()
        replace = []
        for slot in range(1, Config.MAP_EVENT_QUEST_LIMIT + 1):
            qid, assigned_day = slots.get((sid, slot), (0, day))
            blob = db.get_quest(session.player_id, qid) if qid else None
            quest = pb.Quest.FromString(blob) if blob else None
            pending = quest is not None and quest.status == pb.QuestStatus_Completed
            active = quest is not None and quest.status == pb.QuestStatus_InProgress and assigned_day == day
            if pending or active:
                if active:
                    session.quests[qid] = quest
                    flag_state.unlock_for_quest(session, quest)
                used.add(qid)
                continue
            if quest is not None and quest.status == pb.QuestStatus_InProgress:
                _retire(session, quest, notice)
            db.delete_map_event_quest(session.player_id, sid, slot)
            replace.append((slot, qid))
        for slot, previous in replace:
            candidates = [qid for qid in pool if qid not in used and qid != previous]
            if not candidates:
                candidates = [qid for qid in pool if qid not in used]
            if not candidates:
                continue
            qid = random.choice(candidates)
            db.set_map_event_quest(session.player_id, sid, slot, qid, day)
            _start(session, qid, notice)
            used.add(qid)
