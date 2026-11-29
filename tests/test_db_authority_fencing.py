import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from config import Config
from server import channel_state
import utils.db as db


class DatabaseAuthorityFencingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = Config.DB_PATH
        self.old_memory = Config.IN_MEMORY
        self.old_endpoint = Config.LOBBY_ETCD_ENDPOINT
        db.exit()
        Config.DB_PATH = self.tmp.name + "/player.db"
        Config.IN_MEMORY = False
        Config.LOBBY_ETCD_ENDPOINT = "http://127.0.0.1:2379"
        db.init()
        db.activate_authority("public", 1, "host-a", "a" * 32, 1)
        db.initialize_schema()
        db.db.execute(
            "INSERT INTO players(player_id, player_name) VALUES (?, ?)",
            (1, "p1"),
        )

    def tearDown(self):
        db.exit()
        Config.DB_PATH = self.old_path
        Config.IN_MEMORY = self.old_memory
        Config.LOBBY_ETCD_ENDPOINT = self.old_endpoint
        self.tmp.cleanup()

    def raise_fence(self, host_id, epoch):
        connection = sqlite3.connect(Config.DB_PATH, isolation_level=None)
        try:
            connection.execute(
                "UPDATE ofps_db_authority SET host_id=?, epoch=? WHERE singleton=1",
                (host_id, epoch),
            )
        finally:
            connection.close()

    def fence(self):
        return db.conn.execute(
            "SELECT channel_id, config_generation, host_id, incarnation, epoch "
            "FROM ofps_db_authority WHERE singleton=1"
        ).fetchone()

    def test_stale_connection_cannot_write_after_fence_advances(self):
        db.set_kv(1, "test", "before", b"ok")
        self.raise_fence("host-b", 2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
            db.set_kv(1, "test", "after", b"bad")
        self.assertIsNone(db.get_kv(1, "test", "after"))
        self.assertEqual(db.get_kv(1, "test", "before"), b"ok")

    def test_stale_channel_state_write_is_blocked(self):
        channel_state.set(1, "dice", "1:1", b"before")
        self.raise_fence("host-b", 2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
            channel_state.set(1, "dice", "1:1", b"after")
        self.assertEqual(channel_state.get(1, "dice", "1:1"), b"before")

    def test_stale_direct_connection_update_is_blocked(self):
        self.raise_fence("host-b", 2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
            db.conn.execute("UPDATE players SET player_name='bad' WHERE player_id=1")
        self.assertEqual(
            db.conn.execute("SELECT player_name FROM players WHERE player_id=1").fetchone()[0],
            "p1",
        )

    def test_all_stale_dml_variants_are_blocked(self):
        self.raise_fence("host-b", 2)
        statements = (
            "INSERT OR REPLACE INTO players(player_id, player_name) VALUES (1, 'bad')",
            "INSERT OR IGNORE INTO players(player_id, player_name) VALUES (1, 'ignored')",
            "UPDATE OR REPLACE players SET player_name='bad' WHERE player_id=1",
            "DELETE FROM players WHERE player_id=1",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
                    db.conn.execute(statement)
        self.assertEqual(
            db.conn.execute("SELECT player_name FROM players WHERE player_id=1").fetchone()[0],
            "p1",
        )

    def test_stale_write_rolls_back_explicit_transaction(self):
        self.raise_fence("host-b", 2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
            with db.transaction():
                db.set_kv(1, "test", "transaction", b"bad")
        self.assertFalse(db.conn.in_transaction)
        self.assertIsNone(db.get_kv(1, "test", "transaction"))

    def test_new_host_can_activate_higher_term_and_continue_writing(self):
        self.raise_fence("host-b", 2)
        db.activate_authority("public", 1, "host-b", "b" * 32, 2)
        db.set_kv(1, "test", "new-host", b"ok")
        self.assertEqual(db.get_kv(1, "test", "new-host"), b"ok")
        self.assertEqual(
            self.fence(), ("public", 1, "host-b", "b" * 32, 2)
        )

    def test_authority_cannot_move_backwards_or_change_scope(self):
        with self.assertRaises(ValueError):
            db.activate_authority("public", 1, "host-a", "a" * 32, 0)
        with self.assertRaisesRegex(RuntimeError, "backwards"):
            db.activate_authority("public", 1, "host-b", "b" * 32, 1)
        with self.assertRaisesRegex(RuntimeError, "scope"):
            db.activate_authority("other", 1, "host-b", "b" * 32, 2)
        with self.assertRaisesRegex(RuntimeError, "scope"):
            db.activate_authority("public", 2, "host-b", "b" * 32, 2)
        self.assertEqual(
            self.fence(), ("public", 1, "host-a", "a" * 32, 1)
        )

    def test_lower_term_is_rejected_after_fence_advances(self):
        self.raise_fence("host-b", 2)
        with self.assertRaisesRegex(RuntimeError, "backwards"):
            db.activate_authority("public", 1, "host-a", "a" * 32, 1)
        self.assertEqual(
            self.fence(), ("public", 1, "host-b", "a" * 32, 2)
        )

    def test_fence_row_cannot_be_deleted_or_downgraded_directly(self):
        connection = sqlite3.connect(Config.DB_PATH, isolation_level=None)
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot be deleted"):
                connection.execute("DELETE FROM ofps_db_authority")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "backwards"):
                connection.execute(
                    "UPDATE ofps_db_authority SET epoch=0 WHERE singleton=1"
                )
        finally:
            connection.close()

    def test_unactivated_or_deactivated_connection_fails_closed(self):
        db.deactivate_authority()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
            db.set_kv(1, "test", "inactive", b"bad")
        db.activate_authority("public", 1, "host-a", "a" * 32, 1)
        db.set_kv(1, "test", "active", b"ok")

    def test_same_host_new_incarnation_invalidates_previous_context(self):
        db.activate_authority("public", 1, "host-a", "b" * 32, 1)
        db.conn.execute(
            "UPDATE temp.ofps_authority_ctx SET incarnation=?",
            ("a" * 32,),
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stale database authority"):
            db.set_kv(1, "test", "old-incarnation", b"bad")
        db.activate_authority("public", 1, "host-a", "b" * 32, 1)
        db.set_kv(1, "test", "new-incarnation", b"ok")

    def test_activation_waits_for_existing_writer_and_then_advances(self):
        connection = sqlite3.connect(Config.DB_PATH, isolation_level=None)
        errors = []

        def activate():
            try:
                db.activate_authority("public", 1, "host-b", "b" * 32, 2)
            except Exception as error:
                errors.append(error)

        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR REPLACE INTO players(player_id, player_name) VALUES (1, 'prior')"
            )
            thread = threading.Thread(target=activate)
            thread.start()
            time.sleep(0.2)
            connection.commit()
            thread.join(timeout=5.0)
        finally:
            connection.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.fence()[4], 2)

    def test_activation_timeout_is_bounded_and_fails_closed(self):
        connection = sqlite3.connect(Config.DB_PATH, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                db.activate_authority(
                    "public", 1, "host-b", "b" * 32, 2, timeout=0.2
                )
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            connection.rollback()
            connection.close()
        self.assertEqual(self.fence()[4], 1)
        with self.assertRaises(ValueError):
            db.activate_authority(
                "public", 1, "host-b", "b" * 32, 2, timeout=float("nan")
            )

    def test_etcd_bootstrap_defers_application_schema_until_activation(self):
        db.exit()
        Config.DB_PATH = self.tmp.name + "/bootstrap.db"
        Config.LOBBY_ETCD_ENDPOINT = "http://127.0.0.1:2379"
        db.init()
        tables = {
            row[0]
            for row in db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        self.assertIn("ofps_db_authority", tables)
        self.assertNotIn("players", tables)
        with self.assertRaisesRegex(RuntimeError, "authority is not active"):
            db.initialize_schema()
        self.assertNotIn(
            "players",
            {
                row[0]
                for row in db.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            },
        )
        db.activate_authority("public", 1, "host-a", "a" * 32, 1)
        db.initialize_schema()
        self.assertIsNotNone(
            db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='players'"
            ).fetchone()
        )

    def test_no_etcd_mode_keeps_existing_database_behavior(self):
        db.exit()
        Config.LOBBY_ETCD_ENDPOINT = ""
        db.init()
        db.set_kv(1, "test", "single-host", b"ok")
        self.assertEqual(db.get_kv(1, "test", "single-host"), b"ok")

    def test_etcd_in_memory_configuration_is_rejected(self):
        with patch.object(Config, "IN_MEMORY", True):
            with self.assertRaisesRegex(ValueError, "IN_MEMORY=false"):
                Config.validate()
            with self.assertRaisesRegex(RuntimeError, "persistent SQLite"):
                db.activate_authority("public", 1, "host-a", "a" * 32, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
