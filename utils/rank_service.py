"""好友榜与全服榜的聚合查询。"""

from proto.net_pb2 import BattleState, BossRushInfo, ChallengeData, BONUS_100, BONUS_50, BONUS_0, CHALLENGE


import utils.db as db
from utils import abyss_rank, boss_rush_state
from utils.res_loader import table_rows


def friend_ids(player_id):
    """双向好友(status=2)列表"""
    out = []
    for fid, status in db.get_friend_info(player_id, None, "friend_id,friend_status"):
        if status == 2:
            out.append(fid)
    return out


def abyss_season_summary(player_id, season_id):
    """普通难度(通关数, 总用时)；无成绩返回(0,0)，部分通关补齐剩余用时。"""
    ids = abyss_rank.dungeon_ids(season_id, BONUS_100)
    maximum = abyss_rank.maximum_times(ids)
    records = db.get_abyss_best_times(player_id, ids, BONUS_100)
    if not records:
        return 0, 0
    return len(records), sum(min(records.get(did, limit), limit) for did, limit in maximum.items())


def fill_abyss_season_info(player_id, season_id, season_info):
    """只填有成绩的难度；部分通关补齐剩余用时，返回是否有有效成绩。"""
    season_info.season_id = season_id
    groups = abyss_rank.stage_groups(season_id)
    maximum = abyss_rank.maximum_times(g["dungeon_i_d"] for g in groups)
    for bonus, target in ((BONUS_100, season_info.dungeon_info),
                          (BONUS_50, season_info.dungeon_info50),
                          (BONUS_0, season_info.dungeon_info0)):
        ids = abyss_rank.dungeon_ids(season_id, bonus)
        records = db.get_abyss_best_times(player_id, ids, bonus)
        challenge_ids = abyss_rank.dungeon_ids(season_id, CHALLENGE) if bonus == BONUS_0 else ()
        challenge_records = db.get_abyss_best_times(player_id, challenge_ids, CHALLENGE)
        for expected, times, is_challenge in (
            (ids, records, False), (challenge_ids, challenge_records, True),
        ):
            if not times:
                continue
            for dungeon_id in expected:
                entry = target[dungeon_id]
                entry.dungeon_id = dungeon_id
                entry.is_challenge = is_challenge
                entry.finish_time = min(times.get(dungeon_id, maximum[dungeon_id]), maximum[dungeon_id])
    return bool(season_info.dungeon_info or season_info.dungeon_info50 or season_info.dungeon_info0)


def challenge_best_times(player_id, scene_id):
    """排名用时统一为毫秒；未完成的项目按一星最大通过时间计入。"""
    out = {
        row["i_d"]: row["star_timer1"] * 1000
        for row in table_rows("Challenge", "challenge")
        if isinstance(row, dict) and row.get("scene_i_d") == scene_id
        and row.get("i_d") and row.get("star_timer1", 0) > 0
    }
    for blob in db.get_challenge(player_id, scene_id):
        c = ChallengeData()
        c.ParseFromString(blob)
        if c.challenge_id in out and c.state == BattleState.Finish and c.use_time > 0:
            out[c.challenge_id] = min(out[c.challenge_id], c.use_time)
    return out


def boss_rush_best_score(player_id, season_id):

    blob = db.get_boss_rush_info(player_id, season_id)
    if not blob:
        return 0
    br = BossRushInfo()
    br.ParseFromString(blob)
    return boss_rush_state.best_score(br)


def sort_by_time_asc(entries):
    """[(key, time)] 用时升序, 0/无成绩垫底; 返回排序后的 key 序列"""
    return [k for k, t in sorted(entries, key=lambda kv: (kv[1] <= 0, kv[1], kv[0]))]
