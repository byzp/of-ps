import re

import utils.db as db

MAX_VALUE_BYTES = 64 * 1024
_KEY = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_NAMESPACE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")


def _validate(channel_id, namespace, key):
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id < 0:
        raise ValueError("channel state id is invalid")
    if not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace):
        raise ValueError("channel state namespace is invalid")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("channel state key is invalid")


def get(channel_id, namespace, key):
    _validate(channel_id, namespace, key)
    row = db.db.execute(
        "SELECT v FROM channel_kv WHERE channel_id=? AND ns=? AND k=?",
        (channel_id, namespace, key),
    ).fetchone()
    return bytes(row[0]) if row is not None else None


def set(channel_id, namespace, key, value):
    _validate(channel_id, namespace, key)
    if not isinstance(value, (bytes, bytearray)) or len(value) > MAX_VALUE_BYTES:
        raise ValueError("channel state value is invalid")
    db.db.execute(
        "INSERT OR REPLACE INTO channel_kv(channel_id, ns, k, v) VALUES (?, ?, ?, ?)",
        (channel_id, namespace, key, bytes(value)),
    )


def delete(channel_id, namespace, key):
    _validate(channel_id, namespace, key)
    db.db.execute(
        "DELETE FROM channel_kv WHERE channel_id=? AND ns=? AND k=?",
        (channel_id, namespace, key),
    )
