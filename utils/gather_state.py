"""采集分组及额度：开放场景按天保存，资源岛每次进入重新计数。"""

import random

from config import Config
from proto.net_pb2 import EMissionType_GatherDungeon, GatherLimit
from utils import db, refresh
from utils.dungeon_reward import dungeon_config
from utils.res_loader import find_row, res, table_rows


def resource_config(session):
    dungeon = getattr(session, "dungeon", None)
    config = dungeon_config(dungeon[0]) if dungeon and dungeon[0] else None
    if config and config.get("new_mission_type") == EMissionType_GatherDungeon:
        return config
    return None


def fill_dungeon(session, config, response):
    """启用客户端已存在的采集点组；不向客户端发送坐标或自造资源。"""
    session.dungeon_gather_group = 0
    session.dungeon_gather_counts = {}
    if config.get("new_mission_type") != EMissionType_GatherDungeon:
        return
    assets = next(
        (row for row in table_assets() if row.get("ID") == config["i_d"]), None
    )
    groups = assets.get("GatherPointSetInfo") if assets else None
    if isinstance(groups, (list, tuple)):
        indices = [
            group["Index"] for group in groups
            if isinstance(group, dict) and group.get("GatherPointSets")
            and isinstance(group.get("Index"), int)
        ]
        if indices:
            session.dungeon_gather_group = random.choice(indices)
    response.current_gather_group_id = session.dungeon_gather_group
    for gather_type, _, _ in Config.GATHER_LIMIT_FIELDS.values():
        # 两个limit_num字段表示已用额度，客户端会从配置上限中扣除。
        response.gather_limits.add(gather_type=gather_type)


def table_assets():
    resource = res.get("ScenesConfigAsset", {})
    rows = resource.get("Dungeons") if isinstance(resource, dict) else None
    if not isinstance(rows, (list, tuple)):
        return ()
    return (row for row in rows if isinstance(row, dict))


def rule(session):
    """使用当前资源岛分组或Scene配置指定的规则，缺失规则返回空字典。"""
    if resource_config(session):
        rule_id = getattr(session, "dungeon_gather_group", 0)
    else:
        scene = find_row("Scene", "scene", session.scene_id)
        rule_id = scene.get("gather_rule_i_d", 0) if scene else 0
    return next(
        (row for row in table_rows("Gather", "gather_rule")
         if isinstance(row, dict) and row.get("i_d", 0) == rule_id),
        {},
    )


def counts(session, gather_type, column, lucky_column):
    if resource_config(session):
        return session.dungeon_gather_counts.get(gather_type, (0, 0))
    day = refresh.day_index()
    return (
        db.get_gather_count(session.player_id, column, day),
        db.get_gather_count(session.player_id, lucky_column, day),
    )


def save_counts(session, gather_type, column, lucky_column, count, lucky_count):
    if resource_config(session):
        session.dungeon_gather_counts[gather_type] = (count, lucky_count)
        return
    day = refresh.day_index()
    db.set_gather_count(session.player_id, column, day, count)
    db.set_gather_count(session.player_id, lucky_column, day, lucky_count)


def limit(gather_type, count, lucky_count):
    return GatherLimit(
        gather_type=gather_type, gather_num=count,
        gather_limit_num=count, lucky_gather_limit_num=lucky_count,
    )
