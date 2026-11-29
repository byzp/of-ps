#!/usr/bin/env python3
"""为旧存档的聊天记录添加头像框字段；运行前保存并关闭服务器。

自动备份数据库后原地转换，可重复执行。旧消息未保存过头像框，新增字段
保持默认0，不用玩家当前头像框伪造历史外观。原有消息和其他存档数据保留。
仅依赖Python标准库，不导入服务器或初始化其他数据库表。
"""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]
OLD_COLUMNS = (
    "id", "chat_type", "pair_low", "pair_high", "scene_id", "channel_id",
    "player_id", "head", "badge", "name", "text", "expression", "send_time",
)
NEW_COLUMNS = (*OLD_COLUMNS, "avatar_frame")


def table_version(connection):
    """识别本次修改前后的表结构，拒绝缺表或未知结构。"""
    rows = connection.execute("PRAGMA table_info(chat_messages)").fetchall()
    columns = tuple(row[1] for row in rows)
    primary_key = tuple(row[1] for row in sorted(rows, key=lambda row: row[5]) if row[5])
    if primary_key == ("id",):
        if columns == OLD_COLUMNS:
            return "old"
        if columns == NEW_COLUMNS and rows[-1][2:5] == ("INTEGER", 1, "0"):
            return "new"
    raise ValueError(f"Unsupported chat_messages schema: {columns}, primary key: {primary_key}")


def migrate(database, *, dry_run=False):
    """备份并转换旧聊天表；检查模式及已转换数据库均不写入。"""
    database = Path(database).resolve()
    if not database.is_file():
        raise ValueError(f"Database does not exist: {database}")
    mode = "ro" if dry_run else "rw"
    with closing(sqlite3.connect(database.as_uri() + f"?mode={mode}", uri=True, timeout=10)) as connection:
        connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        try:
            version = table_version(connection)
            rows = connection.execute("SELECT count(*) FROM chat_messages").fetchone()[0]
            result = {"database": database, "version": version, "rows": rows, "backup": None}
            if version == "new" or dry_run:
                connection.rollback()
                return result
            backup = database.with_name(
                database.name + ".chat-appearance-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".bak"
            )
            with backup.open("xb"):
                pass
            # 使用独立只读连接备份，包含WAL已提交数据，且不阻塞当前写事务。
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(backup)) as destination:
                    source.backup(destination)
                    if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise ValueError(f"Backup validation failed: {backup}")
            connection.execute(
                "ALTER TABLE chat_messages ADD COLUMN avatar_frame INTEGER NOT NULL DEFAULT 0"
            )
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
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "player.db",
                        help="Database path (default: data/player.db)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Inspect only; do not convert or create a backup")
    args = parser.parse_args()
    try:
        result = migrate(args.db, dry_run=args.dry_run)
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"Conversion failed: {error}\n")
    print(f"Database: {result['database']}")
    if result["version"] == "new":
        print(f"Already converted; preserved all {result['rows']} chat messages.")
    elif args.dry_run:
        print(f"Old schema: will add avatar_frame and preserve all {result['rows']} chat messages.")
    else:
        print(f"Backup: {result['backup']}")
        print(f"Converted; preserved all {result['rows']} chat messages and all other tables.")
        print("Existing messages use avatar_frame=0; new messages preserve the sender's frame.")


if __name__ == "__main__":
    main()
