#!/usr/bin/env python3
"""删除所有玩家库存中的被动能力道具（AbilityItem，类型23）。

运行前在服务端执行 save 并停服，清理完成后重新启动服务器。
按 resources/data/Item.json 的物品类型直接删除 items 记录，先自动备份。
仅依赖 Python 标准库，不导入服务器或初始化数据库。
"""

import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]
ITEM_CONFIG = ROOT / "resources" / "data" / "Item.json"
ABILITY_ITEM_TAG = 23  # EBagItemTag_AbilityItem


def ability_item_ids(item_config):
    resource = json.loads(Path(item_config).read_text(encoding="utf-8-sig"))
    if not isinstance(resource, dict) or not isinstance(resource.get("item"), dict):
        raise ValueError("Item.json 缺少 item 表")
    rows = resource["item"].get("datas")
    if not isinstance(rows, list):
        raise ValueError("Item.json 的 item.datas 必须是列表")
    ids = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Item.json 含无效物品行")
        if row.get("new_bag_item_tag") == ABILITY_ITEM_TAG:
            ids.add(int(row["i_d"]))
    if not ids:
        raise ValueError("Item.json 中没有被动能力道具配置")
    return sorted(ids)


def clean(database, *, dry_run=False, item_config=ITEM_CONFIG):
    """备份后删除全体玩家的被动能力物品记录，返回记录数及受影响玩家数。"""
    ids = ability_item_ids(item_config)
    database = Path(database).resolve()
    if not database.is_file():
        raise ValueError(f"数据库不存在：{database}")
    mode = "ro" if dry_run else "rw"
    with closing(sqlite3.connect(database.as_uri() + f"?mode={mode}", uri=True, timeout=10)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        try:
            columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(items)"))
            if columns != ("player_id", "item_id", "item_detail_blob"):
                raise ValueError(f"不支持的 items 表结构：{columns}")
            condition = "item_id IN (" + ",".join("?" for _ in ids) + ")"
            rows, players = connection.execute(
                "SELECT COUNT(*), COUNT(DISTINCT player_id) FROM items WHERE " + condition, ids
            ).fetchone()
            result = {"database": database, "rows": rows, "players": players, "backup": None}
            if dry_run or not rows:
                connection.rollback()
                return result

            backup = database.with_name(
                database.name + ".ability-items-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".bak"
            )
            with backup.open("xb"):
                pass
            # 独立只读连接备份已提交内容（包含 WAL）；当前写锁阻止期间的并发写入。
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(backup)) as destination:
                    source.backup(destination)
                    if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise ValueError(f"备份校验失败：{backup}")
            deleted = connection.execute("DELETE FROM items WHERE " + condition, ids).rowcount
            if deleted != rows:
                raise ValueError(f"删除数量与预期不符：{deleted} != {rows}")
            connection.commit()
            result["backup"] = backup
            return result
        except BaseException:
            connection.rollback()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "player.db",
                        help="数据库路径，默认 data/player.db")
    parser.add_argument("--dry-run", action="store_true", help="仅统计，不删除或创建备份")
    args = parser.parse_args()
    try:
        result = clean(args.db, dry_run=args.dry_run)
    except (ValueError, KeyError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"清理失败：{error}\n")
    print(f"数据库：{result['database']}")
    if result["backup"] is not None:
        print(f"备份：{result['backup']}")
    action = "预计删除" if args.dry_run else "已删除"
    print(f"{action} {result['rows']} 条被动能力物品记录，涉及 {result['players']} 名玩家。")


if __name__ == "__main__":
    main()
