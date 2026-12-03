#!/usr/bin/env python3
"""按当前 db_schema.py 将旧存档转换为新文件，原库不变；只依赖 Python 标准库。"""

import argparse
import ast
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "utils" / "db_schema.py"


def wire_fields(blob):
    """读取需要转换的protobuf字段，保留未解释字段；不加载服务器或protobuf库。"""
    def varint(position):
        value = 0
        for shift in range(0, 70, 7):
            if position >= len(blob):
                raise ValueError("截断的protobuf varint")
            byte = blob[position]
            position += 1
            value |= (byte & 127) << shift
            if byte < 128:
                if value >= 1 << 64:
                    raise ValueError("protobuf varint溢出")
                return value, position
        raise ValueError("无效的protobuf varint")

    result, position = [], 0
    while position < len(blob):
        tag, position = varint(position)
        number, kind = tag >> 3, tag & 7
        if not 0 < number < 1 << 29:
            raise ValueError("无效的protobuf字段编号")
        if kind == 0:
            value, position = varint(position)
        elif kind in (1, 2, 5):
            size = 8 if kind == 1 else 4
            if kind == 2:
                size, position = varint(position)
            end = position + size
            if end > len(blob):
                raise ValueError("截断的protobuf字段")
            value, position = blob[position:end], end
        else:
            raise ValueError(f"不支持的protobuf wire type：{kind}")
        result.append((number, kind, value))
    return result


def wire_encode(fields):
    def varint(value):
        result = bytearray()
        while value > 127:
            result.append((value & 127) | 128)
            value >>= 7
        result.append(value)
        return result
    result = bytearray()
    for number, kind, value in fields:
        result.extend(varint((number << 3) | kind))
        if kind == 0:
            result.extend(varint(value))
        else:
            if kind == 2:
                result.extend(varint(len(value)))
            result.extend(value)
    return bytes(result)


def wire_get(fields, number, default=0):
    return next((value for field, _, value in reversed(fields) if field == number), default)


def wire_set(fields, number, kind, value):
    return [row for row in fields if row[0] != number] + [(number, kind, value)]


class Resources:
    def __init__(self, directory):
        self.directory, self.cache = Path(directory), {}

    def read(self, name):
        if name not in self.cache:
            self.cache[name] = json.loads((self.directory / (name + ".json")).read_text(encoding="utf-8-sig"))
        return self.cache[name]

    def rows(self, name, table):
        return self.read(name)[table]["datas"]


def config_integer(name):
    tree = ast.parse((ROOT / "config.py").read_text(encoding="utf-8"))
    config = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Config")
    value = next(node.value for node in config.body if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == name for target in node.targets))
    return int(ast.literal_eval(value))


def convert_treasure_boxes(connection, resources, fallback):
    changed = 0
    scopes = None
    refreshes = None
    for pid, key, blob in connection.execute("SELECT player_id,box_id,box_blob FROM main.treasure_box"):
        fields = wire_fields(blob)
        new_key = str(key)
        box_id = wire_get(fields, 2)
        if not new_key.startswith(("scene:", "dungeon:")) and int(new_key) >= 0:
            if scopes is None:
                scopes = {}
                for table, prefix in (("Scenes", "scene"), ("Dungeons", "dungeon")):
                    for scene in resources.read("ScenesConfigAsset")[table]:
                        for position, box in enumerate(scene.get("CollectionTreasureInfos") or ()):
                            if not box.get("ID"):
                                continue
                            index = box.get("Index", position)
                            scopes.setdefault((index, box["ID"]), set()).add(f"{prefix}:{scene['ID']}:{index}")
            candidates = scopes.get((int(new_key), box_id), set())
            if len(candidates) != 1:
                raise ValueError(f"宝箱无法唯一确定场景：玩家{pid}，键{key}，模板{box_id}，候选{sorted(candidates)}")
            new_key = next(iter(candidates))
        timestamp = wire_get(fields, 5)
        if timestamp >= 100_000_000_000:
            fields = wire_set(fields, 5, 0, timestamp // 1000)
        elif not timestamp and new_key.startswith(("scene:", "dungeon:")):
            if refreshes is None:
                refreshes = {row["i_d"]: int((row.get("refresh_time") or [0])[0])
                             for row in resources.rows("TreasureBox", "collection_treasure_box") if row.get("i_d")}
            interval = refreshes.get(box_id)
            if interval is None:
                interval = 0 if new_key.startswith("dungeon:") else config_integer("DEFAULT_SCENE_REFRESH_INTERVAL")
            if interval > 0:
                # 保留待领取物品；无奖励的旧记录置为已到期，由正常刷新逻辑删除。
                fields = wire_set(fields, 5, 0, fallback + interval if any(f == 6 for f, _, _ in fields) else 1)
        if wire_get(fields, 4) != 1:
            fields = wire_set(fields, 4, 0, 1)
        converted = wire_encode(fields)
        if new_key != str(key) or converted != blob:
            connection.execute("UPDATE main.treasure_box SET box_id=?,box_blob=? WHERE player_id=? AND box_id=?",
                               (new_key, converted, pid, key))
            changed += 1
    return changed


def convert_characters(connection, resources):
    changed, configs = 0, None
    for pid, cid, blob in connection.execute("SELECT player_id,character_id,character_blob FROM main.characters"):
        fields = wire_fields(blob)
        index = wire_get(fields, 9)
        presets = [wire_fields(value) for number, kind, value in fields if number == 8 and kind == 2]
        ids = [wire_get(preset, 1) for preset in presets]
        altered = False
        if len(ids) != len(set(ids)) or (index not in ids and index < len(presets)):
            presets = [wire_set(preset, 1, 0, position) for position, preset in enumerate(presets)]
            altered = True
        active = next((preset for preset in presets if wire_get(preset, 1) == index), None)
        if active is None or not any(wire_get(active, number) for number in (2, 3, 4, 5)):
            if configs is None:
                configs = {row["i_d"]: row for row in resources.rows("Character", "character") if row.get("i_d")}
            config = configs.get(cid)
            if config is None:
                raise ValueError(f"无法恢复角色外观：玩家{pid}，角色{cid}")
            default = [(1, 0, index), (2, 0, config.get("hat_i_d") or 0),
                       (3, 0, config.get("hair_i_d") or 0), (4, 0, config.get("cloth_i_d") or 0),
                       (5, 0, (config.get("orn_i_d") or [0])[0])]
            if active is None:
                presets.append(default)
            else:
                position = presets.index(active)
                for number, kind, value in default:
                    active = wire_set(active, number, kind, value)
                presets[position] = active
            altered = True
        if altered:
            fields = [row for row in fields if row[0] != 8] + [(8, 2, wire_encode(preset)) for preset in presets]
            connection.execute("UPDATE main.characters SET character_blob=? WHERE player_id=? AND character_id=?",
                               (wire_encode(fields), pid, cid))
            changed += 1
    return changed


def convert_dungeon_progress(connection, resources):
    changed, character_ids, abyss_ids = 0, None, None
    for pid, did, blob in connection.execute("SELECT player_id,dungeon_id,dungeon_blob FROM main.dungeons"):
        if abyss_ids is None:
            abyss_ids = {group["dungeon_i_d"] for row in resources.rows("Abyss", "abyss_stage")
                         for group in row.get("abyss_stage_group_info") or () if group.get("dungeon_i_d")}
            character_ids = {row["i_d"] for row in resources.rows("Character", "character") if row.get("i_d")}
        if did not in abyss_ids:
            continue
        fields, altered = wire_fields(blob), False
        for number in (11, 12, 13):
            value = wire_get(fields, number)
            if value in character_ids:
                packed = (value // 100000) | (((value // 1000) % 10) << 4) | ((value % 10) << 8)
                fields = wire_set(fields, number, 0, packed)
                altered = True
        if altered:
            connection.execute("UPDATE main.dungeons SET dungeon_blob=? WHERE player_id=? AND dungeon_id=?",
                               (wire_encode(fields), pid, did))
            changed += 1
    return changed


def convert_boss_rush(connection, resources):
    changed, stages, seasons = 0, None, None
    for pid, sid, blob in connection.execute("SELECT player_id,season_id,info_blob FROM main.boss_rush_info"):
        if stages is None:
            stages = {row["i_d"]: row for row in resources.rows("BossRush", "boss_rush_stage") if row.get("i_d")}
            seasons = {row["i_d"]: row for row in resources.rows("BossRush", "boss_rush_season") if row.get("i_d")}
        groups = stages.get(seasons.get(sid, {}).get("season_stage"), {}).get("boss_rush_stage_group_info") or ()
        fields = wire_fields(blob)
        known = set()
        for number, kind, value in fields:
            if number != 5 or kind != 2:
                continue
            stage = wire_fields(value)
            index = wire_get(stage, 1)
            known.add(index)
            if wire_get(stage, 3):
                if not 0 <= index < len(groups):
                    raise ValueError(f"联合演算关卡无配置：玩家{pid}，赛季{sid}，关卡{index}")
                did = groups[index]["dungeon_i_d"]
                row = connection.execute("SELECT dungeon_blob FROM main.dungeons WHERE player_id=? AND dungeon_id=?", (pid, did)).fetchone()
                dungeon = wire_fields(row[0]) if row else [(1, 0, did)]
                if not wire_get(dungeon, 5):
                    dungeon = wire_set(dungeon, 5, 0, 1)
                    connection.execute("INSERT INTO main.dungeons VALUES(?,?,?) ON CONFLICT(player_id,dungeon_id) "
                                       "DO UPDATE SET dungeon_blob=excluded.dungeon_blob", (pid, did, wire_encode(dungeon)))
                    changed += 1
        missing = set(range(len(groups))) - known
        if missing:
            fields.extend((5, 2, wire_encode([(1, 0, index)])) for index in sorted(missing))
            connection.execute("UPDATE main.boss_rush_info SET info_blob=? WHERE player_id=? AND season_id=?",
                               (wire_encode(fields), pid, sid))
            changed += 1
    return changed


def convert_expressions(connection, resources, fallback):
    changed, pending = 0, []
    conditions = {row["i_d"]: row for row in resources.rows("Achieve", "achieve") if row.get("i_d")}
    items, achieves, acquisitions = {}, {}, {}
    for row in resources.rows("Chat", "chat_emotion"):
        if not row.get("i_d"):
            continue
        condition = conditions.get(row.get("achieve_condition_i_d"), {})
        params, needed = condition.get("param") or (), condition.get("count_param", 0)
        if condition.get("new_achieve_condition") != 2 or len(params) != 1 or needed <= 0:
            continue
        items.setdefault(params[0], []).append((row["i_d"], needed))
        achieves.setdefault(condition["i_d"], []).append((row["i_d"], needed))
        if needed == 1:
            acquisitions.setdefault(str(params[0]), []).append(row["i_d"])

    def flush():
        nonlocal changed
        if pending:
            changed += connection.executemany(
                "INSERT INTO main.claimed_rewards(player_id,system,key,claim_time) VALUES(?,?,?,?) "
                "ON CONFLICT(player_id,system,key) DO NOTHING", pending,
            ).rowcount
            pending.clear()

    def register(pid, ids):
        pending.extend((pid, "chat_expression", str(eid), fallback) for eid in ids)
        if len(pending) >= 1000:
            flush()

    for table, column, blob_column, specs in (("items", "item_id", "item_detail_blob", items),
                                             ("achieve", "achieve_id", "achieve_blob", achieves)):
        if not specs:
            continue
        placeholders = ','.join('?' for _ in specs)
        for pid, identity, blob in connection.execute(
            f"SELECT player_id,{column},{blob_column} FROM main.{table} WHERE {column} IN ({placeholders})", tuple(specs),
        ):
            fields = wire_fields(blob)
            if table == "items":
                main = wire_fields(wire_get(fields, 1, b""))
                fields = wire_fields(wire_get(main, 5, b""))
            count = wire_get(fields, 2)
            if table == "items" and count >= 1 << 63:
                continue
            register(pid, (eid for eid, needed in specs[identity] if count >= needed))
    if acquisitions:
        placeholders = ','.join('?' for _ in acquisitions)
        for pid, key in connection.execute(
            f"SELECT player_id,key FROM main.claimed_rewards WHERE system='got_ids' AND key IN ({placeholders})",
            tuple(acquisitions),
        ):
            register(pid, acquisitions[key])
    flush()
    return changed


def convert_embedded_records(connection, resource_dir, fallback):
    resources = Resources(resource_dir)
    existing = tables(connection)
    counts = {}
    for name, function in (("characters", convert_characters), ("dungeons", convert_dungeon_progress),
                           ("boss_rush_info", convert_boss_rush)):
        if name in existing:
            counts[name] = function(connection, resources)
    if "treasure_box" in existing:
        counts["treasure_box"] = convert_treasure_boxes(connection, resources, fallback)
    if {"items", "achieve", "claimed_rewards"} <= existing.keys():
        counts["chat_expression"] = convert_expressions(connection, resources, fallback)
    return counts


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def read_schema(path=SCHEMA_PATH):
    """读取静态建表字符串，不导入服务器，也不执行 Python 文件。"""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SCHEMA" for target in statement.targets
        ):
            schema = ast.literal_eval(statement.value)
            if isinstance(schema, str) and schema.strip():
                return schema
    raise ValueError("建表文件必须包含字符串常量 SCHEMA")


def tables(connection, namespace="main"):
    return dict(connection.execute(
        f"SELECT name,sql FROM {namespace}.sqlite_schema "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ))


def columns(connection, table, namespace="main"):
    return connection.execute(f"PRAGMA {namespace}.table_info({identifier(table)})").fetchall()


def validate(connection, namespace="main", *, foreign_keys=True):
    if connection.execute(f"PRAGMA {namespace}.integrity_check").fetchall() != [("ok",)]:
        raise ValueError(f"{namespace} 数据库完整性检查失败")
    if foreign_keys:
        violations = connection.execute(f"PRAGMA {namespace}.foreign_key_check").fetchmany(5)
        if violations:
            raise ValueError(f"{namespace} 数据库存在外键错误：{violations}")


def conversion_plan(connection):
    old_tables, new_tables = tables(connection, "old"), tables(connection)
    plan = []
    for table in sorted(old_tables.keys() | new_tables.keys()):
        old_columns = {row[1]: row for row in columns(connection, table, "old")} if table in old_tables else {}
        new_columns = {row[1]: row for row in columns(connection, table)} if table in new_tables else {}
        rows = connection.execute(f"SELECT COUNT(*) FROM old.{identifier(table)}").fetchone()[0] if table in old_tables else 0
        reset_daily = table == "garden_like_daily" and bool(old_columns) and "target_player_id" not in old_columns
        if reset_daily and set(old_columns) != {"player_id", "day", "used"}:
            raise ValueError(f"无法识别 garden_like_daily 的列：{tuple(old_columns)}")
        action = ("new" if table not in old_tables else "removed" if table not in new_tables
                  else "reset_daily_quota" if reset_daily else "copy")
        shared = [name for name in new_columns if name in old_columns]
        added = [name for name in new_columns if name not in old_columns]
        if action == "copy" and rows:
            missing = [name for name in added if new_columns[name][3] and new_columns[name][4] is None
                       and not (table == "achievement_completions" and name == "finish_time")]
            if missing or not shared:
                raise ValueError(f"{table} 含 {rows} 行，但无法补齐必要列：{missing or added}")
        plan.append(dict(table=table, action=action, rows=rows, columns=shared,
                         added_columns=added, removed_columns=[name for name in old_columns if name not in new_columns]))
    return plan


def completion_time_expression(connection, fallback):
    old_tables = tables(connection, "old")
    if "claimed_rewards" in old_tables:
        names = {row[1] for row in columns(connection, "claimed_rewards", "old")}
        if {"player_id", "system", "key", "claim_time"} <= names:
            return (
                "COALESCE((SELECT MIN(c.claim_time) FROM old.claimed_rewards c "
                "WHERE c.player_id=s.player_id AND c.system='achieve_one' "
                "AND c.key=CAST(s.achieve_id AS TEXT) AND c.claim_time>0),"
                + str(fallback) + ")"
            )
    return str(fallback)


def merge_garden_totals(connection):
    old_tables = tables(connection, "old")
    if "players" not in old_tables or "garden_info" not in tables(connection):
        return 0
    names = {row[1] for row in columns(connection, "players", "old")}
    if "garden_like_num" not in names:
        return 0
    for namespace, table, field in (("old", "players", "garden_like_num"), ("main", "garden_info", "like_num")):
        invalid = connection.execute(
            f"SELECT COUNT(*) FROM {namespace}.{table} WHERE {field} IS NOT NULL "
            f"AND (typeof({field})!='integer' OR {field}<0)"
        ).fetchone()[0]
        if invalid:
            raise ValueError(f"{table}.{field} 含 {invalid} 条无效累计值")
    connection.execute(
        "INSERT INTO main.garden_info(player_id,like_num) "
        "SELECT p.player_id,COALESCE(p.garden_like_num,0) FROM old.players p "
        "WHERE NOT EXISTS(SELECT 1 FROM main.garden_info g WHERE g.player_id=p.player_id)"
    )
    result = connection.execute(
        "UPDATE main.garden_info SET like_num=MAX(COALESCE(like_num,0),"
        "COALESCE((SELECT p.garden_like_num FROM old.players p WHERE p.player_id=garden_info.player_id),0))"
    )
    return result.rowcount


def preserve_sequences(connection):
    if not connection.execute("SELECT 1 FROM old.sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return
    for table, sql in tables(connection).items():
        if "AUTOINCREMENT" not in sql.upper():
            continue
        row = connection.execute("SELECT seq FROM old.sqlite_sequence WHERE name=?", (table,)).fetchone()
        if row is None:
            continue
        current = connection.execute("SELECT seq FROM main.sqlite_sequence WHERE name=?", (table,)).fetchone()
        if current is None:
            connection.execute("INSERT INTO main.sqlite_sequence(name,seq) VALUES(?,?)", (table, row[0]))
        elif row[0] > current[0]:
            connection.execute("UPDATE main.sqlite_sequence SET seq=? WHERE name=?", (row[0], table))


def copy_rows(connection, plan, fallback):
    copied, completion_fallbacks = 0, 0
    for entry in plan:
        if entry["action"] != "copy" or not entry["rows"]:
            continue
        table = entry["table"]
        # SCHEMA含注册UID占位行；已有表以来源记录为准，不能与新库种子冲突。
        connection.execute(f"DELETE FROM main.{identifier(table)}")
        names = list(entry["columns"])
        expressions = ["s." + identifier(name) for name in names]
        if table == "achievement_completions" and "finish_time" in entry["added_columns"]:
            names.append("finish_time")
            expressions.append(completion_time_expression(connection, fallback))
            completion_fallbacks += entry["rows"]
        connection.execute(
            f"INSERT INTO main.{identifier(table)} ({','.join(map(identifier, names))}) "
            f"SELECT {','.join(expressions)} FROM old.{identifier(table)} s"
        )
        actual = connection.execute(f"SELECT COUNT(*) FROM main.{identifier(table)}").fetchone()[0]
        if actual != entry["rows"]:
            raise ValueError(f"{table} 转换前后行数不一致：{entry['rows']} -> {actual}")
        copied += actual
    merged_gardens = merge_garden_totals(connection)
    preserve_sequences(connection)
    return dict(copied_rows=copied, merged_gardens=merged_gardens,
                recovered_completion_times=completion_fallbacks)


def convert(database, output=None, *, dry_run=False, schema_path=SCHEMA_PATH, completion_time=None,
            resource_dir=ROOT / "resources" / "data"):
    """新文件经约束及完整性检查后才发布；失败、只读检查均不改原库。"""
    database = Path(database).resolve()
    output = Path(output).resolve() if output is not None else database.with_name(database.stem + ".converted" + database.suffix)
    if not database.is_file():
        raise ValueError(f"数据库不存在：{database}")
    if output == database:
        raise ValueError("输出必须是新文件，不能覆盖原库")
    if output.exists():
        raise ValueError(f"输出已存在：{output}")
    fallback = int(time.time()) if completion_time is None else int(completion_time)
    if fallback <= 0:
        raise ValueError("缺失成就时间的补充值必须是正数秒级时间戳")
    schema = read_schema(schema_path)
    report = dict(database=str(database), output=str(output), dry_run=dry_run,
                  completion_time_fallback=fallback)
    # 只读检查只在内存创建空结构；实际数据用SQL复制，不加载进Python内存。
    if dry_run:
        with closing(sqlite3.connect(":memory:", uri=True)) as connection:
            connection.executescript(schema)
            connection.execute("ATTACH DATABASE ? AS old", (database.as_uri() + "?mode=ro",))
            connection.execute("BEGIN")
            validate(connection, "old", foreign_keys=False)
            report["tables"] = conversion_plan(connection)
            connection.rollback()
        return report
    if not output.parent.is_dir():
        raise ValueError(f"输出目录不存在：{output.parent}")
    with tempfile.TemporaryDirectory(prefix=".ofps-convert-", dir=output.parent) as directory:
        staged = Path(directory) / "player.db"
        with closing(sqlite3.connect(staged, uri=True)) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.executescript(schema)
            connection.execute("ATTACH DATABASE ? AS old", (database.as_uri() + "?mode=ro",))
            connection.execute("BEGIN")
            validate(connection, "old", foreign_keys=False)
            report["tables"] = conversion_plan(connection)
            report.update(copy_rows(connection, report["tables"], fallback))
            report["converted_records"] = convert_embedded_records(connection, resource_dir, fallback)
            validate(connection)
            connection.commit()
            connection.execute("DETACH DATABASE old")
        # link是独占发布：即使转换期间出现同名文件，也不会覆盖它。
        os.link(staged, output)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="来源数据库")
    parser.add_argument("--output", type=Path, help="输出新库，默认 <来源名>.converted.db")
    parser.add_argument("--dry-run", action="store_true", help="只检查表和列差异，不创建输出库")
    parser.add_argument("--completion-time", type=int, help="旧成就缺失时间且没有领奖时间时使用的秒级时间戳，默认转换时刻")
    parser.add_argument("--resources", type=Path, default=ROOT / "resources" / "data", help="匹配当前实现的JSON资源目录")
    args = parser.parse_args(argv)
    try:
        result = convert(args.db, args.output, dry_run=args.dry_run, completion_time=args.completion_time,
                         resource_dir=args.resources)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"转换失败：{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
