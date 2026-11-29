"""Versioned online-roster replication through the channel authority log."""

import json
from threading import Lock, RLock

from server import shared_projection
from server.scene_data import _session_list as session_list, lock_session

_active = None
_active_lock = RLock()
MAX_ROSTER_BYTES = 1024 * 1024
MAX_MEMBERS = 4096


def activate(replicator):
    global _active
    with _active_lock:
        _active = replicator


def deactivate(replicator):
    global _active
    with _active_lock:
        if _active is replicator:
            _active = None


def active():
    with _active_lock:
        return _active


class RosterReplicator:
    def __init__(self, authority, credential_provider, paused=False):
        self.authority = authority
        self._credential_provider = (
            credential_provider
            if callable(credential_provider)
            else lambda: credential_provider
        )
        self._last_members = None
        self._publish_lock = Lock()
        self._paused = bool(paused)
        self._publish_pending = False

    @property
    def credential(self):
        return self._credential_provider()

    def _current_members(self):
        with lock_session:
            members = [
                {
                    "player_id": int(session.player_id),
                    "scene_id": int(session.scene_id),
                    "channel_id": int(session.channel_id),
                    "remote": bool(getattr(session, "remote", False)),
                    "server_name": getattr(session, "server_name", ""),
                }
                for session in session_list
                if getattr(session, "running", False)
                and getattr(session, "logged_in", False)
            ]
        members.sort(key=lambda item: item["player_id"])
        return members

    def restore(self):
        credential = self.credential
        raw = self.authority.load_roster(credential.channel_id)
        members = []
        if raw is not None:
            if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_ROSTER_BYTES:
                raise ValueError("stored roster size is invalid")
            try:
                value = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("stored roster encoding is invalid") from error
            if not isinstance(value, dict) or not isinstance(value.get("members"), list):
                raise ValueError("stored roster members are invalid")
            members = value["members"]
            if len(members) > MAX_MEMBERS:
                raise ValueError("stored roster has too many members")
            for member in members:
                if not isinstance(member, dict):
                    raise ValueError("stored roster member is invalid")
                for field, minimum in (
                    ("player_id", 1),
                    ("scene_id", 1),
                    ("channel_id", 1),
                ):
                    item = member.get(field)
                    if (
                        isinstance(item, bool)
                        or not isinstance(item, int)
                        or item < minimum
                    ):
                        raise ValueError("stored roster member id is invalid")
                if not isinstance(member.get("remote", False), bool):
                    raise ValueError("stored roster member remote flag is invalid")
                if not isinstance(member.get("server_name", ""), str) or len(
                    member.get("server_name", "")
                ) > 256:
                    raise ValueError("stored roster member server name is invalid")
            config_generation = value.get("config_generation", 1)
            authority_epoch = value.get(
                "authority_epoch", getattr(credential, "app_term", 1)
            )
            roster_seq = value.get("roster_seq", 0)
            for item, minimum in (
                (config_generation, 1),
                (authority_epoch, 1),
                (roster_seq, 0),
            ):
                if (
                    isinstance(item, bool)
                    or not isinstance(item, int)
                    or item < minimum
                ):
                    raise ValueError("stored roster metadata is invalid")
            if config_generation > getattr(credential, "config_generation", 1):
                raise ValueError("stored roster config generation is newer than authority")
            if authority_epoch > getattr(credential, "app_term", 1):
                raise ValueError("stored roster authority epoch is newer than authority")
            current = shared_projection.store.roster_metadata()
            shared_projection.store.advance_metadata(
                getattr(credential, "config_generation", 1),
                getattr(credential, "app_term", 1),
                max(current["roster_seq"], roster_seq),
            )
        self._last_members = self._current_members()
        self.reconcile_projections()
        return members

    def reconcile_projections(self):
        with lock_session:
            active_player_ids = {
                int(session.player_id)
                for session in session_list
                if getattr(session, "running", False)
                and getattr(session, "logged_in", False)
            }
        return shared_projection.store.mark_connection_state(active_player_ids)

    def pause(self):
        with self._publish_lock:
            self._paused = True

    def resume(self):
        with self._publish_lock:
            self._paused = False
            self._publish_pending = False
            return self._publish()

    def publish(self):
        with self._publish_lock:
            if self._paused:
                self._publish_pending = True
                return None
            return self._publish()

    def _publish(self):
        credential = self.credential
        members = self._current_members()
        if members != self._last_members:
            shared_projection.store.bump_roster()
            self._last_members = members
        metadata = shared_projection.store.roster_metadata()
        value = json.dumps(
            {**metadata, "members": members},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        current = self.authority.load_roster(credential.channel_id)
        if current is not None:
            try:
                previous = json.loads(current)
                previous_version = (
                    int(previous["config_generation"]),
                    int(previous["authority_epoch"]),
                    int(previous["roster_seq"]),
                )
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise ValueError("stored roster metadata is invalid") from error
            candidate_version = (
                metadata["config_generation"],
                metadata["authority_epoch"],
                metadata["roster_seq"],
            )
            if candidate_version < previous_version:
                raise ValueError("stale roster cannot replace a newer roster")
        self.authority.commit_roster(credential, value)
        return value
