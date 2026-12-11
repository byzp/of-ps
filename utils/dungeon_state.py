"""副本持久进度；场景状态按点位保存，缺少点位表的击杀任务逐次计数。"""

import threading

from proto.net_pb2 import DungeonData, SceneTeam
from server import scene_data
from utils import achieve_track, db
from utils.res_loader import find_row, res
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
    """读取按char_pack保存的上下半队伍。"""
    pairs = [char_unpack(value) for value in (data.char1, data.char2, data.char3)]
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
    """有点位表时精确匹配并去重；缺失时按本副本讨伐目标逐次计数。"""
    dungeon_id = session.dungeon[0]
    if not dungeon_id:
        return
    asset = res.get("ScenesConfigAsset")
    dungeons = asset.get("Dungeons") if isinstance(asset, dict) else None
    config = next(
        (
            row
            for row in (dungeons if isinstance(dungeons, (list, tuple)) else ())
            if isinstance(row, dict) and row.get("ID") == dungeon_id
        ),
        None,
    )
    monsters = config.get("MonsterInfos") if config else None
    points = {
        (row.get("Index", 0), row["UnitID"])
        for row in (monsters if isinstance(monsters, (list, tuple)) else ())
        if isinstance(row, dict) and row.get("UnitID")
    }
    task_monster = (monster_index, monster_id) in points
    if not points:
        # 11102等场景导出没有MonsterInfos，不能据此拒绝真实目标怪的击杀。
        for aid in task_ids(dungeon_id):
            condition = find_row("Achieve", "achieve", aid)
            if condition is None or condition.get("new_achieve_condition") != 42:
                continue
            param = condition.get("param")
            if isinstance(param, (list, tuple)) and len(param) >= 2:
                if param[0] == dungeon_id and param[1] == monster_id:
                    task_monster = True
                    break
    data = load(session.player_id, dungeon_id)
    # 抓包包含任务表外的普通小怪索引0；它们保存场景状态，但不计讨伐目标。
    # 同索引的临时怪物不能提前标记该索引上配置的任务怪已被击败。
    if monster_index not in data.monsters and (
        task_monster or not any(index == monster_index for index, _ in points)
    ):
        data.monsters.append(monster_index)
    # 没有点位表时，多个真实怪物可能上报相同索引，不能按该索引去重。
    count_task_monster = task_monster and (
        not points or db.try_claim(
            session.player_id,
            "dungeon_monster_points",
            f"{dungeon_id}:{monster_index}:{monster_id}",
        )
    )
    if points and monster_tag == 3 and not db.try_claim(
        session.player_id,
        "dungeon_boss_points",
        f"{dungeon_id}:{monster_index}:{monster_id}",
    ):
        monster_tag = None
    achieve_track.report(
        session,
        "dungeon_kill",
        dungeon_id=dungeon_id,
        monster_id=monster_id if count_task_monster else None,
        monster_tag=monster_tag,
    )
    save(session, data)
