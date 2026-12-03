"""兼职任务的五个名额、周奖励额度及领取后的持续补充。"""

from collections import Counter
from functools import lru_cache
import random

from config import Config
from network.msg_id import MsgId
from proto import net_pb2 as pb
from utils import db, pb_create, refresh
from utils.res_loader import table_rows


@lru_cache(maxsize=1)
def quest_ids():
    return tuple(row["i_d"] for row in table_rows("Quest", "quest")
                 if isinstance(row, dict) and row.get("i_d") and row.get("new_type") == pb.EQuestType_DailyQuest)


def is_part_time(quest_id):
    return quest_id in quest_ids()


def is_active(player_id, quest_id):
    return any(qid == quest_id for _, qid, _ in db.get_part_time_quests(player_id))


def remaining(player_id, week=None):
    week = refresh.week_index() if week is None else week
    used = db.get_part_time_bonus_counts(player_id, week)
    return tuple(max(0, limit - used.get(multiplier, 0))
                 for multiplier, limit, _ in Config.PART_TIME_QUEST_BONUSES)


def fill_bonus_info(player_id, info):
    info.bonus1_left, info.bonus2_left, info.bonus3_left = remaining(player_id)


def claim_bonus(player_id, quest):
    """只消耗任务所属周的额度；上一周待领奖的任务不占新一周额度。"""
    assignment = next((week for _, qid, week in db.get_part_time_quests(player_id) if qid == quest.quest_id), None)
    if assignment is None:
        return False
    if quest.bonus_times == 1:
        return True
    limit = next((limit for multiplier, limit, _ in Config.PART_TIME_QUEST_BONUSES
                  if multiplier == quest.bonus_times), 0)
    used = db.get_part_time_bonus_counts(player_id, assignment).get(quest.bonus_times, 0)
    if used >= limit:
        return False
    db.add_part_time_bonus_count(player_id, assignment, quest.bonus_times)
    return True


def refresh_tasks(session, *, force=False, send=True):
    """返回补充/刷新通知；同一周的普通请求命中缓存时返回 None。"""
    if not db.has_unlock_function(session.player_id, Config.DAILY_TASK_UNLOCK_FUNCTION_ID):
        return None
    week = refresh.week_index()
    if not force and getattr(session, "part_time_week", None) == week:
        return None
    with db.player_scope(session.player_id):
        notice = pb.QuestNotice(status=pb.StatusCode_OK)
        _refresh(session, week, notice)
        fill_bonus_info(session.player_id, notice.daily_quest_day_bonus_info)
        session.part_time_week = week
        if send:
            session.send(MsgId.QuestNotice, notice, 0)
        return notice


def _refresh(session, week, notice):
    if not isinstance(getattr(session, "quests", None), dict):
        session.quests = {}
    slots = {slot: (qid, assigned_week) for slot, qid, assigned_week in db.get_part_time_quests(session.player_id)}
    used_ids, reserved, replace = set(), Counter(), []
    for slot in range(1, Config.PART_TIME_QUEST_LIMIT + 1):
        qid, assigned_week = slots.get(slot, (0, week))
        blob = db.get_quest(session.player_id, qid) if qid else None
        quest = pb.Quest.FromString(blob) if blob else None
        pending = quest is not None and quest.status == pb.QuestStatus_Completed
        active = quest is not None and quest.status == pb.QuestStatus_InProgress and assigned_week == week
        if pending or active:
            used_ids.add(qid)
            if assigned_week == week:
                reserved[quest.bonus_times] += 1
            continue
        if quest is not None and quest.status == pb.QuestStatus_InProgress:
            quest.status = pb.QuestStatus_Locked
            for condition in quest.conditions:
                condition.status = pb.QuestStatus_Locked
                condition.progress = 0
            db.set_quest(session.player_id, qid, quest.SerializeToString())
            session.quests.pop(qid, None)
            notice.quests.add().CopyFrom(quest)
        db.delete_part_time_quest(session.player_id, slot)
        replace.append((slot, qid))
    claimed = db.get_part_time_bonus_counts(session.player_id, week)
    pool = [qid for qid in quest_ids() if qid not in Config.PART_TIME_DISABLED_QUEST_IDS]
    for slot, previous in replace:
        candidates = [qid for qid in pool if qid not in used_ids and qid != previous]
        if not candidates:
            candidates = [qid for qid in pool if qid not in used_ids]
        if not candidates:
            continue
        tiers = [(multiplier, weight) for multiplier, limit, weight in Config.PART_TIME_QUEST_BONUSES
                 if claimed.get(multiplier, 0) + reserved[multiplier] < limit]
        multiplier = random.choices([m for m, _ in tiers], weights=[w for _, w in tiers])[0] if tiers else 1
        qid = random.choice(candidates)
        previous_blob = db.get_quest(session.player_id, qid)
        total = pb.Quest.FromString(previous_blob).complete_count if previous_blob else 0
        quest = pb_create.make_Quest(session.player_id, qid)
        if quest is None:
            raise ValueError(f"Part-time quest {qid} has no conditions")
        quest.complete_count, quest.bonus_times = total, multiplier
        db.reset_achievement_records(session.player_id, [c.condition_id for c in quest.conditions])
        for condition in quest.conditions:
            condition.progress = 0
        db.set_quest(session.player_id, qid, quest.SerializeToString())
        db.set_part_time_quest(session.player_id, slot, qid, week)
        session.quests[qid] = quest
        notice.quests.add().CopyFrom(quest)
        used_ids.add(qid)
        reserved[multiplier] += 1
