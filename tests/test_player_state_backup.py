import sqlite3

import pytest

from tools import player_state_backup as backup


SCHEMA = """
CREATE TABLE players(player_id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE player_kv(
    player_id INTEGER NOT NULL,
    ns TEXT NOT NULL,
    k TEXT NOT NULL,
    v BLOB NOT NULL,
    PRIMARY KEY(player_id, ns, k),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);
CREATE TABLE inventory(
    player_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY(player_id, item_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);
"""


def make_database(path, player_one=True):
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA)
    if player_one:
        connection.execute("INSERT INTO players VALUES(1, 'one')")
        connection.execute("INSERT INTO player_kv VALUES(1, 'profile', 'name', ?)", (b"one",))
        connection.execute("INSERT INTO inventory VALUES(1, 100, 3)")
    connection.execute("INSERT INTO players VALUES(2, 'two')")
    connection.execute("INSERT INTO inventory VALUES(2, 100, 9)")
    connection.commit()
    connection.close()


def test_export_verify_and_restore_drill(tmp_path):
    database = tmp_path / "player.db"
    artifact = tmp_path / "one.sqlite"
    make_database(database)
    manifest = backup.export_player(database, 1, artifact, confirm_stopped=True)
    assert backup.verify_player_backup(artifact) == manifest
    assert backup.restore_drill(database, artifact, 1) == manifest
    assert manifest["table_counts"]["players"] == 1
    assert manifest["table_counts"]["inventory"] == 1


def test_import_rejects_concurrent_change_without_mutating(tmp_path):
    database = tmp_path / "player.db"
    artifact = tmp_path / "one.sqlite"
    make_database(database)
    backup.export_player(database, 1, artifact, confirm_stopped=True)
    connection = sqlite3.connect(database)
    connection.execute("UPDATE inventory SET count=4 WHERE player_id=1")
    connection.commit()
    connection.close()
    with pytest.raises(ValueError, match="conflicts"):
        backup.import_player(database, artifact, 1, confirm_stopped=True)
    connection = sqlite3.connect(database)
    assert connection.execute("SELECT count FROM inventory WHERE player_id=1").fetchone()[0] == 4
    assert connection.execute("SELECT count FROM inventory WHERE player_id=2").fetchone()[0] == 9
    connection.close()


def test_import_allow_empty_restores_only_target_player(tmp_path):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    artifact = tmp_path / "one.sqlite"
    make_database(source)
    make_database(target, player_one=False)
    backup.export_player(source, 1, artifact, confirm_stopped=True)
    backup.import_player(target, artifact, 1, confirm_stopped=True, allow_empty=True)
    connection = sqlite3.connect(target)
    assert connection.execute("SELECT name FROM players WHERE player_id=1").fetchone()[0] == "one"
    assert connection.execute("SELECT count FROM inventory WHERE player_id=1").fetchone()[0] == 3
    assert connection.execute("SELECT count FROM inventory WHERE player_id=2").fetchone()[0] == 9
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    connection.close()


def test_corrupt_artifact_and_cross_player_rows_are_rejected(tmp_path):
    database = tmp_path / "player.db"
    artifact = tmp_path / "one.sqlite"
    make_database(database)
    backup.export_player(database, 1, artifact, confirm_stopped=True)
    original = artifact.read_bytes()
    artifact.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(ValueError):
        backup.verify_player_backup(artifact)
    artifact.write_bytes(original)
    connection = sqlite3.connect(artifact)
    connection.execute("INSERT INTO inventory VALUES(2, 100, 9)")
    connection.commit()
    connection.close()
    manifest_path = artifact.with_suffix(".manifest.json")
    import json
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifact_sha256"] = backup._file_sha256(artifact)
    manifest["artifact_bytes"] = artifact.stat().st_size
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="foreign_key|content|integrity"):
        backup.verify_player_backup(artifact)


def test_export_requires_stopped_confirmation_and_refuses_overwrite(tmp_path):
    database = tmp_path / "player.db"
    artifact = tmp_path / "one.sqlite"
    make_database(database)
    with pytest.raises(ValueError, match="confirm-stopped"):
        backup.export_player(database, 1, artifact, confirm_stopped=False)
    backup.export_player(database, 1, artifact, confirm_stopped=True)
    with pytest.raises(FileExistsError):
        backup.export_player(database, 1, artifact, confirm_stopped=True)
