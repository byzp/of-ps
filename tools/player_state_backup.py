"""Offline per-player SQLite backup, conflict-checked import and restore drill."""

import argparse
import hashlib
import json
import os
import sqlite3
import struct
import tempfile
import time
from pathlib import Path

SCHEMA_VERSION = 1
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _tables(connection):
    return [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _columns(connection, table):
    return [row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})")]


def _player_tables(connection):
    return [table for table in _tables(connection) if "player_id" in _columns(connection, table)]


def _hash_value(digest, value):
    if value is None:
        encoded = b"N"
    elif isinstance(value, bytes):
        encoded = b"B" + value
    elif isinstance(value, str):
        encoded = b"S" + value.encode("utf-8")
    elif isinstance(value, int):
        encoded = b"I" + str(value).encode("ascii")
    elif isinstance(value, float):
        encoded = b"F" + struct.pack("!d", value)
    else:
        raise ValueError(f"unsupported SQLite value type: {type(value).__name__}")
    digest.update(struct.pack("!I", len(encoded)))
    digest.update(encoded)


def fingerprint_connection(connection, player_id):
    digest = hashlib.sha256()
    for table in _player_tables(connection):
        digest.update(b"T" + table.encode("utf-8"))
        columns = _columns(connection, table)
        order = ",".join(_quote(column) for column in columns)
        rows = connection.execute(
            f"SELECT * FROM {_quote(table)} WHERE player_id=? ORDER BY {order}",
            (player_id,),
        ).fetchall()
        digest.update(struct.pack("!I", len(rows)))
        for row in rows:
            for value in row:
                _hash_value(digest, value)
    return digest.hexdigest()


def _copy_player(source, target, player_id):
    source_tables = _player_tables(source)
    target_tables = _player_tables(target)
    if source_tables != target_tables:
        raise ValueError("backup and current database player tables differ")
    for table in source_tables:
        source_columns = _columns(source, table)
        target_columns = _columns(target, table)
        if source_columns != target_columns:
            raise ValueError(f"backup and current columns differ for {table}")
        rows = source.execute(
            f"SELECT * FROM {_quote(table)} WHERE player_id=?", (player_id,)
        ).fetchall()
        if rows:
            placeholders = ",".join("?" for _ in source_columns)
            target.executemany(
                f"INSERT INTO {_quote(table)} VALUES ({placeholders})", rows
            )


def create_player_artifact(snapshot_path, output_path, player_id):
    source = sqlite3.connect(f"file:{Path(snapshot_path).as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(output_path, isolation_level=None)
    try:
        source.execute("BEGIN")
        target.execute("BEGIN")
        for table in _player_tables(source):
            sql = source.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()[0]
            target.execute(sql)
        _copy_player(source, target, player_id)
        target.commit()
        source.rollback()
        counts = {
            table: target.execute(
                f"SELECT COUNT(*) FROM {_quote(table)} WHERE player_id=?", (player_id,)
            ).fetchone()[0]
            for table in _player_tables(target)
        }
        fingerprint = fingerprint_connection(target, player_id)
    finally:
        target.close()
        source.close()
    return counts, fingerprint


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path, value):
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def export_player(database_path, player_id, output_path, confirm_stopped):
    if not confirm_stopped:
        raise ValueError("export requires --confirm-stopped")
    if output_path.exists() or output_path.with_suffix(".manifest.json").exists():
        raise FileExistsError("backup output already exists")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_path.parent) as directory:
        snapshot = Path(directory) / "snapshot.db"
        source = sqlite3.connect(database_path)
        target = sqlite3.connect(snapshot)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        counts, fingerprint = create_player_artifact(snapshot, output_path, player_id)
    if output_path.stat().st_size > MAX_ARTIFACT_BYTES:
        output_path.unlink(missing_ok=True)
        raise ValueError("player backup exceeds size limit")
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "kind": "ofps-player-state-backup",
        "player_id": player_id,
        "created_at": time.time(),
        "base_fingerprint": fingerprint,
        "artifact_sha256": _file_sha256(output_path),
        "artifact_bytes": output_path.stat().st_size,
        "table_counts": counts,
    }
    _write_json(output_path.with_suffix(".manifest.json"), manifest)
    return manifest


def verify_player_backup(artifact_path, manifest_path=None):
    artifact_path = Path(artifact_path)
    manifest_path = Path(manifest_path or artifact_path.with_suffix(".manifest.json"))
    if artifact_path.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ValueError("player backup exceeds size limit")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != SCHEMA_VERSION
        or manifest.get("kind") != "ofps-player-state-backup"
        or not isinstance(manifest.get("player_id"), int)
        or isinstance(manifest.get("player_id"), bool)
        or manifest["player_id"] <= 0
        or not isinstance(manifest.get("base_fingerprint"), str)
        or len(manifest["base_fingerprint"]) != 64
        or manifest.get("artifact_sha256") != _file_sha256(artifact_path)
        or manifest.get("artifact_bytes") != artifact_path.stat().st_size
        or not isinstance(manifest.get("table_counts"), dict)
    ):
        raise ValueError("invalid player backup manifest")
    connection = sqlite3.connect(f"file:{artifact_path.as_posix()}?mode=ro", uri=True)
    try:
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("player backup failed integrity_check")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("player backup failed foreign_key_check")
        fingerprint = fingerprint_connection(connection, manifest["player_id"])
        counts = {}
        for table in _player_tables(connection):
            if connection.execute(
                f"SELECT COUNT(*) FROM {_quote(table)} WHERE player_id<>?",
                (manifest["player_id"],),
            ).fetchone()[0]:
                raise ValueError("player backup contains another player's rows")
            counts[table] = connection.execute(
                f"SELECT COUNT(*) FROM {_quote(table)} WHERE player_id=?",
                (manifest["player_id"],),
            ).fetchone()[0]
    finally:
        connection.close()
    if fingerprint != manifest["base_fingerprint"] or counts != manifest["table_counts"]:
        raise ValueError("player backup content does not match manifest")
    return manifest


def _apply_backup(connection, artifact_path, manifest, allow_empty):
    player_id = manifest["player_id"]
    current_fingerprint = fingerprint_connection(connection, player_id)
    if current_fingerprint != manifest["base_fingerprint"]:
        current_rows = sum(
            connection.execute(
                f"SELECT COUNT(*) FROM {_quote(table)} WHERE player_id=?", (player_id,)
            ).fetchone()[0]
            for table in _player_tables(connection)
        )
        if not (allow_empty and current_rows == 0):
            raise ValueError("current player state conflicts with backup base fingerprint")
    backup = sqlite3.connect(f"file:{Path(artifact_path).as_posix()}?mode=ro", uri=True)
    try:
        live_tables = _player_tables(connection)
        backup_tables = _player_tables(backup)
        if live_tables != backup_tables:
            raise ValueError("current database and backup player tables differ")
        for table in live_tables:
            if _columns(connection, table) != _columns(backup, table):
                raise ValueError(f"current database and backup columns differ for {table}")
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            for table in live_tables:
                connection.execute(
                    f"DELETE FROM {_quote(table)} WHERE player_id=?", (player_id,)
                )
            _copy_player(backup, connection, player_id)
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("restored database failed integrity_check")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("restored database failed foreign_key_check")
            if fingerprint_connection(connection, player_id) != manifest["base_fingerprint"]:
                raise ValueError("restored player fingerprint does not match backup")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    finally:
        backup.close()
        connection.execute("PRAGMA foreign_keys=ON")


def import_player(database_path, artifact_path, player_id, confirm_stopped, allow_empty=False):
    if not confirm_stopped:
        raise ValueError("import requires --confirm-stopped")
    manifest = verify_player_backup(artifact_path)
    if manifest["player_id"] != player_id:
        raise ValueError("backup player_id does not match --player-id")
    connection = sqlite3.connect(database_path, isolation_level=None)
    try:
        _apply_backup(connection, artifact_path, manifest, allow_empty)
    finally:
        connection.close()
    return manifest


def restore_drill(database_path, artifact_path, player_id):
    manifest = verify_player_backup(artifact_path)
    if manifest["player_id"] != player_id:
        raise ValueError("backup player_id does not match --player-id")
    with tempfile.TemporaryDirectory() as directory:
        target_path = Path(directory) / "drill.db"
        source = sqlite3.connect(database_path)
        target = sqlite3.connect(target_path)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        connection = sqlite3.connect(target_path, isolation_level=None)
        try:
            _apply_backup(connection, artifact_path, manifest, allow_empty=False)
            fingerprint = fingerprint_connection(connection, player_id)
        finally:
            connection.close()
    if fingerprint != manifest["base_fingerprint"]:
        raise ValueError("restore drill fingerprint mismatch")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("export", "verify", "import", "restore-drill"))
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--player-id", type=int, required=True)
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--confirm-stopped", action="store_true")
    parser.add_argument("--allow-empty", action="store_true")
    args = parser.parse_args()
    if args.player_id <= 0:
        parser.error("--player-id must be positive")
    if args.command == "export":
        if args.output is None:
            parser.error("export requires --output")
        result = export_player(
            args.database, args.player_id, args.output, args.confirm_stopped
        )
    else:
        if args.artifact is None:
            parser.error(f"{args.command} requires --artifact")
        if args.command == "verify":
            result = verify_player_backup(args.artifact)
        elif args.command == "import":
            result = import_player(
                args.database,
                args.artifact,
                args.player_id,
                args.confirm_stopped,
                args.allow_empty,
            )
        else:
            result = restore_drill(args.database, args.artifact, args.player_id)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
