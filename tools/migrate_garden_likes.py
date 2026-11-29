#!/usr/bin/env python3
"""一次性转换花园点赞每日额度表；运行前保存并关闭服务器。

旧表没有目标花园ID，无法还原每个花园的当日使用量，因此仅重置每日额度。
累计获赞及点赞记录保持原样，旧每日额度完整保存在自动生成的数据库备份中。
仅依赖Python标准库，不导入服务器或初始化其他数据库表。
"""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]
OLD_COLUMNS = ("player_id", "day", "used")
NEW_COLUMNS = ("player_id", "target_player_id", "day", "used")
CREATE_TABLE = """
CREATE TABLE garden_like_daily_new (
    player_id INTEGER NOT NULL,
    target_player_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    used INTEGER NOT NULL,
    PRIMARY KEY (player_id, target_player_id, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE,
    FOREIGN KEY (target_player_id) REFERENCES players(player_id) ON DELETE CASCADE
)
"""


def table_version(connection):
    """只接受本次修改前后的表形状，未知表结构直接报错。"""
    rows = connection.execute("PRAGMA table_info(garden_like_daily)").fetchall()
    columns = tuple(row[1] for row in rows)
    primary_key = tuple(row[1] for row in sorted(rows, key=lambda row: row[5]) if row[5])
    if columns == OLD_COLUMNS and primary_key == ("player_id", "day"):
        return "old"
    if columns == NEW_COLUMNS and primary_key == ("player_id", "target_player_id", "day"):
        return "new"
    raise ValueError(f"Unsupported garden_like_daily schema: {columns}, primary key: {primary_key}")


def migrate(database, *, dry_run=False):
    """返回处理结果；旧库自动备份并原地转换，新库不做任何修改。"""
    database = Path(database).resolve()
    if not database.is_file():
        raise ValueError(f"Database does not exist: {database}")
    mode = "ro" if dry_run else "rw"
    with closing(sqlite3.connect(database.as_uri() + f"?mode={mode}", uri=True, timeout=10)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        # 提前取得写锁；备份用独立只读连接，避免在写事务连接上执行backup挂起。
        connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        try:
            version = table_version(connection)
            rows = connection.execute("SELECT count(*) FROM garden_like_daily").fetchone()[0]
            result = {"database": database, "version": version, "rows": rows, "backup": None}
            if version == "new" or dry_run:
                connection.rollback()
                return result
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='garden_like_daily_new'"
            ).fetchone():
                raise ValueError("garden_like_daily_new already exists; inspect it before converting")
            backup = database.with_name(
                database.name + ".garden-likes-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".bak"
            )
            # 独占创建备份文件，绝不覆盖既有文件；SQLite backup也包含WAL已提交数据。
            with backup.open("xb"):
                pass
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(backup)) as destination:
                    source.backup(destination)
                    if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise ValueError(f"Backup validation failed: {backup}")
            connection.execute(CREATE_TABLE)
            connection.execute("DROP TABLE garden_like_daily")
            connection.execute("ALTER TABLE garden_like_daily_new RENAME TO garden_like_daily")
            if table_version(connection) != "new":
                raise ValueError("Converted table validation failed")
            connection.commit()
            result["backup"] = backup
            return result
        except BaseException:
            connection.rollback()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "player.db", help="Database path (default: data/player.db)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect only; do not convert or create a backup")
    args = parser.parse_args()
    try:
        result = migrate(args.db, dry_run=args.dry_run)
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"Conversion failed: {error}\n")
    print(f"Database: {result['database']}")
    if result["version"] == "new":
        print(f"Already converted; preserved all {result['rows']} daily records.")
    elif args.dry_run:
        print(f"Old schema: conversion will reset {result['rows']} daily quota records.")
    else:
        print(f"Backup: {result['backup']}")
        print(f"Converted; reset {result['rows']} daily quota records. Each garden has its own daily quota now.")
        print("Cumulative likes, like records and all other tables were preserved.")


if __name__ == "__main__":
    main()
