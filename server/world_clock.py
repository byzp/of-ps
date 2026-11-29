import json
import math

from server import channel_state

NAMESPACE = "world_clock"
KEY = "state"
CHANNEL_ID = 0
PERSIST_INTERVAL_SECONDS = 60.0


def load(now, speed_multiplier):
    raw = channel_state.get(CHANNEL_ID, NAMESPACE, KEY)
    if raw is None:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid world clock state") from error
    if not isinstance(record, dict) or record.get("version") != 1:
        raise ValueError("invalid world clock state")
    game_time = record.get("game_time_seconds")
    wall_time = record.get("wall_time")
    if (
        isinstance(game_time, bool)
        or not isinstance(game_time, (int, float))
        or not math.isfinite(game_time)
        or game_time < 0
        or isinstance(wall_time, bool)
        or not isinstance(wall_time, (int, float))
        or not math.isfinite(wall_time)
        or wall_time < 0
    ):
        raise ValueError("invalid world clock state")
    return game_time + max(0.0, now - wall_time) * speed_multiplier


def save(game_time_seconds, now):
    if (
        isinstance(game_time_seconds, bool)
        or not isinstance(game_time_seconds, (int, float))
        or not math.isfinite(game_time_seconds)
        or game_time_seconds < 0
        or isinstance(now, bool)
        or not isinstance(now, (int, float))
        or not math.isfinite(now)
        or now < 0
    ):
        raise ValueError("invalid world clock state")
    value = json.dumps(
        {
            "version": 1,
            "game_time_seconds": game_time_seconds,
            "wall_time": now,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    channel_state.set(CHANNEL_ID, NAMESPACE, KEY, value)
