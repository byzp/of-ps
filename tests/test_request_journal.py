import tempfile
import unittest
from unittest.mock import patch

from google.protobuf.message import DecodeError

from config import Config
from network.game_session import GameSession
from network.msg_id import MsgId
from network.packet_factory import PacketFactory
from proto.net_pb2 import MPTeamRenameRsp, StatusCode
from server import request_journal
import utils.db as db


class FakeSession:
    def __init__(self, player_id=1):
        self.player_id = player_id
        self.session_generation = 123
        self.channel_id = 1
        self.logged_in = True
        self.running = True
        self.address = ("test", 1)
        self.sent = []

    def send(self, message_id, message, packet_id=0, is_bin=False):
        data = bytes(message) if is_bin else message.SerializeToString()
        if request_journal.capture_response(self, message_id, data, packet_id, is_bin):
            return True
        self.sent.append((message_id, data, packet_id, is_bin))
        return True


class RequestJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = Config.DB_PATH
        self.old_memory = Config.IN_MEMORY
        db.exit()
        Config.DB_PATH = self.tmp.name + "/player.db"
        Config.IN_MEMORY = False
        db.init()
        db.db.execute(
            "INSERT INTO players(player_id, player_name) VALUES (?, ?)",
            (1, "p1"),
        )
        self.session = FakeSession()
        self.msg_id = MsgId.MPTeamRenameReq
        self.rsp_id = MsgId.MPTeamRenameRsp

    def tearDown(self):
        db.exit()
        Config.DB_PATH = self.old_path
        Config.IN_MEMORY = self.old_memory
        self.tmp.cleanup()

    def execute(self, data=b"request", packet_id=7, callback=None):
        if callback is None:
            def callback(session):
                session.send(
                    self.rsp_id,
                    MPTeamRenameRsp(status=StatusCode.StatusCode_OK, new_name="team"),
                    packet_id,
                )
        return request_journal.execute(
            self.session, self.msg_id, data, packet_id, lambda: callback(self.session)
        )

    def record(self, packet_id=7, data=b"request"):
        fingerprint = request_journal._fingerprint(self.msg_id, data)
        key = request_journal._key(self.session.session_generation, self.msg_id, packet_id, fingerprint)
        return request_journal._load(self.session.player_id, key)

    def test_completed_response_is_replayed_without_rerunning_handler(self):
        calls = []

        def callback(session):
            calls.append(1)
            record = self.record()
            self.assertEqual(record["status"], "pending")
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK, new_name="team"),
                7,
            )

        self.execute(callback=callback)
        self.assertEqual(calls, [1])
        self.assertEqual(self.record()["status"], "completed")
        self.assertEqual(len(self.session.sent), 1)
        first = self.session.sent[0]
        self.assertEqual(first[0], self.rsp_id)
        self.assertEqual(first[2], 7)
        self.assertTrue(first[3])

        self.execute(callback=callback)
        self.assertEqual(calls, [1])
        self.assertEqual(len(self.session.sent), 2)
        self.assertEqual(self.session.sent[1], first)

    def test_completed_response_survives_database_restart(self):
        calls = []

        def callback(session):
            calls.append(1)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                7,
            )

        self.execute(callback=callback)
        original = list(self.session.sent)
        db.exit()
        db.init()
        self.session = FakeSession()
        self.execute(callback=callback)
        self.assertEqual(calls, [1])
        self.assertEqual(self.session.sent, original)

    def test_zero_packet_id_completed_response_survives_database_restart(self):
        calls = []

        def callback(session):
            calls.append(1)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                0,
            )

        self.execute(packet_id=0, callback=callback)
        original = list(self.session.sent)
        db.exit()
        db.init()
        self.session = FakeSession()
        self.execute(packet_id=0, callback=callback)
        self.assertEqual(calls, [1])
        self.assertEqual(self.session.sent, original)

    def test_same_packet_id_with_different_payload_is_rejected(self):
        self.execute(b"first")
        with self.assertRaises(request_journal.RequestConflictError):
            self.execute(b"second")
        self.assertEqual(len(self.session.sent), 1)

    def test_pending_record_is_never_reexecuted(self):
        fingerprint = request_journal._fingerprint(self.msg_id, b"request")
        request_journal._claim(self.session, self.msg_id, 7, fingerprint)
        called = []
        with self.assertRaises(request_journal.RequestPendingError):
            self.execute(callback=lambda session: called.append(1))
        self.assertEqual(called, [])
        self.assertEqual(self.record()["status"], "pending")

    def test_zero_packet_id_replays_by_fingerprint_and_non_whitelisted_bypasses(self):
        calls = []

        def callback(session):
            calls.append(1)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                0,
            )

        self.execute(packet_id=0, callback=callback)
        self.execute(packet_id=0, callback=callback)
        request_journal.execute(
            self.session,
            MsgId.SendChatMsgReq,
            b"chat",
            8,
            lambda: calls.append(1),
        )
        self.assertEqual(calls, [1, 1])
        self.assertEqual(len(self.session.sent), 2)
        self.assertEqual(self.session.sent[0], self.session.sent[1])
        self.assertEqual(self.record(packet_id=0)["status"], "completed")

    def test_zero_packet_id_distinct_payloads_are_distinct_requests(self):
        calls = []

        def callback(session):
            calls.append(1)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                0,
            )

        self.execute(b"first", packet_id=0, callback=callback)
        self.execute(b"second", packet_id=0, callback=callback)
        self.assertEqual(calls, [1, 1])
        self.assertEqual(len(db.get_kv_keys(1, request_journal.NAMESPACE)), 2)

    def test_zero_packet_id_does_not_capture_unmatched_notices(self):
        def callback(session):
            session.send(MsgId.PackNotice, MPTeamRenameRsp(), 0)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                0,
            )

        self.execute(packet_id=0, callback=callback)
        record = self.record(packet_id=0)
        self.assertEqual([item["msg_id"] for item in record["responses"]], [self.rsp_id])
        self.assertEqual([item[0] for item in self.session.sent], [MsgId.PackNotice, self.rsp_id])

    def test_handler_failure_quarantines_record_and_does_not_flush_response(self):
        def callback(session):
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                7,
            )
            raise RuntimeError("after side effect")

        with self.assertRaisesRegex(RuntimeError, "after side effect"):
            self.execute(callback=callback)
        self.assertEqual(self.session.sent, [])
        self.assertEqual(self.record()["status"], "quarantined")
        with self.assertRaises(request_journal.RequestQuarantinedError):
            self.execute(callback=callback)

    def test_completion_failure_does_not_send_uncommitted_response(self):
        calls = []

        def callback(session):
            calls.append(1)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                7,
            )

        with patch.object(request_journal, "_complete", side_effect=RuntimeError("disk")):
            with self.assertRaisesRegex(RuntimeError, "disk"):
                self.execute(callback=callback)
        self.assertEqual(calls, [1])
        self.assertEqual(self.session.sent, [])
        self.assertEqual(self.record()["status"], "quarantined")

    def test_closed_session_still_captures_committed_response(self):
        session = object.__new__(GameSession)
        session.player_id = 1
        session.session_generation = 123
        session.channel_id = 1
        session.logged_in = True
        session.running = False
        session.address = ("test", 1)
        sent = []

        def callback(current):
            sent.append(
                current.send(
                    self.rsp_id,
                    MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                    7,
                )
            )

        request_journal.execute(session, self.msg_id, b"request", 7, lambda: callback(session))
        self.assertEqual(sent, [True])
        key = request_journal._key(123, self.msg_id, 7)
        record = request_journal._load(1, key)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(len(record["responses"]), 1)

        self.session = FakeSession()
        self.execute(callback=lambda current: self.fail("handler must not rerun"))
        self.assertEqual(len(self.session.sent), 1)

    def test_malformed_request_completes_with_controlled_error_response(self):
        def callback(session):
            raise DecodeError("malformed protobuf")

        with self.assertRaises(DecodeError):
            self.execute(callback=callback)
        record = self.record()
        self.assertEqual(record["status"], "completed")
        self.assertEqual(len(record["responses"]), 1)
        self.assertEqual(record["responses"][0]["msg_id"], self.msg_id + 1)

    def test_handler_without_response_is_quarantined(self):
        with self.assertRaises(request_journal.RequestJournalError):
            self.execute(callback=lambda session: None)
        self.assertEqual(self.record()["status"], "quarantined")
        self.assertEqual(self.session.sent, [])

    def test_cleanup_never_expires_quarantined_record(self):
        def callback(session):
            raise RuntimeError("uncertain")

        with self.assertRaises(RuntimeError):
            self.execute(callback=callback)
        record = self.record()
        record["quarantined_at_ms"] = 0
        key = request_journal._key(123, self.msg_id, 7)
        db.set_kv(1, request_journal.NAMESPACE, key, request_journal._encode_record(record))
        with patch.object(request_journal, "RETENTION_SECONDS", 0):
            request_journal.cleanup(1)
        self.assertEqual(len(db.get_kv_keys(1, request_journal.NAMESPACE)), 1)
        with self.assertRaises(request_journal.RequestQuarantinedError):
            self.execute(callback=callback)

    def test_cleanup_preserves_completed_record_during_retention(self):
        self.execute()
        request_journal.cleanup(1)
        self.assertEqual(self.record()["status"], "completed")
        self.execute(callback=lambda session: self.fail("handler must not rerun"))
        self.assertEqual(len(self.session.sent), 2)

    def test_expired_pending_record_is_quarantined_not_reexecuted(self):
        fingerprint = request_journal._fingerprint(self.msg_id, b"request")
        _, record, _ = request_journal._claim(self.session, self.msg_id, 7, fingerprint)
        record["lease_until_ms"] = 0
        key = request_journal._key(123, self.msg_id, 7)
        db.set_kv(1, request_journal.NAMESPACE, key, request_journal._encode_record(record))
        called = []
        with self.assertRaises(request_journal.RequestQuarantinedError):
            self.execute(callback=lambda session: called.append(1))
        self.assertEqual(called, [])
        self.assertEqual(self.record()["status"], "quarantined")

    def test_full_retained_journal_fails_closed(self):
        with patch.object(request_journal, "MAX_RECORDS", 1):
            self.execute(packet_id=1)
            with self.assertRaises(request_journal.RequestJournalError):
                self.execute(packet_id=2)
        self.assertEqual(self.record(packet_id=1)["status"], "completed")
        self.assertIsNone(self.record(packet_id=2))

    def test_unmatched_notice_is_sent_immediately_but_response_is_journaled(self):
        def callback(session):
            session.send(MsgId.PackNotice, MPTeamRenameRsp(status=StatusCode.StatusCode_OK), 0)
            session.send(
                self.rsp_id,
                MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                7,
            )

        self.execute(callback=callback)
        self.assertEqual([item[0] for item in self.session.sent], [MsgId.PackNotice, self.rsp_id])
        self.assertEqual(len(self.record()["responses"]), 1)

    def test_cleanup_prunes_expired_completed_records_when_full(self):
        with patch.object(request_journal, "MAX_RECORDS", 2), patch.object(
            request_journal, "RETENTION_SECONDS", 0
        ):
            self.execute(packet_id=1)
            self.execute(packet_id=2)
            self.execute(packet_id=3)
        keys = db.get_kv_keys(1, request_journal.NAMESPACE)
        self.assertEqual(len(keys), 1)
        self.assertNotIn(request_journal._key(123, self.msg_id, 1), keys)
        self.assertNotIn(request_journal._key(123, self.msg_id, 2), keys)
        self.assertIn(request_journal._key(123, self.msg_id, 3), keys)

    def test_corrupt_record_fails_closed(self):
        self.execute()
        key = request_journal._key(123, self.msg_id, 7)
        db.set_kv(1, request_journal.NAMESPACE, key, b"not-json")
        with self.assertRaises(request_journal.RequestJournalError):
            self.execute()

    def test_packet_factory_uses_journal_for_sync_and_async_dispatch(self):
        rsp_id = self.rsp_id

        class Handler:
            def __init__(self):
                self.calls = 0

            def handle(self, session, data, packet_id):
                self.calls += 1
                session.send(
                    rsp_id,
                    MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                    packet_id,
                )

        handler = Handler()
        PacketFactory._handle_packet(handler, self.session, b"request", 7, self.msg_id)
        PacketFactory._handle_packet(handler, self.session, b"request", 7, self.msg_id)
        self.assertEqual(handler.calls, 1)
        self.assertEqual(len(self.session.sent), 2)
        self.assertEqual(self.record()["status"], "completed")

    def test_packet_factory_uses_fingerprint_journal_for_zero_packet_id(self):
        rsp_id = self.rsp_id

        class Handler:
            def __init__(self):
                self.calls = 0

            def handle(self, session, data, packet_id):
                self.calls += 1
                session.send(
                    rsp_id,
                    MPTeamRenameRsp(status=StatusCode.StatusCode_OK),
                    packet_id,
                )

        handler = Handler()
        PacketFactory._handle_packet(handler, self.session, b"request", 0, self.msg_id)
        PacketFactory._handle_packet(handler, self.session, b"request", 0, self.msg_id)
        self.assertEqual(handler.calls, 1)
        self.assertEqual(len(self.session.sent), 2)
        self.assertEqual(self.record(packet_id=0)["status"], "completed")

    def test_packet_factory_returns_controlled_error_for_pending_request(self):
        class Handler:
            def __init__(self):
                self.calls = 0

            def handle(self, session, data, packet_id):
                self.calls += 1

        handler = Handler()
        fingerprint = request_journal._fingerprint(self.msg_id, b"request")
        request_journal._claim(self.session, self.msg_id, 7, fingerprint)
        PacketFactory._handle_packet(handler, self.session, b"request", 7, self.msg_id)
        self.assertEqual(handler.calls, 0)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(self.session.sent[0][0], self.msg_id + 1)
        self.assertEqual(self.session.sent[0][2], 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
