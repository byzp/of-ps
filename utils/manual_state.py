"""手册发现和秘境探索使用真实旗标及任务进度，列表和实时更新共用。"""

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import Achieve, ManualListRsp, RewardStatus, StatusCode
from utils import db
from utils.manual_res import iter_flags
from utils.res_loader import find_row, table_rows

_TASKS = None


def flag_tasks():
    global _TASKS
    if _TASKS is None:
        groups = {row["i_d"]: row for row in table_rows("Dungeon", "dungeon_quest")}
        dungeons = {row["i_d"]: row for row in table_rows("Dungeon", "dungeon")}
        flags = {row["i_d"]: row for row in table_rows("Flag", "flag")}
        _TASKS = {}
        for flag_id, sheet, _ in iter_flags():
            tasks = set()
            if sheet == "manual_dungeon":
                for relation in flags.get(flag_id, {}).get("flag_group_info") or ():
                    dungeon = dungeons.get(relation.get("relation_i_d"), {})
                    group = groups.get(dungeon.get("dengeon_quest_i_d"), {})
                    tasks.update(entry["achieve_condition_i_d"]
                                 for entry in group.get("dungeon_quest_group_info") or ()
                                 if entry.get("achieve_condition_i_d"))
            _TASKS[flag_id] = tasks
    return _TASKS


def task_counts(player_id, flag_ids):
    from utils import achieve_track

    tasks = flag_tasks()
    records = db.get_achievement_records(player_id, {
        aid for fid in flag_ids for aid in tasks.get(fid, ())
    })
    progress = {aid: Achieve.FromString(blob).count for aid, blob in records.items()}
    return {fid: sum(progress.get(aid, 0) >= achieve_track.target_of(aid)
                     for aid in tasks.get(fid, ()) if achieve_track.target_of(aid) is not None)
            for fid in flag_ids}


def fill_flag(player_id, target, flag_id):
    target.flag_id = flag_id
    target.status = (RewardStatus.Reward if str(flag_id) in db.get_claimed(player_id, "manual_flag")
                     else RewardStatus.NotReward)
    target.dungeon_task_finish_num = task_counts(player_id, [flag_id])[flag_id]


def listing(session):
    unlocked = sorted(db.get_flags(session.player_id, Config.MANUAL_FLAGS_NS))
    counts = task_counts(session.player_id, unlocked)
    claimed = {int(key) for key in db.get_claimed(session.player_id, "manual_flag")}
    result = ManualListRsp(status=StatusCode.StatusCode_OK)
    for flag_id in unlocked:
        result.flags.add(flag_id=flag_id,
                         status=RewardStatus.Reward if flag_id in claimed else RewardStatus.NotReward,
                         dungeon_task_finish_num=counts[flag_id])
    session.manual_task_counts = counts
    return result


def notify(session, dungeon_id=None):
    if dungeon_id is not None:
        task_group = next((row.get("dengeon_quest_i_d") for row in table_rows("Dungeon", "dungeon")
                           if row["i_d"] == dungeon_id), None)
        if not task_group:
            return
        unlocked = db.get_flags(session.player_id, Config.MANUAL_FLAGS_NS)
        related = {row["i_d"] for row in table_rows("Flag", "flag")
                   if row["i_d"] in unlocked and any(
                       group.get("relation_i_d") == dungeon_id for group in row.get("flag_group_info") or ())}
        counts = task_counts(session.player_id, related)
        previous = getattr(session, "manual_task_counts", None) or {}
        if all(count == previous.get(fid, 0) for fid, count in counts.items()):
            return
    dungeon = getattr(session, "dungeon", None)
    config = find_row("Dungeon", "dungeon", dungeon[0]) if dungeon and dungeon[0] else None
    if config and config.get("new_mission_type") == 5:
        # 进度照常落库；异变空间中推送手册会打断客户端操作。
        session.manual_update_pending = True
        return
    session.send(MsgId.ManualListRsp, listing(session), 0)
    session.manual_update_pending = False


def flush(session):
    """离开异变空间并恢复外部场景后，合并推送期间积累的手册更新。"""
    if getattr(session, "manual_update_pending", False):
        notify(session)
