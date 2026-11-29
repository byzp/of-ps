import contextlib
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from network.msg_id import MsgId
from proto.net_pb2 import ChangeChatChannelReq, ChangeChatChannelRsp, FishingReq, ItemDetail, StatusCode
import handlers.ChangeChatChannel as change_chat
import handlers.Fishing as fishing
from server import session_state
from utils import mail_rewards
import utils.db as db


def make_session(player_id=1):
    return SimpleNamespace(
        player_id=player_id,
        session_generation=123,
        drop_items={},
        drop_lock=threading.RLock(),
        temp_pack=[],
        dungeon=[0, 0, 0, -1],
        dungeon_token="",
        chat_channel_id=1,
        fishing=False,
        fishing_token="",
        fishing_cost=None,
        fishing_finish_at=0.0,
        fishing_fish_id=0,
        fishing_fish_info=None,
        running=True,
        sent=[],
        send=lambda msg_id, message, packet_id=0: None,
    )


class SessionStateTests(unittest.TestCase):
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

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()

    def test_roundtrip_restores_drops_temp_pack_dungeon_and_fishing(self):
        session = make_session()
        item = ItemDetail()
        item.main_item.item_id = 1001
        item.main_item.base_item.num = 2
        blob = item.SerializeToString()
        session.drop_items = {7: [blob]}
        session.temp_pack = [(99, blob)]
        session.dungeon = [1001, 1234.5, 2, 0]
        session.dungeon_token = "run-token"
        session.chat_channel_id = 5
        session.fishing = True
        session.fishing_token = "fish-token"
        session.fishing_cost = (11, 3)
        session.fishing_finish_at = 9999.0
        session.fishing_fish_id = 2001
        session.fishing_fish_info = {"i_d": 2001}
        session_state.save(session)

        restored_session = make_session()
        record = session_state.restore(restored_session)
        self.assertEqual(record["fishing_token"], "fish-token")
        self.assertEqual(restored_session.drop_items, {7: [blob]})
        self.assertEqual(restored_session.temp_pack, [(99, blob)])
        self.assertEqual(restored_session.dungeon, [1001, 1234.5, 2, 0])
        self.assertEqual(restored_session.dungeon_token, "run-token")
        self.assertEqual(restored_session.chat_channel_id, 5)
        self.assertTrue(restored_session.fishing)
        self.assertEqual(restored_session.fishing_cost, (11, 3))

    def test_staged_drop_save_does_not_mutate_session_before_commit(self):
        session = make_session()
        session.drop_items = {1: [b"old"]}
        session_state.save(session, drop_items={1: [b"old"], 2: [b"new"]})
        self.assertEqual(session.drop_items, {1: [b"old"]})
        restored = make_session()
        session_state.restore(restored)
        self.assertEqual(restored.drop_items, {1: [b"old"], 2: [b"new"]})

    def test_chat_channel_change_persists_before_memory_and_response(self):
        session = make_session()
        sent = []
        session.send = lambda msg_id, message, packet_id=0: sent.append((msg_id, message, packet_id))
        with patch("handlers.ChangeChatChannel._sd.get_session", return_value=[]):
            change_chat.Handler().handle(
                session, ChangeChatChannelReq(channel_id=5).SerializeToString(), 7
            )
        self.assertEqual(session.chat_channel_id, 5)
        self.assertEqual(session_state.load(1)["chat_channel_id"], 5)
        self.assertEqual(sent[0][0], MsgId.ChangeChatChannelRsp)
        self.assertEqual(sent[0][1].channel_id, 5)

    def test_chat_channel_save_failure_keeps_previous_channel(self):
        session = make_session()
        sent = []
        session.send = lambda msg_id, message, packet_id=0: sent.append((msg_id, message, packet_id))
        with patch.object(session_state, "save", side_effect=RuntimeError("disk")):
            with self.assertRaisesRegex(RuntimeError, "disk"):
                change_chat.Handler().handle(
                    session, ChangeChatChannelReq(channel_id=5).SerializeToString(), 7
                )
        self.assertEqual(session.chat_channel_id, 1)
        self.assertEqual(sent, [])

    def test_chat_channel_zero_is_rejected(self):
        session = make_session()
        sent = []
        session.send = lambda msg_id, message, packet_id=0: sent.append((msg_id, message, packet_id))
        change_chat.Handler().handle(
            session, ChangeChatChannelReq(channel_id=0).SerializeToString(), 7
        )
        self.assertEqual(session.chat_channel_id, 1)
        self.assertEqual(sent[0][1].status, StatusCode.StatusCode_CHAT_CHANNEL_NOT_EXIST)

    def test_malformed_state_is_rejected(self):
        self.store[(1, session_state.NAMESPACE, session_state.STATE_KEY)] = b"not-json"
        with self.assertRaises(session_state.SessionStateError):
            session_state.load(1)

    def test_oversized_state_is_rejected(self):
        self.store[(1, session_state.NAMESPACE, session_state.STATE_KEY)] = b" " * (
            session_state.MAX_STATE_BYTES + 1
        )
        with self.assertRaises(session_state.SessionStateError):
            session_state.load(1)

    def test_fishing_finish_save_failure_keeps_in_memory_booking(self):
        session = make_session()
        session.fishing = True
        session.fishing_token = "token"
        session.fishing_cost = (11, 1)
        session_state.save(session)
        with patch.object(fishing.item_mgr, "player_lock", return_value=threading.RLock()), patch.object(
            fishing.item_mgr, "grant_items"
        ), patch.object(session_state, "save", side_effect=RuntimeError("save failed")):
            with self.assertRaises(RuntimeError):
                fishing.Handler._finish(session, "token", 0, None)
        self.assertTrue(session.fishing)
        self.assertEqual(session.fishing_token, "token")

    def test_resume_rotates_token_and_old_timer_cannot_settle(self):
        session = make_session()
        session.fishing = True
        session.fishing_token = "old-token"
        session.fishing_cost = (11, 1)
        session.fishing_finish_at = 9999999999.0
        session_state.save(session)
        timer = Mock()
        with patch.object(fishing.threading, "Timer", return_value=timer):
            fishing.Handler.resume(session)
        self.assertNotEqual(session.fishing_token, "old-token")
        self.assertEqual(
            session_state.load(session.player_id)["fishing_token"],
            session.fishing_token,
        )
        with patch.object(fishing.item_mgr, "grant_items") as grant:
            fishing.Handler._finish(session, "old-token", 0, None)
        grant.assert_not_called()
        self.assertTrue(session.fishing)

    def test_drop_recovery_save_failure_preserves_in_memory_drops(self):
        session = make_session()
        item = ItemDetail()
        item.main_item.item_id = 1001
        item.main_item.base_item.num = 1
        session.drop_items = {1: [item.SerializeToString()]}
        with patch.object(mail_rewards, "send_mail", return_value=SimpleNamespace()), patch.object(
            session_state, "save", side_effect=RuntimeError("save failed")
        ):
            with self.assertRaises(RuntimeError):
                mail_rewards.recover_drops(session)
        self.assertEqual(session.drop_items, {1: [item.SerializeToString()]})

    def test_fishing_cast_persists_resumable_booking(self):
        session = make_session()
        timer = Mock()
        with patch.object(fishing, "_fishing_level", return_value=1), patch.object(
            fishing, "_validated_cast", return_value=(11, 1, [], [])
        ), patch.object(
            fishing.item_mgr, "consume_items", return_value=True
        ), patch.object(
            fishing.item_mgr, "player_lock", return_value=threading.RLock()
        ), patch.object(
            fishing.random, "randint", return_value=3
        ), patch.object(
            fishing.random, "random", return_value=1
        ), patch.object(
            fishing.threading, "Timer", return_value=timer
        ):
            fishing.Handler().handle(session, FishingReq().SerializeToString(), 1)
        self.assertTrue(session.fishing)
        restored = make_session()
        session_state.restore(restored)
        self.assertTrue(restored.fishing)
        self.assertEqual(restored.fishing_token, session.fishing_token)
        self.assertGreater(restored.fishing_finish_at, 0)


if __name__ == "__main__":
    unittest.main()
