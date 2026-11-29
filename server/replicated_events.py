"""Idempotent strong-mode event records stored through channel authority."""

import base64
import hashlib
import json
import logging

from threading import RLock

from server.etcd_authority import AuthorityError
from utils import metrics as metrics_registry

logger = logging.getLogger(__name__)

_active_log = None
_active_log_lock = RLock()


class EventConflictError(RuntimeError):
    pass


def activate(log):
    global _active_log
    with _active_log_lock:
        _active_log = log


def deactivate(log):
    global _active_log
    with _active_log_lock:
        if _active_log is log:
            _active_log = None


def active_log():
    with _active_log_lock:
        return _active_log


class ReplicatedEventLog:
    def __init__(self, authority, credential_provider):
        self.authority = authority
        self._credential_provider = (
            credential_provider
            if callable(credential_provider)
            else lambda: credential_provider
        )

    @property
    def credential(self):
        return self._credential_provider()

    @staticmethod
    def _encode(payload, response, applied=False, fingerprint=None):
        value = {
            "payload": base64.b64encode(payload).decode("ascii"),
            "response": base64.b64encode(response).decode("ascii"),
            "applied": bool(applied),
        }
        if fingerprint is not None:
            value["fingerprint"] = fingerprint
        return json.dumps(value, separators=(",", ":")).encode()

    @staticmethod
    def _decode(record):
        try:
            raw = record["value"] if isinstance(record, dict) else record
            value = json.loads(raw)
            return (
                base64.b64decode(value["payload"], validate=True),
                base64.b64decode(value["response"], validate=True),
                bool(value.get("applied", False)),
                value.get("fingerprint"),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise EventConflictError("stored event record is invalid") from error

    def _key(
        self,
        member_id,
        session_generation,
        channel_id,
        message_type,
        event_seq,
        credential=None,
    ):
        credential = credential or self.credential
        identity = json.dumps(
            [
                int(member_id),
                int(session_generation),
                int(channel_id),
                str(message_type),
                int(event_seq),
            ],
            separators=(",", ":"),
        ).encode()
        digest = hashlib.sha256(identity).hexdigest()
        return f"{self.authority.prefix}/{credential.channel_id}/events/{digest}"

    def append_once(
        self,
        member_id,
        session_generation,
        channel_id,
        message_type,
        event_seq,
        payload,
        response,
        fingerprint=None,
    ):
        credential = self.credential
        key = self._key(
            member_id,
            session_generation,
            channel_id,
            message_type,
            event_seq,
            credential=credential,
        )
        value = self._encode(payload, response, fingerprint=fingerprint)
        committed, stored = self.authority.commit_event(credential, key, value)
        if not committed:
            stored_payload, stored_response, _, stored_fingerprint = self._decode(stored)
            if fingerprint is not None and stored_fingerprint is not None:
                conflicts = stored_fingerprint != fingerprint
            else:
                conflicts = stored_payload != payload
            if conflicts:
                metrics_registry.metrics.inc("ofps.events.conflicts_total")
                raise EventConflictError("event key was reused with a different payload")
            metrics_registry.metrics.inc("ofps.events.replayed_total")
            return stored_response, False
        return response, True

    def append(
        self,
        member_id,
        session_generation,
        channel_id,
        message_type,
        event_seq,
        payload,
        response,
    ):
        response, _ = self.append_once(
            member_id,
            session_generation,
            channel_id,
            message_type,
            event_seq,
            payload,
            response,
        )
        return response

    def recover_record(
        self, member_id, session_generation, channel_id, message_type, event_seq
    ):
        key = self._key(
            member_id, session_generation, channel_id, message_type, event_seq
        )
        record = self.authority.client.range(key)
        if record is None:
            return None
        return self._decode(record)

    def recover_response(
        self, member_id, session_generation, channel_id, message_type, event_seq
    ):
        record = self.recover_record(
            member_id, session_generation, channel_id, message_type, event_seq
        )
        if record is None:
            return None
        return record[1]

    def mark_applied(
        self,
        member_id,
        session_generation,
        channel_id,
        message_type,
        event_seq,
    ):
        credential = self.credential
        key = self._key(
            member_id,
            session_generation,
            channel_id,
            message_type,
            event_seq,
            credential=credential,
        )
        record = self.authority.client.range(key)
        if record is None:
            return False
        payload, response, applied, fingerprint = self._decode(record)
        if applied:
            return True
        value = self._encode(payload, response, applied=True, fingerprint=fingerprint)
        try:
            self.authority.client.compare_and_put(
                key,
                record["version"],
                value,
                0,
                authority_compare=(credential.key, credential.key_revision),
            )
        except (AuthorityError, EventConflictError) as error:
            logger.warning("Unable to mark replicated event applied: %s", error)
            return False
        metrics_registry.metrics.inc("ofps.events.applied_total")
        return True
