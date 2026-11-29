import json
import math
import random
import time
from threading import Lock

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ThrowDiceReq,
    ThrowDiceRsp,
    ThrowDiceNotice,
    ThrowDiceResultNotice,
    ThrowDiceResult,
    StatusCode,
)
from server import channel_state
from server.scene_data import get_session
import utils.db as db

NAMESPACE = "dice"
WINDOW_SECONDS = 10.0
MAX_ENTRIES = 50
_lock = Lock()


def _load(channel_id, key, now):
    raw = channel_state.get(channel_id, NAMESPACE, key)
    if raw is None:
        return []
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid dice history") from error
    if not isinstance(record, dict) or record.get("version") != 1:
        raise ValueError("invalid dice history")
    entries = record.get("entries")
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError("invalid dice history")
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid dice history entry")
        timestamp = entry.get("t")
        player_id = entry.get("pid")
        name = entry.get("name")
        pips = entry.get("pips")
        if (
            isinstance(timestamp, bool)
            or not isinstance(timestamp, (int, float))
            or not math.isfinite(timestamp)
            or timestamp > now
            or isinstance(player_id, bool)
            or not isinstance(player_id, int)
            or player_id <= 0
            or not isinstance(name, str)
            or len(name) > 128
            or isinstance(pips, bool)
            or not isinstance(pips, int)
            or not 1 <= pips <= 6
        ):
            raise ValueError("invalid dice history entry")
        if now - timestamp <= WINDOW_SECONDS:
            result.append({"t": timestamp, "pid": player_id, "name": name, "pips": pips})
    return result


def _save(channel_id, key, entries):
    value = json.dumps(
        {"version": 1, "entries": entries[-MAX_ENTRIES:]},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    channel_state.set(channel_id, NAMESPACE, key, value)


@packet_handler(MsgId.ThrowDiceReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ThrowDiceReq()
        req.ParseFromString(data)

        rsp = ThrowDiceRsp()
        rsp.status = StatusCode.StatusCode_OK
        pips = req.pips or random.randint(1, 6)
        if not 1 <= pips <= 6:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ThrowDiceRsp, rsp, packet_id)
            return

        sessions = [
            item
            for item in get_session()
            if item.scene_id == session.scene_id and item.channel_id == session.channel_id
        ]
        now = time.time()
        key = f"{session.scene_id}:{session.channel_id}"
        with _lock, db.transaction():
            history = _load(session.channel_id, key, now)
            entries = [(session.player_id, session.player_name, pips)]
            for entry in reversed(history):
                if entry["pid"] != session.player_id and all(
                    entry["pid"] != player_id for player_id, _, _ in entries
                ):
                    entries.append((entry["pid"], entry["name"], entry["pips"]))
            history.append(
                {
                    "t": now,
                    "pid": session.player_id,
                    "name": session.player_name,
                    "pips": pips,
                }
            )
            _save(session.channel_id, key, history)

        session.send(MsgId.ThrowDiceRsp, rsp, packet_id)

        notice = ThrowDiceNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.position.CopyFrom(req.position)
        notice.pips = pips
        notice.player_name = session.player_name
        notice.dice_id = req.dice_id
        for item in sessions:
            item.send(MsgId.ThrowDiceNotice, notice, 0)

        max_pips = max(value for _, _, value in entries)
        result = ThrowDiceResultNotice()
        result.status = StatusCode.StatusCode_OK
        zone = result.zone_result_lst.add()
        for player_id, name, value in entries:
            item = zone.result_lst.add()
            item.dice_id = req.dice_id
            item.pips = value
            item.player_name = name
            item.won_result = (
                ThrowDiceResult.Win if value == max_pips else ThrowDiceResult.Loss
            )
            item.player_id = player_id
        for item in sessions:
            item.send(MsgId.ThrowDiceResultNotice, result, 0)
