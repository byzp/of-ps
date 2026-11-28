#!/usr/bin/env python3
"""只读审计数据库及源码中的键，不导入服务器、不调用 db.init、不输出字段值。"""

import argparse
import ast
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

from google.protobuf.message import DecodeError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from proto import net_pb2 as pb


KV_APIS = {"get_kv", "set_kv", "del_kv", "get_kv_ns", "get_kv_keys", "incr_kv"}


def literal(node, constants):
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id]
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return constants.get(ast.unparse(node))
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        values = [literal(item, constants) for item in node.elts]
        return values if all(value is not None for value in values) else None
    return None


def source_inventory():
    config_tree = ast.parse((ROOT / "config.py").read_text())
    config = {}
    for node in ast.walk(config_tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    config["Config." + target.id] = node.value.value
    db_tree = ast.parse((ROOT / "utils/db.py").read_text())
    db_functions = {node.name for node in db_tree.body if isinstance(node, ast.FunctionDef)}
    namespaces = defaultdict(list)
    handlers = []
    column_refs = []
    sql_refs = []
    api_errors = []
    table_refs = []
    resource_cache = {}
    files = sorted(path for directory in ("handlers", "utils", "server", "http_server", "network", "tools")
                   for path in (ROOT / directory).glob("*.py") if path != Path(__file__).resolve())
    for path in files:
        filename = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text())
        constants = dict(config)
        db_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                db_aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "utils.db")
            elif isinstance(node, ast.ImportFrom) and node.module == "utils":
                db_aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "db")
            elif isinstance(node, ast.Assign):
                value = literal(node.value, constants)
                if value is not None:
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            constants[target.id] = value
        for node in ast.walk(tree):
            ref = f"{filename}:{getattr(node, 'lineno', 0)}"
            if isinstance(node, ast.Call):
                function = node.func
                db_call = isinstance(function, ast.Attribute) and ast.unparse(function.value) in db_aliases
                name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ""
                local_db_call = path.name == "db.py" and isinstance(function, ast.Name)
                if db_call and name not in db_functions:
                    api_errors.append({"ref": ref, "function": name})
                if (db_call or local_db_call) and name in KV_APIS:
                    args = []
                    for arg in node.args:
                        if isinstance(arg, ast.Starred):
                            expanded = literal(arg.value, constants)
                            if isinstance(expanded, list):
                                args.extend(ast.Constant(value=value) for value in expanded)
                        else:
                            args.append(arg)
                    if len(args) >= 2:
                        namespace = literal(args[1], constants)
                        namespace = namespace if isinstance(namespace, str) else "<dynamic:" + ast.unparse(args[1]) + ">"
                        namespaces[namespace].append({"ref": ref, "api": name,
                            "scope": ast.unparse(args[0]), "key": ast.unparse(args[2]) if len(args) > 2 else "*"})
                if db_call and name in {"get_players_info", "set_players_info"} and len(node.args) > 1:
                    fields = literal(node.args[1], constants)
                    if isinstance(fields, str):
                        column_refs.append({"ref": ref, "fields": [field.strip() for field in fields.split(",")]})
                if name in {"execute", "executescript"} and node.args:
                    sql = literal(node.args[0], constants)
                    if isinstance(sql, str) and not re.search(r"\bCREATE\b", sql, re.I):
                        sql_refs.extend({"ref": ref, "table": table} for table in
                            re.findall(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_]+)", sql, re.I) if table.upper() != "SET")
            if isinstance(node, ast.ClassDef):
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name) and decorator.func.id == "packet_handler":
                        message = decorator.args[0]
                        if isinstance(message, ast.Attribute):
                            handlers.append({"file": filename, "message": message.attr,
                                "filename_matches": path.stem == message.attr.removesuffix("Req")})
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Subscript):
                parent = node.value
                if isinstance(parent.value, ast.Name) and parent.value.id == "res":
                    resource, table = literal(parent.slice, constants), literal(node.slice, constants)
                    if isinstance(resource, str) and isinstance(table, str):
                        if resource not in resource_cache:
                            resource_path = ROOT / "resources/data" / (resource + ".json")
                            resource_cache[resource] = json.loads(resource_path.read_text()) if resource_path.is_file() else {}
                        if table not in resource_cache[resource]:
                            table_refs.append({"ref": ref, "resource": resource, "table": table})
    return {"file_count": len(files), "namespaces": dict(sorted(namespaces.items())),
            "handlers": handlers, "invalid_db_apis": api_errors, "player_column_references": column_refs,
            "sql_table_references": sql_refs, "missing_resource_tables": table_refs}


def blob_key_checks(connection, tables):
    specs = {
        "characters": ("character_id", "character_blob", pb.Character, "character_id"),
        "items": ("item_id", "item_detail_blob", pb.ItemDetail, "main_item.item_id"),
        "items_s": ("instance_id", "item_detail_blob", pb.ItemDetail, None),
        "quests": ("quest_id", "quest_blob", pb.Quest, "quest_id"),
        "chapters": ("chapter_id", "chapter_blob", pb.Chapter, "chapter_id"),
        "achieve": ("achieve_id", "achieve_blob", pb.Achieve, "achieve_id"),
        "collections": ("item_id", "item_blob", pb.PBCollectionRewardData, "item_id"),
        "dungeons": ("dungeon_id", "dungeon_blob", pb.DungeonData, "dungeon_id"),
    }
    result = {}
    for table, (key, blob, message_type, field) in specs.items():
        if table not in tables:
            continue
        checked = mismatches = malformed = 0
        for stored_key, raw in connection.execute(f"SELECT {key}, {blob} FROM {table}"):
            checked += 1
            try:
                message = message_type.FromString(raw)
            except (TypeError, DecodeError):
                malformed += 1
                continue
            if field is None:
                which = message.main_item.WhichOneof("item")
                sub = getattr(message.main_item, which) if which else None
                embedded = getattr(sub, "instance_id", None)
            else:
                embedded = message
                for part in field.split("."):
                    embedded = getattr(embedded, part)
            mismatches += stored_key != embedded
        result[table] = {"checked": checked, "key_mismatches": mismatches, "malformed": malformed}
    if "life_info" in tables:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(life_info)")}
        if "life_type" in columns:
            checked = mismatches = 0
            for life_type, raw in connection.execute("SELECT life_type, life_blob FROM life_info"):
                checked += 1
                mismatches += pb.LifeBaseInfo.FromString(raw).life_type != life_type
            result["life_info"] = {"checked": checked, "key_mismatches": mismatches}
    return result


def inspect_database(path, source):
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("BEGIN")
        tables = {}
        for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            quoted = '"' + name.replace('"', '""') + '"'
            tables[name] = {
                "rows": connection.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0],
                "columns": [row[1] for row in connection.execute(f"PRAGMA table_info({quoted})")],
                "column_types": {row[1]: row[2] for row in connection.execute(f"PRAGMA table_info({quoted})")},
                "primary_key": [row[1] for row in sorted(connection.execute(f"PRAGMA table_info({quoted})"), key=lambda row: row[5]) if row[5]],
                "foreign_keys": [list(row) for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")],
                "indexes": [row[1] for row in connection.execute(f"PRAGMA index_list({quoted})")],
            }
        violations = Counter()
        for table, _, parent, foreign_key_id in connection.execute("PRAGMA foreign_key_check"):
            fk = next(row for row in tables[table]["foreign_keys"] if row[0] == foreign_key_id)
            violations[f"{table}.{fk[3]} -> {parent}.{fk[4]}"] += 1
        kv = {}
        for table in ("player_kv", "global_kv"):
            if table in tables:
                kv[table] = [{"namespace": row[0], "rows": row[1], "value_types": row[2]} for row in connection.execute(
                    f"SELECT ns, count(*), group_concat(distinct typeof(v)) FROM {table} GROUP BY ns ORDER BY ns")]
        columns = set(tables.get("players", {}).get("columns", ()))
        invalid_columns = [dict(ref, missing=[field for field in ref["fields"] if field != "*" and field not in columns])
                           for ref in source["player_column_references"] if any(field != "*" and field not in columns for field in ref["fields"])]
        return {"path": str(path.resolve()),
            "integrity": [row[0] for row in connection.execute("PRAGMA quick_check")], "tables": tables,
            "foreign_key_violations": dict(violations), "kv": kv, "blob_keys": blob_key_checks(connection, tables),
            "invalid_player_columns": invalid_columns,
            "missing_sql_tables": [ref for ref in source["sql_table_references"] if ref["table"] not in tables and ref["table"] not in {"sqlite_master", "sqlite_sequence"}]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "player.db")
    parser.add_argument("--output", type=Path, required=True, help="审计 JSON 路径，包含键的表达式，不包含存储值")
    args = parser.parse_args()
    source = source_inventory()
    database = inspect_database(args.db, source)
    args.output.write_text(json.dumps({"source": source, "database": database}, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"report": str(args.output), "tables": len(database["tables"]),
        "handlers": len(source["handlers"]), "literal_kv_namespaces": sum(not ns.startswith("<") for ns in source["namespaces"]),
        "integrity": database["integrity"], "foreign_key_violations": database["foreign_key_violations"],
        "filename_mismatches": [row for row in source["handlers"] if not row["filename_matches"]],
        "invalid_player_columns": database["invalid_player_columns"], "invalid_db_apis": source["invalid_db_apis"],
        "missing_resource_tables": source["missing_resource_tables"], "missing_sql_tables": database["missing_sql_tables"],
        "blob_key_mismatches": sum(row["key_mismatches"] for row in database["blob_keys"].values())}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
