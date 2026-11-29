import unittest
from types import SimpleNamespace
from unittest.mock import patch

from config import Config
from proto.net_pb2 import CharacterRecorderData, PlayerRecorderData, Vector3
from server import notice_sync, scene_data, shared_projection
from server.scene_data import _rec_list, _scene, _scene_snapshot, _session_list
from utils.metrics import metrics


def recorder(x, y=0, z=0):
    data = PlayerRecorderData()
    record = data.char_recorder_data_lst.add()
    record.char_id = 1
    record.pos.CopyFrom(Vector3(x=x, y=y, z=z))
    return data


class FakeSession:
    def __init__(self, player_id, scene_id=1, channel_id=1):
        self.player_id = player_id
        self.scene_id = scene_id
        self.channel_id = channel_id
        self.running = True
        self.logged_in = True
        self.sent = []

    def send(self, msg_id, message, packet_id):
        self.sent.append((msg_id, message, packet_id))


class LobbyAoiTests(unittest.TestCase):
    def setUp(self):
        self.old_sessions = list(_session_list)
        self.old_scene = {
            (scene_id, channel_id): dict(players)
            for scene_id, channels in _scene.items()
            for channel_id, players in channels.items()
        }
        self.old_rec_list = list(_rec_list)
        _session_list.clear()
        _scene.clear()
        _scene_snapshot.clear()
        _rec_list.clear()
        shared_projection.store.clear()
        notice_sync._last_global_position_sync.clear()
        notice_sync._last_remote_position_sync.clear()
        notice_sync._position_pending.clear()
        notice_sync._aoi_states.clear()
        metrics.reset()

    def tearDown(self):
        _session_list[:] = self.old_sessions
        _scene.clear()
        _scene_snapshot.clear()
        for (scene_id, channel_id), players in self.old_scene.items():
            _scene[scene_id][channel_id].update(players)
        _rec_list[:] = self.old_rec_list
        shared_projection.store.clear()
        notice_sync._last_global_position_sync.clear()
        notice_sync._last_remote_position_sync.clear()
        notice_sync._position_pending.clear()
        notice_sync._aoi_states.clear()
        metrics.reset()

    def queue_positions(self, positions):
        _scene[1][1].clear()
        _scene_snapshot[1][1].clear()
        for player_id, (x, y, z) in positions.items():
            value = recorder(x, y, z)
            _scene[1][1][player_id] = value
            _scene_snapshot[1][1][player_id] = value
        _rec_list[:] = [(1, 1)]

    def populate(self, positions):
        sessions = []
        for player_id, (x, y, z) in positions.items():
            session = FakeSession(player_id)
            sessions.append(session)
            _session_list.append(session)
            shared_projection.store.update(
                shared_projection.SharedProjection(
                    player_id=player_id,
                    scene_id=1,
                    channel_id=1,
                    position=(float(x), float(y), float(z)),
                )
            )
        self.queue_positions(positions)
        return sessions

    def report(self, player_id, position):
        value = recorder(*position)
        shared_projection.store.update_from_recorder(player_id, 1, 1, value)
        scene_data.up_recorder(1, 1, player_id, value)

    def test_global_due_sends_all_players_to_every_session(self):
        sessions = self.populate({1: (0, 0, 0), 2: (5, 0, 0), 3: (50, 0, 0)})
        with patch.object(notice_sync, "rsend"), patch.object(
            Config, "SCENE_AOI_RADIUS", 10.0
        ), patch.object(Config, "SCENE_GLOBAL_SYNC_INTERVAL", 0.5):
            notice_sync._broadcast_position_updates(100.0)
        for session in sessions:
            self.assertEqual(len(session.sent), 1)
            message = session.sent[0][1]
            self.assertEqual(
                {item.player_id for item in message.data}, {1, 2, 3}
            )
        self.assertEqual(
            metrics.snapshot()["counters"]["ofps.notice.position_global_sends"],
            3,
        )

    def test_global_snapshot_includes_players_without_new_updates(self):
        sessions = self.populate({1: (0, 0, 0), 2: (5, 0, 0), 3: (50, 0, 0)})
        _scene[1][1].clear()
        _scene[1][1][1] = recorder(0, 0, 0)
        with patch.object(notice_sync, "rsend"), patch.object(
            Config, "SCENE_AOI_RADIUS", 10.0
        ), patch.object(Config, "SCENE_GLOBAL_SYNC_INTERVAL", 0.5):
            notice_sync._broadcast_position_updates(100.0)
        for session in sessions:
            self.assertEqual(
                {item.player_id for item in session.sent[0][1].data}, {1, 2, 3}
            )

    def test_aoi_tick_filters_distant_players_but_keeps_self(self):
        sessions = self.populate({1: (0, 0, 0), 2: (5, 0, 0), 3: (50, 0, 0)})
        with patch.object(notice_sync, "rsend"), patch.object(
            Config, "SCENE_AOI_RADIUS", 10.0
        ), patch.object(Config, "SCENE_GLOBAL_SYNC_INTERVAL", 0.5), patch.object(
            Config, "SCENE_AOI_TIERED_SYNC_ENABLED", False
        ):
            notice_sync._broadcast_position_updates(100.0)
            for session in sessions:
                session.sent.clear()
            for player_id, position in (
                (1, (1, 0, 0)),
                (2, (6, 0, 0)),
                (3, (51, 0, 0)),
            ):
                self.report(player_id, position)
            notice_sync._broadcast_position_updates(100.1001)
        by_player = {session.player_id: session for session in sessions}
        self.assertEqual(
            {item.player_id for item in by_player[1].sent[0][1].data}, {1, 2}
        )
        self.assertEqual(
            {item.player_id for item in by_player[3].sent[0][1].data}, {3}
        )
        self.assertEqual(
            metrics.snapshot()["counters"]["ofps.notice.position_aoi_sends"],
            3,
        )

    def test_missing_projection_falls_back_to_global_snapshot(self):
        sessions = self.populate({1: (0, 0, 0), 2: (5, 0, 0), 3: (50, 0, 0)})
        shared_projection.store.remove(3)
        with patch.object(notice_sync, "rsend"), patch.object(
            Config, "SCENE_AOI_RADIUS", 10.0
        ), patch.object(Config, "SCENE_GLOBAL_SYNC_INTERVAL", 0.5):
            notice_sync._broadcast_position_updates(100.0)
            for session in sessions:
                session.sent.clear()
            self.queue_positions({1: (0, 0, 0), 2: (5, 0, 0), 3: (50, 0, 0)})
            notice_sync._broadcast_position_updates(100.1001)
        by_player = {session.player_id: session for session in sessions}
        self.assertEqual(
            {item.player_id for item in by_player[3].sent[0][1].data}, {1, 2, 3}
        )

    def test_zero_radius_preserves_full_broadcast(self):
        sessions = self.populate({1: (0, 0, 0), 2: (50, 0, 0)})
        with patch.object(notice_sync, "rsend"), patch.object(
            Config, "SCENE_AOI_RADIUS", 0.0
        ), patch.object(Config, "SCENE_GLOBAL_SYNC_INTERVAL", 0.5):
            notice_sync._broadcast_position_updates(100.0)
            for session in sessions:
                session.sent.clear()
            self.queue_positions({1: (0, 0, 0), 2: (50, 0, 0)})
            notice_sync._broadcast_position_updates(100.1001)
        for session in sessions:
            self.assertEqual(len(session.sent), 1)
            self.assertEqual(
                {item.player_id for item in session.sent[0][1].data}, {1, 2}
            )

    def test_remote_increment_uses_same_aoi_filter(self):
        sessions = self.populate({1: (0, 0, 0), 2: (5, 0, 0)})
        for player_id, x in ((2000000, 50), (2000001, 5)):
            shared_projection.store.update(
                shared_projection.SharedProjection(
                    player_id=player_id,
                    scene_id=1,
                    channel_id=1,
                    position=(float(x), 0.0, 0.0),
                )
            )
        with patch.object(notice_sync, "rsend"), patch.object(
            Config, "SCENE_AOI_RADIUS", 10.0
        ), patch.object(Config, "SCENE_GLOBAL_SYNC_INTERVAL", 0.5), patch.object(
            Config, "SCENE_AOI_TIERED_SYNC_ENABLED", False
        ):
            notice_sync._broadcast_position_updates(100.0)
            for session in sessions:
                session.sent.clear()
            self.queue_positions({1: (0, 0, 0), 2: (5, 0, 0)})
            for player_id, x in ((2000000, 50), (2000001, 5)):
                _scene[1][1][player_id] = recorder(x, 0, 0)
                _scene_snapshot[1][1][player_id] = recorder(x, 0, 0)
            notice_sync._broadcast_position_updates(100.1001)
        for session in sessions:
            visible = {item.player_id for item in session.sent[0][1].data}
            self.assertIn(2000001, visible)
            self.assertNotIn(2000000, visible)
        self.assertEqual(
            metrics.snapshot()["counters"]["ofps.notice.position_aoi_sends"],
            2,
        )

    def test_identical_shared_recorder_does_not_enter_dirty_queue(self):
        value = recorder(1, 2, 3)
        self.assertTrue(scene_data.up_recorder(1, 1, 1, value))
        self.assertFalse(scene_data.up_recorder(1, 1, 1, recorder(1, 2, 3)))
        value.ping = 999
        self.assertFalse(scene_data.up_recorder(1, 1, 1, value))
        self.assertEqual(_rec_list, [(1, 1)])

    def test_idle_channel_gets_timed_full_correction_with_epoch_and_version(self):
        sessions = self.populate({1: (0, 0, 0), 2: (5, 0, 0)})
        with patch.object(notice_sync, "rsend"), patch.multiple(
            Config,
            SCENE_AOI_RADIUS=10.0,
            SCENE_GLOBAL_SYNC_INTERVAL=0.5,
        ):
            notice_sync._broadcast_position_updates(100.0)
            for session in sessions:
                session.sent.clear()
            self.assertEqual(_rec_list, [])
            shared_projection.store.set_authority(2, 9)
            notice_sync._broadcast_position_updates(100.49)
            self.assertTrue(all(not session.sent for session in sessions))
            notice_sync._broadcast_position_updates(100.5)
        for session in sessions:
            self.assertEqual(len(session.sent), 1)
            message = session.sent[0][1]
            self.assertEqual(message.authority_epoch, 9)
            self.assertEqual(
                {item.player_id: item.version for item in message.data},
                {1: 1, 2: 1},
            )

    def test_near_mid_far_increments_use_independent_periods(self):
        sessions = self.populate(
            {1: (0, 0, 0), 2: (5, 0, 0), 3: (15, 0, 0), 4: (25, 0, 0)}
        )
        observer = sessions[0]
        with patch.object(notice_sync, "rsend"), patch.multiple(
            Config,
            SCENE_AOI_RADIUS=10.0,
            SCENE_AOI_MID_RADIUS=20.0,
            SCENE_AOI_FAR_RADIUS=30.0,
            SCENE_AOI_HYSTERESIS_MARGIN=0.0,
            SCENE_AOI_NEAR_SYNC_INTERVAL=0.1,
            SCENE_AOI_MID_SYNC_INTERVAL=0.2,
            SCENE_AOI_FAR_SYNC_INTERVAL=0.4,
            SCENE_GLOBAL_SYNC_INTERVAL=10.0,
        ):
            notice_sync._broadcast_position_updates(100.0)
            observer.sent.clear()
            for player_id, position in (
                (2, (6, 0, 0)),
                (3, (16, 0, 0)),
                (4, (26, 0, 0)),
            ):
                self.report(player_id, position)
            notice_sync._broadcast_position_updates(100.05)
            self.assertEqual(observer.sent, [])
            notice_sync._broadcast_position_updates(100.1001)
            self.assertEqual(
                {item.player_id for item in observer.sent[-1][1].data}, {2}
            )
            notice_sync._broadcast_position_updates(100.201)
            self.assertEqual(
                {item.player_id for item in observer.sent[-1][1].data}, {3}
            )
            notice_sync._broadcast_position_updates(100.401)
            self.assertEqual(
                {item.player_id for item in observer.sent[-1][1].data}, {4}
            )

    def test_aoi_entry_hysteresis_delays_exit_but_not_entry(self):
        sessions = self.populate({1: (0, 0, 0), 2: (15, 0, 0)})
        observer = sessions[0]
        with patch.object(notice_sync, "rsend"), patch.multiple(
            Config,
            SCENE_AOI_RADIUS=10.0,
            SCENE_AOI_MID_RADIUS=20.0,
            SCENE_AOI_FAR_RADIUS=30.0,
            SCENE_AOI_HYSTERESIS_MARGIN=2.0,
            SCENE_AOI_NEAR_SYNC_INTERVAL=0.1,
            SCENE_AOI_MID_SYNC_INTERVAL=0.2,
            SCENE_AOI_FAR_SYNC_INTERVAL=0.4,
            SCENE_GLOBAL_SYNC_INTERVAL=10.0,
        ):
            notice_sync._broadcast_position_updates(100.0)
            observer.sent.clear()
            self.report(2, (12, 0, 0))
            notice_sync._broadcast_position_updates(100.1001)
            self.assertEqual(observer.sent, [])
            notice_sync._broadcast_position_updates(100.201)
            self.assertEqual(
                {item.player_id for item in observer.sent[-1][1].data}, {2}
            )
            observer.sent.clear()
            self.report(2, (9, 0, 0))
            notice_sync._broadcast_position_updates(100.21)
            self.assertEqual(
                {item.player_id for item in observer.sent[-1][1].data}, {2}
            )

    def test_aoi_far_exit_hysteresis_keeps_player_visible_beyond_radius(self):
        sessions = self.populate({1: (0, 0, 0), 2: (25, 0, 0)})
        observer = sessions[0]
        with patch.object(notice_sync, "rsend"), patch.multiple(
            Config,
            SCENE_AOI_RADIUS=10.0,
            SCENE_AOI_MID_RADIUS=20.0,
            SCENE_AOI_FAR_RADIUS=30.0,
            SCENE_AOI_HYSTERESIS_MARGIN=2.0,
            SCENE_AOI_NEAR_SYNC_INTERVAL=0.1,
            SCENE_AOI_MID_SYNC_INTERVAL=0.2,
            SCENE_AOI_FAR_SYNC_INTERVAL=0.4,
            SCENE_GLOBAL_SYNC_INTERVAL=10.0,
        ):
            notice_sync._broadcast_position_updates(100.0)
            observer.sent.clear()
            self.report(2, (31, 0, 0))
            notice_sync._broadcast_position_updates(100.401)
            self.assertEqual(
                {item.player_id for item in observer.sent[-1][1].data}, {2}
            )
            observer.sent.clear()
            self.report(2, (34, 0, 0))
            notice_sync._broadcast_position_updates(100.41)
            self.assertEqual(observer.sent, [])

    def test_tiering_can_be_disabled_to_restore_binary_aoi(self):
        sessions = self.populate({1: (0, 0, 0), 2: (15, 0, 0)})
        observer = sessions[0]
        with patch.object(notice_sync, "rsend"), patch.multiple(
            Config,
            SCENE_AOI_RADIUS=10.0,
            SCENE_AOI_TIERED_SYNC_ENABLED=False,
            SCENE_GLOBAL_SYNC_INTERVAL=10.0,
        ):
            notice_sync._broadcast_position_updates(100.0)
            observer.sent.clear()
            self.report(2, (16, 0, 0))
            notice_sync._broadcast_position_updates(100.1001)
        self.assertEqual(observer.sent, [])

    def test_broadcast_send_happens_outside_session_lock(self):
        import threading

        session = self.populate({1: (0, 0, 0)})[0]
        session.remote = True
        original_send = session.send

        def send_and_stop(*args):
            acquired = notice_sync.lock_session.acquire(blocking=False)
            self.assertTrue(acquired)
            notice_sync.lock_session.release()
            original_send(*args)
            notice_sync._stop_event.set()

        session.send = send_and_stop
        notice_sync._stop_event.clear()
        notice_sync._rel_time = notice_sync.time.time()
        notice_sync._last_send_time = notice_sync._rel_time
        with patch.object(notice_sync, "rsend"):
            thread = threading.Thread(target=notice_sync.notice_sync_loop)
            thread.start()
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(session.sent)
        notice_sync._stop_event.clear()


if __name__ == "__main__":
    unittest.main()
