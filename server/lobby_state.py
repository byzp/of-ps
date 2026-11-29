"""Lobby snapshot persistence and host lease primitives."""

import base64
import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from threading import Lock, RLock

from google.protobuf.message import DecodeError
from proto.net_pb2 import PlayerRecorderData
from server import shared_projection
from server.scene_data import export_scene_snapshots, import_scene_snapshots

STATE_VERSION = 1
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_PROJECTIONS = 4096
MAX_SCENES = 256
MAX_CHANNELS_PER_SCENE = 256
MAX_PLAYERS_PER_CHANNEL = 4096
MAX_SCENE_PAYLOAD_BYTES = 1024 * 1024
MAX_IDENTIFIER_LENGTH = 256
MAX_COORDINATE = 10_000_000.0


class LobbyStateError(ValueError):
    pass


class StaleEpochError(LobbyStateError):
    pass


def capture_lobby_state(host_id, epoch, channel_id=None):
    if channel_id is not None and (
        not isinstance(channel_id, str) or not channel_id
    ):
        raise LobbyStateError("lobby state channel_id is invalid")
    scene_snapshots = {}
    with shared_projection.store.locked():
        for scene_id, channels in export_scene_snapshots().items():
            scene_snapshots[str(scene_id)] = {}
            for scene_channel_id, players in channels.items():
                scene_snapshots[str(scene_id)][str(scene_channel_id)] = {
                    str(player_id): base64.b64encode(payload).decode("ascii")
                    for player_id, payload in players.items()
                }
        projections = {
            str(player_id): projection
            for player_id, projection in shared_projection.store.snapshot().items()
        }
    state = {
        "version": STATE_VERSION,
        "host_id": str(host_id),
        "epoch": int(epoch),
        "captured_at": time.time(),
        **shared_projection.store.roster_metadata(),
        "projections": projections,
        "scene_snapshots": scene_snapshots,
    }
    if channel_id is not None:
        state["channel_id"] = channel_id
    return validate_lobby_state(state)


def _integer(value, label, minimum=0, maximum=2**63 - 1):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or value > maximum
    ):
        raise LobbyStateError(f"{label} is invalid")
    return value


def _identifier(value, label):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_IDENTIFIER_LENGTH
    ):
        raise LobbyStateError(f"{label} is invalid")
    return value


def _numeric_id_key(value, label, minimum=1):
    if not isinstance(value, str) or not value or len(value) > 20:
        raise LobbyStateError(f"{label} is invalid")
    try:
        parsed = int(value)
    except ValueError as error:
        raise LobbyStateError(f"{label} is invalid") from error
    if str(parsed) != value:
        raise LobbyStateError(f"{label} is invalid")
    return _integer(parsed, label, minimum=minimum)


def validate_lobby_state(state):
    if not isinstance(state, dict):
        raise LobbyStateError("lobby state must be an object")
    try:
        encoded_size = len(
            json.dumps(
                state,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        )
    except (TypeError, ValueError, RecursionError) as error:
        raise LobbyStateError("lobby state is not valid JSON data") from error
    if encoded_size > MAX_STATE_BYTES:
        raise LobbyStateError("lobby state exceeds the size limit")
    if isinstance(state.get("version"), bool) or state.get("version") != STATE_VERSION:
        raise LobbyStateError("unsupported lobby state version")
    _identifier(state.get("host_id"), "lobby state host_id")
    if "channel_id" in state:
        _identifier(state["channel_id"], "lobby state channel_id")
    epoch = _integer(state.get("epoch"), "lobby state epoch", minimum=1)
    captured_at = state.get("captured_at")
    if (
        isinstance(captured_at, bool)
        or not isinstance(captured_at, (int, float))
        or not math.isfinite(captured_at)
        or captured_at < 0
    ):
        raise LobbyStateError("lobby state captured_at is invalid")
    if "failover_at" in state:
        failover_at = state["failover_at"]
        if (
            isinstance(failover_at, bool)
            or not isinstance(failover_at, (int, float))
            or not math.isfinite(failover_at)
            or failover_at < 0
        ):
            raise LobbyStateError("lobby state failover_at is invalid")
    projections = state.get("projections")
    if not isinstance(projections, dict) or len(projections) > MAX_PROJECTIONS:
        raise LobbyStateError("lobby state projections are invalid")
    for field, default, minimum in (
        ("config_generation", 1, 1),
        ("authority_epoch", epoch, 1),
        ("roster_seq", 0, 0),
    ):
        _integer(state.get(field, default), f"lobby state {field}", minimum=minimum)
    for player_key, projection in projections.items():
        player_id = _numeric_id_key(player_key, "projection player_id")
        if not isinstance(projection, dict):
            raise LobbyStateError("projection must be an object")
        if (
            not isinstance(projection.get("player_id"), int)
            or isinstance(projection.get("player_id"), bool)
            or projection.get("player_id") != player_id
        ):
            raise LobbyStateError("projection player_id mismatch")
        for field, minimum in (
            ("scene_id", 1),
            ("channel_id", 1),
            ("char_id", 0),
            ("version", 1),
            ("action_id", 0),
            ("emoji_id", 0),
        ):
            _integer(
                projection.get(field, 0 if field in ("char_id", "action_id", "emoji_id") else None),
                f"projection {field}",
                minimum=minimum,
                maximum=2**32 - 1 if field in ("action_id", "emoji_id") else 2**63 - 1,
            )
        for field in ("position", "rotation"):
            vector = projection.get(field)
            if not isinstance(vector, (list, tuple)) or len(vector) != 3:
                raise LobbyStateError(f"projection {field} is invalid")
            for value in vector:
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or abs(value) > MAX_COORDINATE
                ):
                    raise LobbyStateError(f"projection {field} is invalid")
        updated_at = projection.get("updated_at", 0.0)
        if (
            isinstance(updated_at, bool)
            or not isinstance(updated_at, (int, float))
            or not math.isfinite(updated_at)
            or updated_at < 0
        ):
            raise LobbyStateError("projection updated_at is invalid")
        if not isinstance(projection.get("restored", True), bool):
            raise LobbyStateError("projection restored flag is invalid")

    scene_snapshots = state.get("scene_snapshots")
    if not isinstance(scene_snapshots, dict) or len(scene_snapshots) > MAX_SCENES:
        raise LobbyStateError("lobby state scene snapshots are invalid")
    for scene_key, channels in scene_snapshots.items():
        _numeric_id_key(scene_key, "scene snapshot scene_id")
        if not isinstance(channels, dict) or len(channels) > MAX_CHANNELS_PER_SCENE:
            raise LobbyStateError("lobby state scene channels are invalid")
        for channel_key, players in channels.items():
            _numeric_id_key(channel_key, "scene snapshot channel_id")
            if not isinstance(players, dict) or len(players) > MAX_PLAYERS_PER_CHANNEL:
                raise LobbyStateError("lobby state scene players are invalid")
            for player_key, payload in players.items():
                _numeric_id_key(player_key, "scene snapshot player_id")
                if not isinstance(payload, str) or len(payload) > (
                    (MAX_SCENE_PAYLOAD_BYTES + 2) // 3
                ) * 4:
                    raise LobbyStateError("lobby state scene payload is invalid")
    return state


def restore_lobby_state(
    state, current_epoch=0, allow_equal=False, authority_epoch=None
):
    validate_lobby_state(state)
    if authority_epoch is not None and (
        isinstance(authority_epoch, bool)
        or not isinstance(authority_epoch, int)
        or authority_epoch < 1
    ):
        raise LobbyStateError("current authority epoch is invalid")
    epoch = int(state["epoch"])
    if epoch < current_epoch or (epoch == current_epoch and not allow_equal):
        raise StaleEpochError(
            f"lobby state epoch {epoch} is stale; current epoch is {current_epoch}"
        )

    projections = state["projections"]
    try:
        for player_id, projection in projections.items():
            if not isinstance(projection, dict):
                raise LobbyStateError("projection must be an object")
            if projection.get("player_id") != int(player_id):
                raise LobbyStateError("projection player_id mismatch")
            for field in ("scene_id", "channel_id", "char_id", "version"):
                value = projection.get(field, 0)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise LobbyStateError(f"projection {field} is invalid")
            if projection["version"] < 1:
                raise LobbyStateError("projection version is invalid")
            for field in ("position", "rotation"):
                vector = projection.get(field)
                if not isinstance(vector, (list, tuple)) or len(vector) != 3:
                    raise LobbyStateError(f"projection {field} is invalid")
                if any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    for value in vector
                ):
                    raise LobbyStateError(f"projection {field} is invalid")
            updated_at = projection.get("updated_at", 0.0)
            if (
                isinstance(updated_at, bool)
                or not isinstance(updated_at, (int, float))
                or not math.isfinite(updated_at)
                or updated_at < 0
            ):
                raise LobbyStateError("projection updated_at is invalid")
            if not isinstance(projection.get("restored", True), bool):
                raise LobbyStateError("projection restored flag is invalid")
    except (TypeError, ValueError) as error:
        if isinstance(error, LobbyStateError):
            raise
        raise LobbyStateError("projection data is invalid") from error

    decoded_scene_snapshots = {}
    try:
        for scene_id, channels in state["scene_snapshots"].items():
            decoded_scene_snapshots[int(scene_id)] = {}
            for channel_id, players in channels.items():
                decoded_players = decoded_scene_snapshots[int(scene_id)][
                    int(channel_id)
                ] = {}
                for player_id, payload in players.items():
                    recorder = PlayerRecorderData()
                    decoded = base64.b64decode(payload, validate=True)
                    if len(decoded) > MAX_SCENE_PAYLOAD_BYTES:
                        raise LobbyStateError("lobby state scene payload is too large")
                    recorder.ParseFromString(decoded)
                    decoded_players[int(player_id)] = recorder.SerializeToString()
    except (TypeError, ValueError, DecodeError) as error:
        raise LobbyStateError("lobby state scene snapshot encoding is invalid") from error

    shared_projection.store.restore(
        projections,
        roster_seq=state.get("roster_seq", 0),
        config_generation=state.get("config_generation", 1),
        authority_epoch=(
            state.get("authority_epoch", epoch)
            if authority_epoch is None
            else authority_epoch
        ),
    )
    import_scene_snapshots(decoded_scene_snapshots)
    return epoch


_state_path_locks = {}
_state_path_locks_guard = Lock()


def _state_path_lock(target):
    with _state_path_locks_guard:
        return _state_path_locks.setdefault(target, RLock())


@contextmanager
def _locked_state_file(target):
    with _state_path_lock(target):
        lock_path = target + ".lock"
        with open(lock_path, "a+b") as lock_handle:
            lock_handle.seek(0, os.SEEK_END)
            if lock_handle.tell() == 0:
                lock_handle.write(b"\0")
                lock_handle.flush()
            lock_handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                lock_handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _write_lobby_state(target, state):
    temporary = target + ".tmp-" + uuid.uuid4().hex
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def persist_lobby_state(path, state):
    validate_lobby_state(state)
    target = os.path.abspath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with _locked_state_file(target):
        current = load_lobby_state(target)
        if current is not None:
            if state["epoch"] < current["epoch"] or (
                state["epoch"] == current["epoch"]
                and state["host_id"] != current["host_id"]
            ):
                raise StaleEpochError(
                    f"lobby state epoch {state['epoch']} from {state['host_id']} "
                    f"cannot replace epoch {current['epoch']} from {current['host_id']}"
                )
        _write_lobby_state(target, state)


def load_lobby_state(path):
    try:
        if os.path.getsize(path) > MAX_STATE_BYTES:
            raise LobbyStateError("lobby state exceeds the size limit")
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise LobbyStateError("unable to read lobby state") from error
    return validate_lobby_state(state)


def prepare_lobby_failover(path, new_host_id, expected_epoch=None):
    if not isinstance(new_host_id, str) or not new_host_id:
        raise LobbyStateError("new host_id is invalid")
    target = os.path.abspath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with _locked_state_file(target):
        state = load_lobby_state(target)
        if state is None:
            raise LobbyStateError("lobby state does not exist")
        if expected_epoch is not None and state["epoch"] != int(expected_epoch):
            raise StaleEpochError(
                f"lobby state epoch {state['epoch']} does not match {expected_epoch}"
            )
        state["host_id"] = new_host_id
        state["epoch"] += 1
        state["failover_at"] = time.time()
        _write_lobby_state(target, state)
        return state


class LobbyHostLease:
    def __init__(self, host_id, epoch=1, lease_seconds=10.0, clock=time.monotonic):
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.host_id = str(host_id)
        self.epoch = int(epoch)
        self.lease_seconds = float(lease_seconds)
        self._clock = clock
        self._lock = Lock()
        self._lease_until = self._clock() + self.lease_seconds

    def renew(self, epoch=None):
        with self._lock:
            if epoch is not None and int(epoch) != self.epoch:
                raise StaleEpochError("cannot renew a lease with a stale epoch")
            current = self._clock()
            if current >= self._lease_until:
                raise StaleEpochError("cannot renew an expired host lease")
            self._lease_until = current + self.lease_seconds

    def is_valid(self, now=None):
        with self._lock:
            current = self._clock() if now is None else now
            return current < self._lease_until

    def assert_valid(self, now=None):
        if not self.is_valid(now):
            raise StaleEpochError("host lease has expired")

    def acquire_if_expired(self, host_id, now=None):
        with self._lock:
            current = self._clock() if now is None else now
            if current < self._lease_until:
                return False
            self.host_id = str(host_id)
            self.epoch += 1
            self._lease_until = current + self.lease_seconds
            return True

    def snapshot(self):
        with self._lock:
            return {
                "host_id": self.host_id,
                "epoch": self.epoch,
                "lease_until": self._lease_until,
            }


_active_lease = None
_active_lease_lock = Lock()


def activate_host_lease(lease):
    global _active_lease
    with _active_lease_lock:
        _active_lease = lease


def deactivate_host_lease(lease):
    global _active_lease
    with _active_lease_lock:
        if _active_lease is lease:
            _active_lease = None


def host_lease_is_valid():
    with _active_lease_lock:
        lease = _active_lease
    return lease is None or lease.is_valid()


def assert_host_authority():
    with _active_lease_lock:
        lease = _active_lease
    if lease is not None:
        lease.assert_valid()
