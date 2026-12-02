"""深渊奖励按各关最佳成绩判定；赛季条件与领奖状态随界面同步。"""

from network.msg_id import MsgId
from proto import net_pb2 as pb
from utils import abyss_rank, db, dungeon_state
from utils.res_loader import find_row, table_rows


def reward_rows(season_id):
    season = find_row("Abyss", "abyss_season", season_id)
    row = find_row("Abyss", "season_achieve", season.get("season_achieve")) if season else None
    groups = row.get("season_achieve_group_info") if row else None
    return tuple(g for g in groups if isinstance(g, dict) and g.get("achieve_i_d")) if isinstance(groups, (list, tuple)) else ()


def reward_progress(player_id, season_id):
    """返回 {条件ID: (实际进度, 目标)}，不跨赛季复用相同条件ID的计数。"""
    ids = abyss_rank.dungeon_ids(season_id, pb.BONUS_100)
    if season_id == 9000001:
        times = {did: data.last_finish_time for did in ids
                 if (data := dungeon_state.load(player_id, did)).last_finish_time > 0}
    else:
        times = db.get_abyss_best_times(player_id, ids, pb.BONUS_100)
    stars = 0
    for did, elapsed in times.items():
        dungeon = find_row("Dungeon", "dungeon", did)
        if dungeon is not None:
            stars += max((star for star in (1, 2, 3)
                          if 0 < elapsed < dungeon.get(f"star_timer{star}", 0) * 1000), default=0)
    # 困难和极限的成绩也可达成赛季通关及总用时目标。
    season_times = dict(times)
    if season_id != 9000001:
        for bonus in (pb.BONUS_50, pb.BONUS_0):
            for did, elapsed in db.get_abyss_best_times(player_id, ids, bonus).items():
                season_times[did] = min(season_times.get(did, elapsed), elapsed)
    challenge_ids = abyss_rank.dungeon_ids(season_id, pb.CHALLENGE)
    challenge_times = db.get_abyss_best_times(player_id, challenge_ids, pb.CHALLENGE)
    result = {}
    for reward in reward_rows(season_id):
        aid = reward["achieve_i_d"]
        row = find_row("Achieve", "achieve", aid)
        if row is None:
            continue
        target = int(row.get("count_param") or 1)
        kind = row.get("new_achieve_condition")
        params = row.get("param")
        params = params if isinstance(params, (list, tuple)) else ()
        count = 0
        if kind == 6 and params:
            count = int(params[0] in season_times or params[0] in challenge_times)
        elif kind == 58:
            count = stars
        elif kind == 59:
            count = len(season_times)
        elif kind == 60 and params:
            count = int(bool(ids) and len(season_times) == len(ids)
                        and sum(season_times.values()) <= params[0])
        result[aid] = (min(count, target), target)
    return result


def sync_progress(session, season_id):
    """QuestNotice中的无任务ID条件负责深渊奖励页的完成和领取状态。"""
    progress = reward_progress(session.player_id, season_id)
    notice = pb.QuestNotice(status=pb.StatusCode_OK)
    for aid, (count, target) in progress.items():
        claimed = db.has_claimed(session.player_id, "abyss_quest", f"{season_id}:{aid}")
        status = (pb.QuestStatus_Finish if claimed else
                  pb.QuestStatus_Completed if count >= target else pb.QuestStatus_InProgress)
        quest = notice.quests.add(status=status, bonus_times=1)
        quest.conditions.add(condition_id=aid, progress=count, status=status)
    if notice.quests:
        session.send(MsgId.QuestNotice, notice, 0)
    return progress


def sync_dungeon_progress(session, dungeon_id):
    for season in table_rows("Abyss", "abyss_season"):
        if isinstance(season, dict) and season.get("i_d") and any(
            group["dungeon_i_d"] == dungeon_id for group in abyss_rank.stage_groups(season["i_d"])
        ):
            sync_progress(session, season["i_d"])
