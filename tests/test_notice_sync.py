import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from network.msg_id import MsgId
from server import notice_sync


class NoticeSyncActionTests(unittest.TestCase):
    def test_action_dispatch_sends_to_scene_sessions(self):
        session = Mock()
        notice = SimpleNamespace(from_player_id=1000000)
        with patch.object(notice_sync, "is_remote_player_id", return_value=False), patch.object(
            notice_sync, "rsend"
        ) as remote_send, patch.object(
            notice_sync, "get_scene_sessions", return_value=[session]
        ):
            notice_sync._dispatch_action(100, 1, notice)
        remote_send.assert_called_once_with(
            MsgId.SendActionNotice, notice, [100, 1]
        )
        session.send.assert_called_once_with(MsgId.SendActionNotice, notice, 0)


if __name__ == "__main__":
    unittest.main()
