import contextlib
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from proto.net_pb2 import ItemDetail, StatusCode
import handlers.Gather as gather
from utils import item_mgr
import utils.db as db


class GatherIntentTests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.grants = []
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
            patch.object(
                db,
                "del_kv",
                side_effect=lambda player, ns, key=None: self.store.pop(
                    (player, ns, key), None
                ),
            ),
            patch.object(db, "transaction", side_effect=contextlib.nullcontext),
            patch.object(item_mgr, "player_lock", return_value=threading.RLock()),
            patch.object(item_mgr, "grant_items", side_effect=self._grant),
        ]
        for item in self.patches:
            item.start()
        self.session = SimpleNamespace(
            player_id=1,
            session_generation=1,
            drop_items={},
            temp_pack=[],
            dungeon=[0, 0, 0, -1],
            dungeon_token="",
            fishing=False,
            fishing_token="",
            fishing_cost=None,
            fishing_finish_at=0.0,
            fishing_fish_id=0,
            fishing_fish_info=None,
            sent=[],
            send=lambda msg_id, message, packet_id=0: None,
        )

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()

    def _grant(self, player_id, rewards, rsp_items=None, pack_notice=None, session=None):
        self.grants.append(tuple(rewards))
        for item_id, count in rewards:
            item = ItemDetail()
            item.main_item.item_id = item_id
            item.main_item.base_item.num = count
            if rsp_items is not None:
                rsp_items.add().CopyFrom(item)
            if pack_notice is not None:
                pack_notice.items.add().CopyFrom(item)

    def intent(self):
        return {
            "status": "prepared",
            "token": "claim-token",
            "domain": "scene:1:channel:2:gather",
            "entity_id": 7,
            "scene_id": 1,
            "state_version": 0,
            "next_state_version": 1,
            "previous_state": {},
            "next_state": {"claim_token": "claim-token", "respawn_at": 100},
            "reward": [[1001, 2]],
            "group_id": 9,
            "gtype": 7,
            "limit": 10,
            "daily_key": "wood_num:1",
            "base_count": 0,
            "cooldown_until": 100,
        }

    def test_prepared_intent_completes_once_and_replays_original_response(self):
        point_key = "1:2:7"
        intent = self.intent()
        self.store[(1, gather.INTENT_NAMESPACE, point_key)] = json.dumps(intent).encode()
        self.store[(1, "gather_daily", intent["daily_key"])] = 0

        first = gather._complete_gather_intent(self.session, point_key)
        self.assertIsNotNone(first)
        self.assertEqual(first[0].status, StatusCode.StatusCode_OK)
        self.assertTrue(first[2])
        self.assertEqual(len(self.grants), 1)
        self.assertEqual(
            json.loads(self.store[(1, gather.INTENT_NAMESPACE, point_key)])["status"],
            "completed",
        )

        second = gather._complete_gather_intent(self.session, point_key)
        self.assertIsNotNone(second)
        self.assertEqual(second[0].SerializeToString(), first[0].SerializeToString())
        self.assertFalse(second[2])
        self.assertEqual(len(self.grants), 1)

    def test_recover_aborted_intent_reverts_only_its_own_claim(self):
        point_key = "1:2:7"
        intent = self.intent()
        intent["status"] = "aborted"
        self.store[(1, gather.INTENT_NAMESPACE, point_key)] = json.dumps(intent).encode()
        reverted = []

        def update_state(domain, entity_id, expected_version, value):
            reverted.append((domain, entity_id, expected_version, value))

        authority = SimpleNamespace(
            store=object(),
            state=lambda domain, entity_id: {
                "state_version": 1,
                "state": {"claim_token": "claim-token"},
            },
            update_state=update_state,
        )
        with patch.object(gather.entity_authority, "active", return_value=authority), patch.object(
            db, "get_kv_keys", return_value=[point_key]
        ):
            self.assertEqual(gather.recover_pending(self.session), 0)
        self.assertEqual(len(reverted), 1)
        self.assertNotIn((1, gather.INTENT_NAMESPACE, point_key), self.store)

    def test_recover_keeps_aborted_intent_when_revert_fails(self):
        point_key = "1:2:7"
        intent = self.intent()
        intent["status"] = "aborted"
        self.store[(1, gather.INTENT_NAMESPACE, point_key)] = json.dumps(intent).encode()

        def fail_revert(*args):
            raise gather.entity_authority.OwnershipError("cas failed")

        authority = SimpleNamespace(
            store=object(),
            state=lambda domain, entity_id: {
                "state_version": 1,
                "state": {"claim_token": "claim-token"},
            },
            update_state=fail_revert,
        )
        with patch.object(gather.entity_authority, "active", return_value=authority), patch.object(
            db, "get_kv_keys", return_value=[point_key]
        ):
            self.assertEqual(gather.recover_pending(self.session), 0)
        self.assertIn((1, gather.INTENT_NAMESPACE, point_key), self.store)

    def test_ensure_intent_state_retries_cas_after_crash_before_confirmation(self):
        intent = self.intent()
        state = {"state_version": 0, "state": {}}
        calls = []

        def update_state(domain, entity_id, expected_version, value):
            calls.append((domain, entity_id, expected_version, value))
            state["state_version"] = expected_version + 1
            state["state"] = value

        authority = SimpleNamespace(
            state=lambda domain, entity_id: dict(state),
            update_state=update_state,
        )
        self.assertTrue(gather._ensure_intent_state(authority, intent))
        self.assertEqual(len(calls), 1)
        self.assertTrue(gather._ensure_intent_state(authority, intent))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
