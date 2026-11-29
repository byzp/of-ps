"""Gateway recovery state: sessions, watermarks, pending requests and responses."""

from dataclasses import dataclass, field
import base64
import binascii
import json
from threading import RLock


MAX_SESSIONS = 4096
MAX_SEQUENCE_KEYS = 16384
MAX_PENDING_RECORDS = 8192
MAX_RESPONSE_RECORDS = 8192
MAX_WATERMARKS = 4096
MAX_BLOB_BYTES = 4 * 1024 * 1024


class GatewayStateError(ValueError):
    pass


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise GatewayStateError(f"{name} must be a positive integer")
    return value


def _nonnegative_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GatewayStateError(f"{name} must be a non-negative integer")
    return value


def _decode_key(key, parts):
    if not isinstance(key, str):
        raise GatewayStateError("gateway record key must be text")
    try:
        value = json.loads(key)
    except (TypeError, ValueError) as error:
        raise GatewayStateError("gateway record key is invalid") from error
    if not isinstance(value, list) or len(value) != parts:
        raise GatewayStateError("gateway record key has the wrong shape")
    for item in value:
        if not isinstance(item, str) or not item.isdigit() or str(int(item)) != item:
            raise GatewayStateError("gateway record key contains an invalid identifier")
        _positive_int(int(item), "gateway record identifier")
    return [int(item) for item in value]


def _validate_blob(value):
    if not isinstance(value, dict) or value.get("encoding") != "base64":
        return
    if set(value) != {"encoding", "value"} or not isinstance(value["value"], str):
        raise GatewayStateError("gateway blob envelope is invalid")
    try:
        decoded = base64.b64decode(value["value"], validate=True)
    except (ValueError, binascii.Error) as error:
        raise GatewayStateError("gateway blob is not valid base64") from error
    if len(decoded) > MAX_BLOB_BYTES:
        raise GatewayStateError("gateway blob exceeds the size limit")


@dataclass
class GatewayState:
    sessions: dict = field(default_factory=dict)
    next_event_seq: dict = field(default_factory=dict)
    watermarks: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    responses: dict = field(default_factory=dict)
    leader_credential: dict = field(default_factory=dict)

    def to_dict(self):
        return {
            "version": 1,
            "sessions": self.sessions,
            "next_event_seq": self.next_event_seq,
            "watermarks": self.watermarks,
            "pending": self.pending,
            "responses": self.responses,
            "leader_credential": self.leader_credential,
        }

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or value.get("version") != 1:
            raise GatewayStateError("unsupported gateway state")
        state = cls()
        for name in (
            "sessions",
            "next_event_seq",
            "watermarks",
            "pending",
            "responses",
            "leader_credential",
        ):
            data = value.get(name, {})
            if not isinstance(data, dict):
                raise GatewayStateError(f"invalid gateway {name}")
            setattr(state, name, data)

        if len(state.sessions) > MAX_SESSIONS:
            raise GatewayStateError("gateway session table exceeds the limit")
        for key, record in state.sessions.items():
            member_id = _decode_key(key, 1)[0]
            if not isinstance(record, dict) or set(record) != {
                "member_id",
                "session_generation",
                "channel_id",
            }:
                raise GatewayStateError("gateway session record is invalid")
            if (
                _positive_int(record["member_id"], "member_id") != member_id
                or _positive_int(record["session_generation"], "session_generation") < 1
                or _positive_int(record["channel_id"], "channel_id") < 1
            ):
                raise GatewayStateError("gateway session record is inconsistent")

        if len(state.next_event_seq) > MAX_SEQUENCE_KEYS:
            raise GatewayStateError("gateway sequence table exceeds the limit")
        for key, sequence in state.next_event_seq.items():
            _decode_key(key, 3)
            _positive_int(sequence, "event sequence")

        if len(state.watermarks) > MAX_WATERMARKS:
            raise GatewayStateError("gateway watermark table exceeds the limit")
        for channel_id, watermark in state.watermarks.items():
            if not isinstance(channel_id, str) or not channel_id.isdigit():
                raise GatewayStateError("gateway watermark channel is invalid")
            _positive_int(int(channel_id), "watermark channel")
            if not isinstance(watermark, list) or len(watermark) != 3:
                raise GatewayStateError("gateway watermark is invalid")
            _positive_int(watermark[0], "watermark config generation")
            _positive_int(watermark[1], "watermark authority epoch")
            _nonnegative_int(watermark[2], "watermark roster sequence")

        for name, limit in (
            ("pending", MAX_PENDING_RECORDS),
            ("responses", MAX_RESPONSE_RECORDS),
        ):
            records = getattr(state, name)
            if len(records) > limit:
                raise GatewayStateError(f"gateway {name} table exceeds the limit")
            for key, payload in records.items():
                _decode_key(key, 4)
                _validate_blob(payload)

        if state.leader_credential:
            if not isinstance(state.leader_credential, dict):
                raise GatewayStateError("gateway leader credential is invalid")
            host_id = state.leader_credential.get("host_id")
            if not isinstance(host_id, str) or not host_id:
                raise GatewayStateError("gateway leader host is invalid")
            _positive_int(
                state.leader_credential.get("app_term"), "leader application term"
            )
            if "config_generation" in state.leader_credential:
                _positive_int(
                    state.leader_credential["config_generation"],
                    "leader config generation",
                )
        return state


def encrypted_gateway_state(path, entropy=b"ofps-gateway-state-v1"):
    from utils import secure_store

    def read():
        try:
            with open(path, "rb") as stream:
                return stream.read()
        except FileNotFoundError:
            return None

    return PersistentGatewayState(
        encrypt=lambda value: secure_store.protect_bytes(value, entropy),
        decrypt=lambda value: secure_store.unprotect_bytes(value, entropy),
        write=lambda value: secure_store.atomic_write(path, value),
        read=read,
    )


_active_state = None


def activate(state):
    global _active_state
    if not isinstance(state, PersistentGatewayState):
        raise GatewayStateError("active gateway state must be persistent")
    _active_state = state


def deactivate():
    global _active_state
    _active_state = None


def active():
    return _active_state


class PersistentGatewayState:
    def __init__(self, state=None, encrypt=None, decrypt=None, write=None, read=None):
        self.state = state or GatewayState()
        self._encrypt = encrypt
        self._decrypt = decrypt
        self._write = write
        self._read = read
        self._lock = RLock()

    @staticmethod
    def _key(*parts):
        return json.dumps([str(part) for part in parts], separators=(",", ":"))

    def bind_session(self, member_id, session_generation, channel_id):
        member_id = _positive_int(member_id, "member_id")
        session_generation = _positive_int(session_generation, "session_generation")
        channel_id = _positive_int(channel_id, "channel_id")
        with self._lock:
            key = self._key(member_id)
            if key not in self.state.sessions and len(self.state.sessions) >= MAX_SESSIONS:
                raise GatewayStateError("gateway session table is full")
            previous = self.state.sessions.get(key)
            self.state.sessions[key] = {
                "member_id": member_id,
                "session_generation": session_generation,
                "channel_id": channel_id,
            }
            try:
                self.flush()
            except Exception:
                if previous is None:
                    self.state.sessions.pop(key, None)
                else:
                    self.state.sessions[key] = previous
                raise

    def session(self, member_id):
        with self._lock:
            value = self.state.sessions.get(self._key(member_id))
            return dict(value) if value else None

    def next_event_seq(self, member_id, session_generation, channel_id):
        member_id = _positive_int(member_id, "member_id")
        session_generation = _positive_int(session_generation, "session_generation")
        channel_id = _positive_int(channel_id, "channel_id")
        key = self._key(member_id, session_generation, channel_id)
        with self._lock:
            if key not in self.state.next_event_seq and len(self.state.next_event_seq) >= MAX_SEQUENCE_KEYS:
                raise GatewayStateError("gateway sequence table is full")
            previous = self.state.next_event_seq.get(key, 0)
            value = previous + 1
            self.state.next_event_seq[key] = value
            try:
                self.flush()
            except Exception:
                if previous:
                    self.state.next_event_seq[key] = previous
                else:
                    self.state.next_event_seq.pop(key, None)
                raise
            return value

    @staticmethod
    def _pack_blob(value):
        if isinstance(value, bytes):
            return {
                "encoding": "base64",
                "value": base64.b64encode(value).decode("ascii"),
            }
        return value

    @staticmethod
    def _unpack_blob(value):
        if isinstance(value, dict) and value.get("encoding") == "base64":
            return base64.b64decode(value["value"], validate=True)
        return value

    def set_pending(self, member_id, session_generation, channel_id, event_seq, payload):
        key = self._key(
            _positive_int(member_id, "member_id"),
            _positive_int(session_generation, "session_generation"),
            _positive_int(channel_id, "channel_id"),
            _positive_int(event_seq, "event_seq"),
        )
        packed = self._pack_blob(payload)
        _validate_blob(packed)
        with self._lock:
            if key not in self.state.pending and len(self.state.pending) >= MAX_PENDING_RECORDS:
                raise GatewayStateError("gateway pending table is full")
            previous = self.state.pending.get(key)
            self.state.pending[key] = packed
            try:
                self.flush()
            except Exception:
                if previous is None:
                    self.state.pending.pop(key, None)
                else:
                    self.state.pending[key] = previous
                raise

    def complete(self, member_id, session_generation, channel_id, event_seq, response):
        key = self._key(member_id, session_generation, channel_id, event_seq)
        with self._lock:
            if key not in self.state.responses and len(self.state.responses) >= MAX_RESPONSE_RECORDS:
                raise GatewayStateError("gateway response table is full")
            previous_response = self.state.responses.get(key)
            previous_pending = self.state.pending.get(key)
            self.state.responses[key] = self._pack_blob(response)
            self.state.pending.pop(key, None)
            try:
                self.flush()
            except Exception:
                if previous_response is None:
                    self.state.responses.pop(key, None)
                else:
                    self.state.responses[key] = previous_response
                if previous_pending is not None:
                    self.state.pending[key] = previous_pending
                raise

    def recover_response(self, member_id, session_generation, channel_id, event_seq):
        key = self._key(member_id, session_generation, channel_id, event_seq)
        with self._lock:
            return self._unpack_blob(self.state.responses.get(key))

    def set_watermark(self, channel_id, config_generation, authority_epoch, roster_seq):
        value = (
            int(config_generation),
            int(authority_epoch),
            int(roster_seq),
        )
        if min(value) < 0 or value[0] < 1 or value[1] < 1:
            raise GatewayStateError("invalid channel watermark")
        with self._lock:
            key = str(channel_id)
            if key not in self.state.watermarks and len(self.state.watermarks) >= MAX_WATERMARKS:
                raise GatewayStateError("gateway watermark table is full")
            previous = self.state.watermarks.get(key)
            self.state.watermarks[key] = list(value)
            try:
                self.flush()
            except Exception:
                if previous is None:
                    self.state.watermarks.pop(str(channel_id), None)
                else:
                    self.state.watermarks[str(channel_id)] = previous
                raise

    def watermark(self, channel_id):
        with self._lock:
            value = self.state.watermarks.get(str(channel_id), [1, 1, 0])
            return tuple(value)

    def set_leader_credential(self, credential):
        with self._lock:
            previous = self.state.leader_credential
            self.state.leader_credential = dict(credential)
            try:
                self.flush()
            except Exception:
                self.state.leader_credential = previous
                raise

    def flush(self):
        if self._write is None:
            return
        if self._encrypt is None:
            raise GatewayStateError("gateway persistence requires encryption")
        payload = json.dumps(
            self.state.to_dict(), ensure_ascii=False, separators=(",", ":")
        ).encode()
        self._write(self._encrypt(payload))

    def load(self):
        if self._read is None:
            return self.state
        if self._decrypt is None:
            raise GatewayStateError("gateway persistence requires decryption")
        encrypted = self._read()
        if encrypted is None:
            return self.state
        try:
            value = json.loads(self._decrypt(encrypted))
        except Exception as error:
            raise GatewayStateError("unable to decrypt gateway state") from error
        self.state = GatewayState.from_dict(value)
        return self.state
