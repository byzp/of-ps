import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from config import Config
from handlers.PlayerLogin import Handler
from proto.net_pb2 import PlayerLoginReq


class FakeSession:
    def __init__(self):
        self.player_id = 1000000
        self.player_name = ""
        self.scene_id = 1
        self.channel_id = 1
        self.session_generation = 123
        self.logged_in = False
        self.sent = []

    def send(self, msg_id, message, packet_id):
        self.sent.append((msg_id, message, packet_id))


class PlayerLoginStateTests(unittest.TestCase):
    def run_login(
        self, session, reconnect, saved_generation=0, gateway=None, restored=False
    ):
        request = PlayerLoginReq(is_reconnect=reconnect)
        with patch.object(Config, "SKIP_QUESTS", False), patch(
            "handlers.PlayerLogin.achieve_track.batch", return_value=nullcontext()
        ), patch("handlers.PlayerLogin.achieve_track.daily_login"), patch(
            "handlers.PlayerLogin.achieve_track.captain_level"
        ), patch(
            "handlers.PlayerLogin.db.transaction",
            side_effect=lambda: nullcontext(),
        ), patch(
            "handlers.PlayerLogin.db.get_players_info",
            side_effect=[[1], ("region", 0, 0, "tester", "log-token")],
        ), patch(
            "handlers.PlayerLogin.db.get_analysis_account_id", return_value="analysis"
        ), patch(
            "handlers.PlayerLogin.db.get_kv", return_value=saved_generation
        ), patch(
            "handlers.PlayerLogin.db.set_kv"
        ) as set_kv, patch(
            "handlers.PlayerLogin.gateway_state.active", return_value=gateway
        ), patch(
            "handlers.PlayerLogin.session_state.restore", return_value=None
        ), patch(
            "handlers.Gather.recover_pending", return_value=0
        ), patch(
            "handlers.PlayerLogin.scene_data.restore_session_location",
            return_value=restored,
        ), patch("handlers.PlayerLogin.scene_data.get_scene_id", return_value=1), patch(
            "handlers.PlayerLogin.scene_data.get_channel_id", return_value=1
        ):
            Handler().handle(session, request.SerializeToString(), 1)
        return set_kv

    def test_successful_login_marks_session_active_and_name(self):
        session = FakeSession()
        set_kv = self.run_login(session, reconnect=False)
        self.assertTrue(session.logged_in)
        self.assertEqual(session.player_name, "tester")
        self.assertEqual(session.sent[0][1].player_name, "tester")
        self.assertIn(
            call(1000000, "lobby_session", "generation", 123),
            set_kv.call_args_list,
        )

    def test_gateway_session_is_bound_after_location_recovery(self):
        session = FakeSession()
        gateway = Mock()
        self.run_login(session, reconnect=False, gateway=gateway)
        gateway.bind_session.assert_called_once_with(1000000, 123, 1)

    def test_gateway_persistence_failure_fails_login_closed(self):
        session = FakeSession()
        gateway = Mock()
        gateway.bind_session.side_effect = OSError("disk full")
        with self.assertRaises(OSError):
            self.run_login(session, reconnect=False, gateway=gateway)
        self.assertFalse(session.logged_in)
        self.assertEqual(session.sent, [])

    def test_reconnect_reuses_saved_session_generation(self):
        session = FakeSession()
        session.session_generation = 999
        set_kv = self.run_login(session, reconnect=True, saved_generation=456)
        self.assertEqual(session.session_generation, 456)
        set_kv.assert_not_called()

    def test_reconnect_restores_location_even_with_tutorial_marker(self):
        session = FakeSession()
        self.run_login(
            session,
            reconnect=True,
            saved_generation=456,
            restored=True,
        )
        self.assertTrue(session.sent[0][1].reconnect_success)
        self.assertEqual(session.scene_id, 1)
        self.assertEqual(session.channel_id, 1)

    def test_reconnect_without_saved_generation_persists_current_one(self):
        session = FakeSession()
        set_kv = self.run_login(session, reconnect=True, saved_generation=0)
        self.assertEqual(session.session_generation, 123)
        self.assertIn(
            call(1000000, "lobby_session", "generation", 123),
            set_kv.call_args_list,
        )


if __name__ == "__main__":
    unittest.main()
