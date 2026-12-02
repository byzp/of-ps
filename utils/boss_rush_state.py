"""联合演算的赛季配置、关卡状态和副本通关同步。"""

from datetime import datetime
from bisect import bisect_right
import random
import time

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import BossRushInfo, QuestNotice, QuestStatus, StatusCode
from utils import achieve_track, db, dungeon_state, item_mgr, mail_rewards, pb_create, world_level
from utils.equipment_pool import random_equipment_ids
from utils.res_loader import find_row, table_rows
from utils.reward_resolver import resolve_reward


def configuration(season_id):
    season = find_row("BossRush", "boss_rush_season", season_id)
    stage_id = season.get("season_stage") if season else None
    stage = find_row("BossRush", "boss_rush_stage", stage_id) if stage_id else None
    groups = stage.get("boss_rush_stage_group_info") if stage else None
    if not isinstance(groups, (list, tuple)) or not groups:
        return None
    if any(not isinstance(group, dict) or not group.get("dungeon_i_d") for group in groups):
        return None
    return season, groups


def load_info(player_id, season_id, groups):
    """按关卡索引补齐旧记录；不将 repeated 字段位置当成关卡 ID。"""
    blob = db.get_boss_rush_info(player_id, season_id)
    info = BossRushInfo(season_id=season_id, current_stage_index=-1)
    if blob:
        info.ParseFromString(blob)
    known = {stage.stage_index for stage in info.stage_infos}
    for index in range(len(groups)):
        if index not in known:
            info.stage_infos.add(stage_index=index)
    return info


def stage_info(info, stage_index):
    return next((stage for stage in info.stage_infos if stage.stage_index == stage_index), None)


def save(info, player_id):
    db.set_boss_rush_info(player_id, info.season_id, info.SerializeToString())


def reward_rows(season_id):
    season = find_row("BossRush", "boss_rush_season", season_id)
    row = find_row("BossRush", "boss_rush_achieve", season.get("season_achieve")) if season else None
    groups = row.get("boss_rush_achieve_group_info") if row else None
    return groups if isinstance(groups, (list, tuple)) else ()


def make_supply_box_rewards(player_id, box_id, count):
    """每箱从资源候选池选一件防具；等级、品质权重沿用世界战利品规则。"""
    pool_id = Config.BOSS_RUSH_SUPPLY_BOX_POOLS.get(box_id)
    if not pool_id or count <= 0:
        return []
    player_level, current_world = db.get_players_info(player_id, "level,world_level")
    armor_ids = {
        row["item_i_d"] for row in table_rows("Armor", "armor")
        if isinstance(row, dict) and row.get("item_i_d")
    }
    eligible = random_equipment_ids() & armor_ids
    # Reward 中列出的是全部可能选项，不是每次开箱同时发放的奖励。
    candidates = list(dict.fromkeys(
        item_id for item_id, num in resolve_reward(pool_id, player_level)
        if item_id in eligible and num > 0
    ))
    if not candidates:
        return []
    level_cap = world_level.equipment_level_cap(current_world, player_level)
    rewards = []
    for _ in range(count):
        item_id = random.choice(world_level.equipment_candidates(candidates, current_world))
        rewards.append(pb_create.make_item(
            item_id, 1, player_id,
            equipment_level=pb_create._box_equipment_level(item_id, level_cap),
        ))
    return rewards


def rank_ratios(season_id):
    """真实赛季成绩加配置中的基础排名人数；同分共享排名，0表示未参与。"""
    scores = {
        pid: best_score(BossRushInfo.FromString(blob))
        for pid, blob in db.get_boss_rush_season_records(season_id).items()
    }
    scores = {pid: score for pid, score in scores.items() if score > 0}
    season = find_row("BossRush", "boss_rush_season", season_id)
    row = find_row("BossRush", "boss_rush_rank_stuff", season.get("season_rank_add")) if season else None
    groups = row.get("boss_rush_rank_stuff_info") if row else None
    groups = groups if isinstance(groups, (list, tuple)) else ()
    baseline = [(int(g["num"]), int(g["score_min"]), int(g["score_max"]))
                for g in groups if isinstance(g, dict) and g.get("num", 0) > 0]
    total = len(scores) + sum(num for num, _, _ in baseline)
    ordered_scores = sorted(scores.values())
    result = {}
    for pid, score in scores.items():
        higher = len(ordered_scores) - bisect_right(ordered_scores, score)
        for num, low, high in baseline:
            if score < low:
                higher += num
            elif score < high:
                # 配置给出了分段人数及分数范围，按范围均匀分布计算，查询时不随机波动。
                higher += num * (high - score) // max(1, high - low)
        result[pid] = max(1, min(Config.RANK_RATIO_SCALE,
                                ((higher + 1) * Config.RANK_RATIO_SCALE + total - 1) // total))
    return result


def best_score(info, now=None):
    """超时但尚未重新打开界面的玩家，也按已结算成绩参加全服排名。"""
    now = time.time() if now is None else now
    if info.challenge_end_time and now >= info.challenge_end_time:
        return max(info.best_total_score, sum(max(s.best_score, s.total_score) for s in info.stage_infos))
    return info.best_total_score


def sync_progress(session, info):
    """目标分数共用通用成就计数，QuestNotice同步客户端条件与领奖状态。"""
    notice = QuestNotice(status=StatusCode.StatusCode_OK)
    with achieve_track.batch(session):
        for row in reward_rows(info.season_id):
            if not isinstance(row, dict) or not row.get("achieve_i_d"):
                continue
            aid = row["achieve_i_d"]
            achieve_track.update_progress(session, aid, info.best_total_score)
            count = achieve_track.progress(session.player_id, aid)
            target = achieve_track.target_of(aid)
            claimed = db.has_claimed(session.player_id, "boss_rush_quest", f"{info.season_id}:{aid}")
            status = (QuestStatus.QuestStatus_Finish if claimed else
                      QuestStatus.QuestStatus_Completed if target is not None and count >= target else
                      QuestStatus.QuestStatus_InProgress)
            quest = notice.quests.add(status=status, bonus_times=1)
            quest.conditions.add(condition_id=aid, progress=count, status=status)
    if notice.quests:
        session.send(MsgId.QuestNotice, notice, 0)


def finish_challenge(info):
    """主动结束、通过与超时采用同一结算口径。"""
    for stage in info.stage_infos:
        stage.best_score = max(stage.best_score, stage.total_score)
        stage.total_score = 0
        stage.total_damage_hp = 0
        stage.total_consume_time = 0
        stage.ClearField("teams")
    info.best_total_score = sum(stage.best_score for stage in info.stage_infos)
    info.challenge_end_time = 0
    info.current_stage_index = -1
    info.ClearField("used_characters")


def sync_result(session, info):
    save(info, session.player_id)
    info.total_rank_ratio = rank_ratios(info.season_id).get(session.player_id, 0)
    save(info, session.player_id)
    sync_progress(session, info)
    settle_rank_reward(session, info)


def settle_pending_rewards(session):
    """打开邮件时结算已结束赛季，离线跨赛季也能获得排名奖励。"""
    now = time.time()
    with dungeon_state.player_lock(session.player_id):
        for season in table_rows("BossRush", "boss_rush_season"):
            if not isinstance(season, dict) or not season.get("i_d"):
                continue
            if now < datetime.fromisoformat(season["end_time"]).timestamp():
                continue
            blob = db.get_boss_rush_info(session.player_id, season["i_d"])
            if not blob or db.has_claimed(session.player_id, "boss_rush_rank", season["i_d"]):
                continue
            info = BossRushInfo.FromString(blob)
            if info.challenge_end_time and now >= info.challenge_end_time:
                finish_challenge(info)
            save(info, session.player_id)
            info.total_rank_ratio = rank_ratios(info.season_id).get(session.player_id, 0)
            save(info, session.player_id)
            settle_rank_reward(session, info, now)


def refresh_tickets(session, season, now=None):
    """每日5点重置凭证为配置数量，日内不追加或恢复已消耗的凭证。"""
    date = datetime.fromtimestamp(time.time() if now is None else now)
    day = date.toordinal() - (date.hour < Config.BOSS_RUSH_TICKET_RESET_HOUR)
    item_id, count = season.get("battle_cost_item"), season.get("cost_item_recover")
    if not item_id or not isinstance(count, int) or count < 0:
        return
    if not db.try_claim(session.player_id, "boss_rush_ticket_day", f"{item_id}:{day}"):
        return
    current = item_mgr.get_num(session.player_id, item_id)
    if current < count:
        item_mgr.grant_items(session.player_id, [(item_id, count - current)], session=session)
    elif current > count:
        item_mgr.consume_items(session.player_id, [(item_id, current - count)], session=session)


def settle_rank_reward(session, info, now=None):
    """赛季结束后按排名档位发奖励邮件，同一赛季只发一次。"""
    season = find_row("BossRush", "boss_rush_season", info.season_id)
    if not season or info.best_total_score <= 0:
        return
    now = time.time() if now is None else now
    if now < datetime.fromisoformat(season["end_time"]).timestamp():
        return
    row = find_row("BossRush", "boss_rush_rank", season.get("season_rank_reward"))
    groups = row.get("boss_rush_rank_group_info") if row else None
    if not isinstance(groups, (list, tuple)):
        return
    reward_id = None
    for group in groups:
        if not isinstance(group, dict):
            continue
        limits = group.get("rank_range")
        if isinstance(limits, (list, tuple)) and len(limits) == 2:
            if limits[0] < info.total_rank_ratio <= limits[1]:
                reward_id = group.get("reward_i_d")
                break
    if not reward_id or not db.try_claim(session.player_id, "boss_rush_rank", info.season_id):
        return
    level = db.get_players_info(session.player_id, "level")[0]
    rewards = [pb_create.make_item(iid, count, session.player_id)
               for iid, count in resolve_reward(reward_id, level)]
    mail_cfg = find_row("Mail", "mail", Config.BOSS_RUSH_RANK_MAIL_MODEL)
    mail_rewards.send_mail(session, rewards, Config.BOSS_RUSH_RANK_MAIL_MODEL,
                           mail_cfg.get("day", 0) if mail_cfg else 0)


def has_passed_dungeon(player_id, dungeon_id):
    """兼容旧存档中仅记录在联合演算赛季里的通关状态。"""
    for season in table_rows("BossRush", "boss_rush_season"):
        if not isinstance(season, dict) or not season.get("i_d"):
            continue
        config = configuration(season["i_d"])
        if config is None:
            continue
        index = next(
            (index for index, stage in enumerate(config[1])
             if stage["dungeon_i_d"] == dungeon_id),
            None,
        )
        if index is None:
            continue
        blob = db.get_boss_rush_info(player_id, season["i_d"])
        if not blob:
            continue
        info = BossRushInfo.FromString(blob)
        stage = stage_info(info, index)
        if stage and stage.is_passed:
            return True
    return False


def finish_dungeon(session, dungeon_id, consume_time):
    """联合演算通过即同步普通副本事实，供下一关前置校验与重登使用。"""
    data = dungeon_state.load(session.player_id, dungeon_id)
    first = db.try_claim(
        session.player_id, "dungeon_finish_run", f"{dungeon_id}:{data.enter_times}"
    )
    if first:
        data.finish_times += 1
    if consume_time > 0 and (
        data.last_finish_time == 0 or consume_time < data.last_finish_time
    ):
        data.last_finish_time = consume_time
    dungeon_state.save(session, data)
    if first:
        achieve_track.report(session, "dungeon_finish", match=dungeon_id, mission_type=13)
