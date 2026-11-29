import contextlib
import itertools
import json
import threading
import unittest
from unittest.mock import patch

from proto.net_pb2 import Vector3
from server import mp_team
import utils.db as db


class MPTeamPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.patches = [
            patch.object(
                db,
                "get_kv",
                side_effect=lambda player, ns, key, default=None: self.store.get(
                    (player, ns, key), default
                ),
            ),
            patch.object(
                db,
                "set_kv",
                side_effect=lambda player, ns, key, value: self.store.__setitem__(
                    (player, ns, key), value
                ),
            ),
            patch.object(db, "transaction", side_effect=contextlib.nullcontext),
        ]
        for item in self.patches:
            item.start()
        mp_team._teams.clear()
        mp_team._player_team.clear()
        mp_team._id_iter = itertools.count(1)

    def tearDown(self):
        mp_team._teams.clear()
        mp_team._player_team.clear()
        mp_team._id_iter = itertools.count(1)
        for item in reversed(self.patches):
            item.stop()

    def test_json_snapshot_roundtrip_preserves_beacon_room_and_members(self):
        team = mp_team.create_team(1, "alpha", 2, 3, 101)
        position = Vector3()
        position.x = 1
        position.y = 2
        position.z = 3
        rotation = Vector3()
        rotation.x = 4
        rotation.y = 5
        rotation.z = 6
        team["beacon"] = {
            "status": 1,
            "position": position,
            "rotation": rotation,
            "scene_id": 7,
            "channel_id": 8,
            "owner_id": 1,
        }
        team["room"] = {
            "game_start_time": 1234,
            "ready": {1},
            "exited": {2},
            "fg_bytes": {1: b"fg-bytes"},
            "started": True,
            "ended": False,
            "run_id": "run-1",
        }
        mp_team._persist()
        raw = self.store[(0, "mp_teams", "snapshot")]
        self.assertIsInstance(raw, bytes)
        self.assertEqual(json.loads(raw)["version"], mp_team._SNAPSHOT_VERSION)

        mp_team._teams.clear()
        mp_team._player_team.clear()
        mp_team._restore()
        restored = mp_team.get_team(team["team_id"])
        self.assertEqual(restored["leader"], 1)
        self.assertEqual(restored["beacon"]["position"].x, 1)
        self.assertEqual(restored["room"]["ready"], {1})
        self.assertEqual(restored["room"]["exited"], {2})
        self.assertEqual(restored["room"]["fg_bytes"], {1: b"fg-bytes"})
        self.assertEqual(restored["room"]["run_id"], "run-1")
        self.assertEqual(mp_team.get_team_by_player(1)["team_id"], team["team_id"])

    def test_remove_member_persists_leader_transfer(self):
        team = mp_team.create_team(1, "alpha", 2, 3, 101)
        mp_team.join_team(team["team_id"], 2, 102)
        mp_team.remove_member(1)
        snapshot = json.loads(self.store[(0, "mp_teams", "snapshot")])
        stored_team = snapshot["teams"][0]
        self.assertEqual(stored_team["leader"], 2)
        self.assertNotIn("1", stored_team["members"])

    def test_corrupt_snapshot_is_rejected_without_restoring_partial_state(self):
        self.store[(0, "mp_teams", "snapshot")] = b"not-json"
        mp_team._restore()
        self.assertEqual(mp_team._teams, {})
        self.assertEqual(mp_team._player_team, {})


if __name__ == "__main__":
    unittest.main()
