"""副本持久进度；收集/击杀事实按点位去重，任务仍查询通用成就计数。"""

import threading

from proto.net_pb2 import DungeonData, SceneTeam
from server import scene_data
from utils import achieve_track, db
from utils.res_loader import res
from utils.algo import char_pack, char_unpack

_locks = {}


def player_lock(player_id):
    """副本记录的读改写共用锁，防止结算/计时/击杀覆盖 finish_times。"""
    return _locks.setdefault(player_id, threading.RLock())


def load(player_id, dungeon_id):
    data = DungeonData(dungeon_id=dungeon_id)
    blob = db.get_dungeon(player_id, dungeon_id)
    if blob:
        data.ParseFromString(blob)
    return data


def abyss_stage(dungeon_id):
    """返回深渊关卡配置；普通副本返回 None。"""
    for stage in res.get("Abyss", {}).get("abyss_stage", {}).get("datas", ()):
        if not isinstance(stage, dict):
            continue
        groups = stage.get("abyss_stage_group_info")
        if not isinstance(groups, (list, tuple)):
            continue
        for group in groups:
            if isinstance(group, dict) and group.get("dungeon_i_d") == dungeon_id:
                return group
    return None


def abyss_teams(data):
    """读取压缩的上下半队伍，兼容旧进入逻辑保存的普通角色 ID。"""
    character_ids = {
        row["i_d"] for row in res["Character"]["character"]["datas"]
        if isinstance(row, dict) and row.get("i_d")
    }
    pairs = [
        (value, 0) if value in character_ids else char_unpack(value)
        for value in (data.char1, data.char2, data.char3)
    ]
    return [abyss_active_team(pair[index] for pair in pairs) for index in (0, 1)]


def abyss_active_team(character_ids):
    """空位不作为队长：保持角色顺序，将有效成员前移并补齐三个槽位。"""
    members = [character_id for character_id in character_ids if character_id]
    return (members + [0, 0, 0])[:3]


def apply_abyss_team(session, team):
    """切换本次深渊的实际队伍；保存大场景队伍以便离开时恢复。"""
    player = getattr(session, "scene_player", None)
    if player is None:
        return
    with scene_data.scene_lock(session):
        if getattr(session, "abyss_return_team", None) is None:
            previous = SceneTeam()
            previous.CopyFrom(player.team)
            session.abyss_return_team = previous
        player.team.CopyFrom(team)


def restore_abyss_team(session):
    previous = getattr(session, "abyss_return_team", None)
    if previous is None:
        return
    with scene_data.scene_lock(session):
        session.scene_player.team.CopyFrom(previous)
        session.abyss_return_team = None


def set_enter_team(data, character_ids):
    """保存进入队伍；深渊保留下半队伍，返回本次上半实际使用的角色。"""
    if abyss_stage(data.dungeon_id) is not None:
        upper, lower = abyss_teams(data)
        if any(character_ids):
            upper = abyss_active_team(character_ids)
        for index in range(3):
            setattr(data, f"char{index + 1}", char_pack(upper[index], lower[index]))
        return upper
    data.char1, data.char2, data.char3 = character_ids
    return character_ids


def starting_phase(dungeon_id):
    stage = abyss_stage(dungeon_id)
    return 0 if stage and stage.get("is_double_team") else -1


def task_ids(dungeon_id):
    config = next(
        (row for row in res["Dungeon"]["dungeon"]["datas"] if row["i_d"] == dungeon_id),
        None,
    )
    group_id = config.get("dengeon_quest_i_d") if config else None
    if not group_id:
        return []
    group = next(
        (
            row
            for row in res["Dungeon"]["dungeon_quest"]["datas"]
            if row["i_d"] == group_id
        ),
        None,
    )
    if not group:
        return []
    return [
        entry["achieve_condition_i_d"]
        for entry in group.get("dungeon_quest_group_info", ())
        if entry.get("achieve_condition_i_d")
    ]


def save(session, data):
    """包括未标 active 的资源收集任务；全任务完成以全部配置目标为准。"""
    ids = task_ids(data.dungeon_id)
    data.all_task_finished = bool(ids) and all(
        (target := achieve_track.target_of(aid)) is not None
        and achieve_track.progress(session.player_id, aid) >= target
        for aid in ids
    )
    db.set_dungeon(session.player_id, data.dungeon_id, data.SerializeToString())
    from utils import manual_state
    manual_state.notify(session, data.dungeon_id)


def record_monster(session, monster_index, monster_id, monster_tag):
    """讨伐只计配置点位与怪物ID均匹配的击杀；场景怪物状态仍按索引保存。"""
    dungeon_id = session.dungeon[0]
    if not dungeon_id:
        return
    config = next(
        (
            row
            for row in res["ScenesConfigAsset"]["Dungeons"]
            if row["ID"] == dungeon_id
        ),
        None,
    )
    points = {
        (row["Index"], row["UnitID"])
        for row in (config.get("MonsterInfos", ()) if config else ())
    }
    task_monster = (monster_index, monster_id) in points
    data = load(session.player_id, dungeon_id)
    # 抓包包含任务表外的普通小怪索引0；它们保存场景状态，但不计讨伐目标。
    # 同索引的临时怪物不能提前标记该索引上配置的任务怪已被击败。
    if monster_index not in data.monsters and (
        task_monster or not any(index == monster_index for index, _ in points)
    ):
        data.monsters.append(monster_index)
    first_task_monster = task_monster and db.try_claim(
        session.player_id,
        "dungeon_monster_points",
        f"{dungeon_id}:{monster_index}:{monster_id}",
    )
    if monster_tag == 3 and not db.try_claim(
        session.player_id,
        "dungeon_boss_points",
        f"{dungeon_id}:{monster_index}:{monster_id}",
    ):
        monster_tag = None
    achieve_track.report(
        session,
        "dungeon_kill",
        dungeon_id=dungeon_id,
        monster_id=monster_id if first_task_monster else None,
        monster_tag=monster_tag,
    )
    save(session, data)
