import json

import pytest

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import StatusCode, ThrowDiceReq, ThrowDiceResultNotice
from handlers import ThrowDice as dice
from server import channel_state, notice_sync, world_clock
import utils.db as db


@pytest.fixture
def database(tmp_path):
    old_path, old_memory = Config.DB_PATH, Config.IN_MEMORY
    db.exit()
    Config.DB_PATH = str(tmp_path / "channel.db")
    Config.IN_MEMORY = False
    db.init()
    yield
    db.exit()
    Config.DB_PATH, Config.IN_MEMORY = old_path, old_memory


class Session:
    def __init__(self, player_id, name):
        self.player_id = player_id
        self.player_name = name
        self.scene_id = 1
        self.channel_id = 1
        self.sent = []

    def send(self, msg_id, message, packet_id=0):
        saved = type(message)()
        saved.CopyFrom(message)
        self.sent.append((msg_id, saved, packet_id))


def test_set_time_of_day_persists_world_clock(database, monkeypatch):
    previous = (
        notice_sync.game_time_seconds,
        notice_sync.tod_time,
        notice_sync._rel_time,
        notice_sync._last_send_time,
        notice_sync._last_clock_persist_at,
    )
    now = 1_800_000_100.0
    monkeypatch.setattr(notice_sync.time, "time", lambda: now)
    try:
        notice_sync.set_time_of_day(1234.0)
        saved = world_clock.load(now, notice_sync.SPEED_MULTIPLIER)
        assert saved == pytest.approx(notice_sync.game_time_seconds)
        assert notice_sync.tod_time == pytest.approx(1234.0)
    finally:
        (
            notice_sync.game_time_seconds,
            notice_sync.tod_time,
            notice_sync._rel_time,
            notice_sync._last_send_time,
            notice_sync._last_clock_persist_at,
        ) = previous


def test_world_clock_restores_elapsed_game_time(database):
    world_clock.save(100.0, 1_800_000_000.0)
    assert world_clock.load(1_800_000_010.0, 2.0) == pytest.approx(120.0)
    assert world_clock.load(1_799_999_999.0, 2.0) == pytest.approx(100.0)


def test_channel_state_roundtrip_and_validation(database):
    channel_state.set(1, "dice", "1:1", b"value")
    assert channel_state.get(1, "dice", "1:1") == b"value"
    with pytest.raises(ValueError):
        channel_state.set(-1, "dice", "1:1", b"value")
    with pytest.raises(ValueError):
        channel_state.set(1, "dice", "1:1; DROP TABLE players", b"value")
    with pytest.raises(ValueError):
        channel_state.set(1, "dice", "1:1", b"x" * (channel_state.MAX_VALUE_BYTES + 1))
    channel_state.delete(1, "dice", "1:1")
    assert channel_state.get(1, "dice", "1:1") is None


def test_dice_window_survives_database_restart(database, monkeypatch):
    first = Session(1, "one")
    second = Session(2, "two")
    monkeypatch.setattr(dice, "get_session", lambda: [first, second])
    now = [1_800_000_000.0]
    monkeypatch.setattr(dice.time, "time", lambda: now[0])

    dice.Handler().handle(first, ThrowDiceReq(pips=6).SerializeToString(), 1)
    second.sent.clear()
    db.exit()
    db.init()
    now[0] += 1.0
    dice.Handler().handle(second, ThrowDiceReq(pips=2).SerializeToString(), 2)

    results = [message for msg_id, message, _ in second.sent if msg_id == MsgId.ThrowDiceResultNotice]
    assert len(results) == 1
    by_player = {item.player_id: item for item in results[0].zone_result_lst[0].result_lst}
    assert by_player[1].pips == 6
    assert by_player[1].won_result != by_player[2].won_result
    history = json.loads(channel_state.get(1, dice.NAMESPACE, "1:1"))
    assert len(history["entries"]) == 2


def test_expired_dice_history_is_not_used(database, monkeypatch):
    first = Session(1, "one")
    second = Session(2, "two")
    monkeypatch.setattr(dice, "get_session", lambda: [first, second])
    now = [1_800_000_000.0]
    monkeypatch.setattr(dice.time, "time", lambda: now[0])
    dice.Handler().handle(first, ThrowDiceReq(pips=6).SerializeToString(), 1)
    now[0] += dice.WINDOW_SECONDS + 1
    second.sent.clear()
    dice.Handler().handle(second, ThrowDiceReq(pips=2).SerializeToString(), 2)
    result = next(message for msg_id, message, _ in second.sent if msg_id == MsgId.ThrowDiceResultNotice)
    assert [item.player_id for item in result.zone_result_lst[0].result_lst] == [2]


def test_dice_save_failure_prevents_broadcast(database, monkeypatch):
    session = Session(1, "one")
    monkeypatch.setattr(dice, "get_session", lambda: [session])
    monkeypatch.setattr(channel_state, "set", lambda *args: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError, match="disk"):
        dice.Handler().handle(session, ThrowDiceReq(pips=3).SerializeToString(), 1)
    assert session.sent == []


def test_invalid_pips_are_rejected_without_history(database, monkeypatch):
    session = Session(1, "one")
    monkeypatch.setattr(dice, "get_session", lambda: [session])
    dice.Handler().handle(session, ThrowDiceReq(pips=7).SerializeToString(), 1)
    assert session.sent[0][1].status == StatusCode.StatusCode_BAD_REQ
    assert channel_state.get(1, dice.NAMESPACE, "1:1") is None
