"""按赛季、难度记录深渊成绩，并同步当期极限榜前 50 名头衔。"""

from datetime import datetime
import time

from proto import net_pb2 as pb
from network.msg_id import MsgId
from network.remote_link import sync_player
from server import scene_data
import utils.db as db
from utils.res_loader import find_row, table_rows


def current_season(now=None):
    now = time.time() if now is None else now
    for row in table_rows("Abyss", "abyss_season"):
        if not isinstance(row, dict):
            continue
        start, end = row.get("start_time"), row.get("end_time")
        if not isinstance(start, str) or not isinstance(end, str):
            continue
        if datetime.fromisoformat(start).timestamp() <= now < datetime.fromisoformat(end).timestamp():
            return row
    return None


def dungeon_ids(season_id, bonus_type):
    season = find_row("Abyss", "abyss_season", season_id)
    stage = find_row("Abyss", "abyss_stage", season.get("season_stage")) if season else None
    groups = stage.get("abyss_stage_group_info") if stage else None
    if not isinstance(groups, (list, tuple)):
        return ()
    return tuple(
        group["dungeon_i_d"] for group in groups
        if isinstance(group, dict) and group.get("dungeon_i_d")
        and bool(group.get("is_challenge_dungeon")) == (bonus_type == pb.CHALLENGE)
    )


def board(season_id, bonus_type):
    if bonus_type not in pb.AbyssRankType.values():
        return []
    return db.get_abyss_board(dungeon_ids(season_id, bonus_type), bonus_type)


def title_ranks(now=None):
    season = current_season(now)
    if season is None:
        return {}
    return {pid: rank for rank, (pid, _) in enumerate(board(season["i_d"], pb.BONUS_0), 1)}


def visible_rank(rank, hide_value):
    return 0 if hide_value & pb.HideType_Abyss_Rank_Type else rank


def send_rank(session):
    notice = pb.AbyssServerRankNotice(status=pb.StatusCode_OK, rank=session.abyss_rank)
    session.send(MsgId.AbyssServerRankNotice, notice, 0)


def sync_online(sessions=None, now=None):
    sessions = scene_data.get_session() if sessions is None else sessions
    local = [s for s in sessions if s.running and s.logged_in and not getattr(s, "remote", False)]
    if not local:
        return
    ranks = title_ranks(now)
    hides = db.get_player_hide_values(s.player_id for s in local)
    for session in local:
        rank = ranks.get(session.player_id, 0)
        if rank != getattr(session, "abyss_rank", 0):
            session.abyss_rank = rank
            send_rank(session)
        shown = visible_rank(rank, hides.get(session.player_id, 0))
        if shown == session.scene_player.abyss_rank:
            continue
        session.scene_player.abyss_rank = shown
        notice = pb.ServerSceneSyncDataNotice(status=pb.StatusCode_OK)
        data = notice.data.add(player_id=session.player_id)
        update = data.server_data.add(action_type=pb.SceneActionType_UPDATE_ABYSS_RANK)
        update.player.player_id = session.player_id
        update.player.abyss_rank = shown
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)
        sync_player(session)


def record_time(session, bonus_type, consume_time):
    dungeon_id = session.dungeon[0]
    if consume_time <= 0 or bonus_type not in pb.AbyssRankType.values():
        return
    groups = (
        group for stage in table_rows("Abyss", "abyss_stage")
        if isinstance(stage, dict) and isinstance(stage.get("abyss_stage_group_info"), (list, tuple))
        for group in stage["abyss_stage_group_info"]
        if isinstance(group, dict) and group.get("dungeon_i_d") == dungeon_id
    )
    group = next(groups, None)
    if group is None or bool(group.get("is_challenge_dungeon")) != (bonus_type == pb.CHALLENGE):
        return
    if db.save_abyss_best_time(session.player_id, dungeon_id, bonus_type, consume_time):
        sync_online()
