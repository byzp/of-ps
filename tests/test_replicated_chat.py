import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import call, patch

from proto.net_pb2 import (
    ChatChannelType,
    ChatMsgData,
    ChatMsgNotice,
    SendChatMsgReq,
    SendChatMsgRsp,
    StatusCode,
)
from handlers.SendChatMsg import Handler, _append_chat_history_record, _chat_event_seq
from server import replicated_events, scene_data
from utils.metrics import metrics


class AllowingLimiter:
    def allow(self, name):
        return True


class FakeEventLog:
    def __init__(self, committed, applied=False, conflict=False):
        self.committed = committed
        self.applied = applied
        self.conflict = conflict
        self.payload = None
        self.response = SendChatMsgRsp(
            status=StatusCode.StatusCode_OK, text="hello"
        ).SerializeToString()
        self.append_args = None
        self.mark_args = None

    def append_once(self, *args, **kwargs):
        self.append_args = args
        self.fingerprint = kwargs.get("fingerprint")
        if self.conflict:
            raise replicated_events.EventConflictError("conflict")
        self.payload = args[-2]
        self.response = args[-1]
        return self.response, self.committed

    def recover_record(self, *args):
        return self.payload, self.response, self.applied

    def mark_applied(self, *args):
        self.mark_args = args
        self.applied = True
        return True


class ReplicatedChatTests(unittest.TestCase):
    def setUp(self):
        metrics.reset()
        self.sent = []
        self.session = SimpleNamespace(
            player_id=7,
            session_generation=8,
            avatar_id=1,
            badge_id=2,
            player_name="tester",
            scene_id=3,
            channel_id=4,
            chat_channel_id=5,
            rate_limiter=AllowingLimiter(),
            send=lambda msg_id, message, packet_id: self.sent.append(
                (msg_id, message, packet_id)
            ),
        )

    def tearDown(self):
        replicated_events.deactivate(self)
        metrics.reset()

    def run_handler(self, log):
        replicated_events.activate(log)
        request = SendChatMsgReq(
            type=ChatChannelType.ChatChannel_Default, text="hello"
        )
        with patch(
            "handlers.SendChatMsg.db.transaction",
            side_effect=lambda: nullcontext(),
        ), patch(
            "handlers.SendChatMsg.db.get_players_info", return_value=[0]
        ), patch(
            "handlers.SendChatMsg.db.get_kv", return_value=0
        ), patch(
            "handlers.SendChatMsg.db.set_kv"
        ), patch(
            "handlers.SendChatMsg.append_chat_history"
        ) as history, patch(
            "handlers.SendChatMsg.up_chat_msg", return_value=True
        ) as broadcast, patch(
            "handlers.SendChatMsg.social.player_locks"
        ):
            Handler().handle(self.session, request.SerializeToString(), 9)
        return broadcast, history

    def test_committed_chat_is_broadcast_and_marked_applied(self):
        log = FakeEventLog(committed=True)
        broadcast, history = self.run_handler(log)
        broadcast.assert_called_once()
        history.assert_called_once()
        self.assertTrue(log.applied)
        self.assertEqual(log.mark_args, log.append_args[:-2])
        self.assertEqual(log.append_args[-2], log.payload)
        self.assertEqual(log.append_args[3], "chat")
        self.assertEqual(log.append_args[4], 9)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][2], 9)

    def test_replayed_unapplied_chat_restores_side_effects(self):
        log = FakeEventLog(committed=False, applied=False)
        broadcast, history = self.run_handler(log)
        broadcast.assert_called_once()
        history.assert_called_once()
        self.assertTrue(log.applied)
        self.assertEqual(len(self.sent), 1)

    def test_replayed_applied_chat_does_not_rebroadcast(self):
        log = FakeEventLog(committed=False, applied=True)
        broadcast, history = self.run_handler(log)
        broadcast.assert_not_called()
        history.assert_not_called()
        self.assertIsNone(log.mark_args)
        self.assertEqual(len(self.sent), 1)

    def test_conflicting_replay_is_rejected(self):
        log = FakeEventLog(committed=False, conflict=True)
        broadcast, history = self.run_handler(log)
        broadcast.assert_not_called()
        history.assert_not_called()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(
            self.sent[0][1].status, StatusCode.StatusCode_BAD_REQ
        )


class ChatEventSequenceTests(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(player_id=7, session_generation=8)

    def run_seq(self, packet_id, last):
        with patch(
            "handlers.SendChatMsg.db.transaction",
            side_effect=lambda: nullcontext(),
        ), patch(
            "handlers.SendChatMsg.db.get_kv", return_value=last
        ), patch(
            "handlers.SendChatMsg.db.set_kv"
        ) as set_kv:
            result = _chat_event_seq(self.session, packet_id, 99)
        return result, set_kv

    def test_packet_id_is_used_as_event_sequence(self):
        result, set_kv = self.run_seq(9, 0)
        self.assertEqual(result, 9)
        set_kv.assert_called_once_with(
            7, "lobby_session", "last_chat_packet_id", 9
        )

    def test_same_packet_id_replay_keeps_session_generation(self):
        result, set_kv = self.run_seq(9, 9)
        self.assertEqual(result, 9)
        self.assertEqual(self.session.session_generation, 8)
        set_kv.assert_not_called()

    def test_lower_packet_id_starts_new_generation(self):
        result, set_kv = self.run_seq(8, 9)
        self.assertEqual(result, 8)
        self.assertNotEqual(self.session.session_generation, 8)
        self.assertIn(
            call(7, "lobby_session", "generation", self.session.session_generation),
            set_kv.call_args_list,
        )


class ChatDeliveryDedupeTests(unittest.TestCase):
    def tearDown(self):
        with scene_data.lock_chat_msg:
            scene_data._chat_msg.clear()
        scene_data.clear_scene_snapshots()

    def test_duplicate_event_is_not_enqueued_twice(self):
        notice = ChatMsgNotice(
            type=ChatChannelType.ChatChannel_Default,
            msg=ChatMsgData(
                player_id=7,
                session_generation=8,
                event_seq=9,
                text="hello",
            ),
        )
        self.assertTrue(scene_data.up_chat_msg(5, 3, 4, notice))
        self.assertFalse(scene_data.up_chat_msg(5, 3, 4, notice))


class ChatHistoryDedupeTests(unittest.TestCase):
    def test_same_event_is_appended_once(self):
        history = []
        message = {
            "player_id": 7,
            "session_generation": 8,
            "event_seq": 9,
            "text": "hello",
        }
        _append_chat_history_record(history, message)
        _append_chat_history_record(history, dict(message))
        self.assertEqual(len(history), 1)


if __name__ == "__main__":
    unittest.main()
