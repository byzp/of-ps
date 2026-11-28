"""联合演算的赛季配置、关卡状态和副本通关同步。"""

from proto.net_pb2 import BossRushInfo
from utils import achieve_track, db, dungeon_state
from utils.res_loader import find_row, table_rows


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
