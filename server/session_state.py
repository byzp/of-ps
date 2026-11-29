import base64
import json
import logging
import math

import utils.db as db
from utils import item_mgr

logger = logging.getLogger(__name__)

NAMESPACE = "session_recovery"
STATE_KEY = "state"
STATE_VERSION = 1
MAX_STATE_BYTES = 1024 * 1024
MAX_DROPS = 256
MAX_ITEMS_PER_DROP = 1024
MAX_TEMP_ITEMS = 1024
MAX_ITEM_BLOB_BYTES = 256 * 1024


class SessionStateError(ValueError):
    pass


def _encode_blob(blob):
    if not isinstance(blob, (bytes, bytearray)) or len(blob) > MAX_ITEM_BLOB_BYTES:
        raise SessionStateError("session item blob is invalid")
    return base64.b64encode(blob).decode("ascii")


def _decode_blob(value):
    if not isinstance(value, str) or len(value) > ((MAX_ITEM_BLOB_BYTES + 2) // 3) * 4:
        raise SessionStateError("session item blob is invalid")
    try:
        blob = base64.b64decode(value, validate=True)
    except (TypeError, ValueError) as error:
        raise SessionStateError("session item blob is invalid") from error
    if len(blob) > MAX_ITEM_BLOB_BYTES:
        raise SessionStateError("session item blob is invalid")
    return blob


def _integer(value, label, minimum=0, maximum=2**63 - 1):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or value > maximum
    ):
        raise SessionStateError(f"session state {label} is invalid")
    return value


def _number(value, label):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise SessionStateError(f"session state {label} is invalid")
    return value


def _capture(
    session,
    *,
    drop_items=None,
    temp_pack=None,
    dungeon=None,
    dungeon_token=None,
    fishing_state=None,
    chat_channel_id=None,
):
    if drop_items is None:
        drop_items = getattr(session, "drop_items", {})
    if temp_pack is None:
        temp_pack = getattr(session, "temp_pack", ())
    if dungeon is None:
        dungeon = getattr(session, "dungeon", [0, 0, 0, -1])
    drops = {}
    for drop_index, blobs in drop_items.items():
        drop_index = _integer(drop_index, "drop index", minimum=1)
        if not isinstance(blobs, (list, tuple)) or len(blobs) > MAX_ITEMS_PER_DROP:
            raise SessionStateError("session drop item list is invalid")
        drops[str(drop_index)] = [_encode_blob(blob) for blob in blobs]
    if len(drops) > MAX_DROPS:
        raise SessionStateError("session has too many drops")

    temp_entries = temp_pack
    temp_pack = []
    for entry in temp_entries:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise SessionStateError("session temp pack entry is invalid")
        instance_id = _integer(entry[0], "temp pack instance id")
        temp_pack.append([instance_id, _encode_blob(entry[1])])
    if len(temp_pack) > MAX_TEMP_ITEMS:
        raise SessionStateError("session temp pack is too large")

    if not isinstance(dungeon, (list, tuple)) or len(dungeon) != 4:
        raise SessionStateError("session dungeon state is invalid")
    dungeon = [
        _integer(dungeon[0], "dungeon id"),
        _number(dungeon[1], "dungeon started at"),
        _integer(dungeon[2], "dungeon progress"),
        _integer(dungeon[3], "dungeon mode", minimum=-1),
    ]
    fishing_cost = (
        fishing_state.get("fishing_cost")
        if fishing_state is not None
        else getattr(session, "fishing_cost", None)
    )
    if fishing_cost is not None:
        if not isinstance(fishing_cost, (list, tuple)) or len(fishing_cost) != 2:
            raise SessionStateError("session fishing cost is invalid")
        fishing_cost = [
            _integer(fishing_cost[0], "fishing cost item"),
            _integer(fishing_cost[1], "fishing cost count", minimum=1),
        ]
    fishing_info = (
        fishing_state.get("fishing_fish_info")
        if fishing_state is not None
        else getattr(session, "fishing_fish_info", None)
    )
    if fishing_info is not None and not isinstance(fishing_info, dict):
        raise SessionStateError("session fishing result is invalid")
    record = {
        "version": STATE_VERSION,
        "session_generation": _integer(
            getattr(session, "session_generation", 0), "session generation"
        ),
        "drop_items": drops,
        "temp_pack": temp_pack,
        "dungeon": dungeon,
        "dungeon_token": str(
            dungeon_token
            if dungeon_token is not None
            else getattr(session, "dungeon_token", "")
        ),
        "chat_channel_id": _integer(
            chat_channel_id
            if chat_channel_id is not None
            else getattr(session, "chat_channel_id", 1),
            "chat channel id",
            minimum=1,
        ),
        "fishing": bool(
            fishing_state.get("fishing", False)
            if fishing_state is not None
            else getattr(session, "fishing", False)
        ),
        "fishing_token": str(
            fishing_state.get("fishing_token", "")
            if fishing_state is not None
            else getattr(session, "fishing_token", "")
        ),
        "fishing_cost": fishing_cost,
        "fishing_finish_at": _number(
            fishing_state.get("fishing_finish_at", 0)
            if fishing_state is not None
            else getattr(session, "fishing_finish_at", 0),
            "fishing finish at",
        ),
        "fishing_fish_id": _integer(
            fishing_state.get("fishing_fish_id", 0)
            if fishing_state is not None
            else getattr(session, "fishing_fish_id", 0),
            "fishing fish id",
        ),
        "fishing_fish_info": fishing_info,
    }
    encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_STATE_BYTES:
        raise SessionStateError("session state exceeds the size limit")
    return encoded


def cleared_fishing_state():
    return {
        "fishing": False,
        "fishing_token": "",
        "fishing_cost": None,
        "fishing_finish_at": 0.0,
        "fishing_fish_id": 0,
        "fishing_fish_info": None,
    }


def save(
    session,
    *,
    drop_items=None,
    temp_pack=None,
    dungeon=None,
    dungeon_token=None,
    fishing_state=None,
    chat_channel_id=None,
):
    with item_mgr.player_lock(session.player_id):
        encoded = _capture(
            session,
            drop_items=drop_items,
            temp_pack=temp_pack,
            dungeon=dungeon,
            dungeon_token=dungeon_token,
            fishing_state=fishing_state,
            chat_channel_id=chat_channel_id,
        )
        with db.transaction():
            db.set_kv(session.player_id, NAMESPACE, STATE_KEY, encoded)


def load(player_id):
    raw = db.get_kv(player_id, NAMESPACE, STATE_KEY)
    if raw is None:
        return None
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_STATE_BYTES:
        raise SessionStateError("session state size is invalid")
    try:
        record = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SessionStateError("session state encoding is invalid") from error
    if not isinstance(record, dict) or record.get("version") != STATE_VERSION:
        raise SessionStateError("session state version is invalid")
    _integer(record.get("session_generation"), "session generation")
    drops = record.get("drop_items")
    if not isinstance(drops, dict) or len(drops) > MAX_DROPS:
        raise SessionStateError("session drops are invalid")
    decoded_drops = {}
    for key, blobs in drops.items():
        if not isinstance(key, str) or not key or len(key) > 20:
            raise SessionStateError("session drop index is invalid")
        try:
            drop_index = int(key)
        except ValueError as error:
            raise SessionStateError("session drop index is invalid") from error
        _integer(drop_index, "drop index", minimum=1)
        if str(drop_index) != key or not isinstance(blobs, list) or len(blobs) > MAX_ITEMS_PER_DROP:
            raise SessionStateError("session drop item list is invalid")
        decoded_drops[drop_index] = [_decode_blob(blob) for blob in blobs]
    temp_pack = record.get("temp_pack")
    if not isinstance(temp_pack, list) or len(temp_pack) > MAX_TEMP_ITEMS:
        raise SessionStateError("session temp pack is invalid")
    decoded_temp_pack = []
    for entry in temp_pack:
        if not isinstance(entry, list) or len(entry) != 2:
            raise SessionStateError("session temp pack entry is invalid")
        decoded_temp_pack.append(
            (_integer(entry[0], "temp pack instance id"), _decode_blob(entry[1]))
        )
    dungeon = record.get("dungeon")
    if not isinstance(dungeon, list) or len(dungeon) != 4:
        raise SessionStateError("session dungeon state is invalid")
    decoded_dungeon = [
        _integer(dungeon[0], "dungeon id"),
        _number(dungeon[1], "dungeon started at"),
        _integer(dungeon[2], "dungeon progress"),
        _integer(dungeon[3], "dungeon mode", minimum=-1),
    ]
    fishing_cost = record.get("fishing_cost")
    if fishing_cost is not None:
        if not isinstance(fishing_cost, list) or len(fishing_cost) != 2:
            raise SessionStateError("session fishing cost is invalid")
        fishing_cost = [
            _integer(fishing_cost[0], "fishing cost item"),
            _integer(fishing_cost[1], "fishing cost count", minimum=1),
        ]
    fishing_info = record.get("fishing_fish_info")
    if fishing_info is not None and not isinstance(fishing_info, dict):
        raise SessionStateError("session fishing result is invalid")
    if not isinstance(record.get("fishing"), bool):
        raise SessionStateError("session fishing flag is invalid")
    return {
        "session_generation": record["session_generation"],
        "drop_items": decoded_drops,
        "temp_pack": decoded_temp_pack,
        "dungeon": decoded_dungeon,
        "dungeon_token": str(record.get("dungeon_token", "") or ""),
        "chat_channel_id": _integer(
            record.get("chat_channel_id", 1), "chat channel id", minimum=1
        ),
        "fishing": record["fishing"],
        "fishing_token": str(record.get("fishing_token", "") or ""),
        "fishing_cost": tuple(fishing_cost) if fishing_cost is not None else None,
        "fishing_finish_at": _number(
            record.get("fishing_finish_at", 0), "fishing finish at"
        ),
        "fishing_fish_id": _integer(
            record.get("fishing_fish_id", 0), "fishing fish id"
        ),
        "fishing_fish_info": fishing_info,
    }


def restore(session):
    record = load(session.player_id)
    if record is None:
        return None
    session.drop_items = record["drop_items"]
    session.temp_pack = record["temp_pack"]
    session.dungeon = record["dungeon"]
    session.dungeon_token = record["dungeon_token"]
    session.chat_channel_id = record["chat_channel_id"]
    session.fishing = record["fishing"]
    session.fishing_token = record["fishing_token"]
    session.fishing_cost = record["fishing_cost"]
    session.fishing_finish_at = record["fishing_finish_at"]
    session.fishing_fish_id = record["fishing_fish_id"]
    session.fishing_fish_info = record["fishing_fish_info"]
    return record


def clear(session):
    with db.transaction():
        db.del_kv(session.player_id, NAMESPACE, STATE_KEY)
