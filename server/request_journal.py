import base64
import binascii
import hashlib
import json
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from google.protobuf.message import DecodeError
from network.msg_id import MsgId

logger = logging.getLogger(__name__)

NAMESPACE = "request_journal"
RECORD_VERSION = 2
MAX_RECORDS = 256
MAX_RECORD_BYTES = 8 * 1024 * 1024
MAX_RESPONSES = 4
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
RETENTION_SECONDS = 7 * 24 * 60 * 60
PENDING_LEASE_MS = 5 * 60 * 1000

JOURNALED_MESSAGE_IDS = frozenset(
    (
        MsgId.CharacterEquipUpdateReq,
        MsgId.TempPackItemDropReq,
        MsgId.TempPackItemStoreReq,
        MsgId.TempPackSortReq,
        MsgId.TempPackWearEquipReq,
        MsgId.MPTeamCreateReq,
        MsgId.MPTeamDismissReq,
        MsgId.MPTeamGameModeChangeReq,
        MsgId.MPTeamInviteReq,
        MsgId.MPTeamJoinReq,
        MsgId.MPTeamKickMemberReq,
        MsgId.MPTeamQuitReq,
        MsgId.MPTeamRenameReq,
        MsgId.DungeonEnterReq,
        MsgId.DungeonExitReq,
        MsgId.MonsterDeadReq,
        MsgId.PickupReq,
        MsgId.TreasureBoxPickupReq,
        MsgId.GomokuOnlinePlayerLeaveReq,
        MsgId.GomokuOnlinePlayerPlaceStoneReq,
        MsgId.GomokuOnlinePlayerReadyReq,
        MsgId.GomokuOnlinePlayerStartPlayReq,
        MsgId.ShopBuyReq,
        MsgId.GachaReq,
        MsgId.BuyGameCoinReq,
        MsgId.PlayerEnergyBuyReq,
        MsgId.PlayerVitalityBuyReq,
        MsgId.ActivitySandbagHitReq,
        MsgId.ActivitySandbagRewardReq,
        MsgId.ActivityKoiUseItemReq,
        MsgId.ChallengeStateUpdateReq,
        MsgId.GamePlayRewardReq,
        MsgId.DungeonTaskFinishRewardReq,
        MsgId.DungeonStarRewardReq,
        MsgId.DungeonSweepReq,
        MsgId.ItemSweepReq,
        MsgId.ClaimQuestRewardReq,
        MsgId.CollectionRewardReq,
        MsgId.ExploreRewardReq,
        MsgId.ExploreCollectRewardReq,
        MsgId.IntervalRewardReq,
        MsgId.ManualFlagRewardReq,
        MsgId.SupplyBoxRewardReq,
        MsgId.ActivityQuestRewardReq,
        MsgId.ActivityRegularRewardReq,
        MsgId.AbyssQuestRewardReq,
        MsgId.ActivityGiftRewardReq,
        MsgId.GetActivityBattlePassLevelRewardReq,
        MsgId.GetActivityBattlePassQuestRewardReq,
        MsgId.ActivityInviteRewardClaimReq,
        MsgId.ActivityRecallRewardClaimReq,
        MsgId.MonthCardRewardReq,
        MsgId.BossRushQuestRewardReq,
        MsgId.RestaurantGameOperateReq,
        MsgId.RestaurantGameEatReq,
        MsgId.RestaurantGameQuestRewardReq,
        MsgId.TreasureIllustrationRewardReq,
        MsgId.GetTreasureAchieveRewardReq,
        MsgId.GomokuSinglePlayerRewardReq,
    )
)


class RequestRecoveryRequired(RuntimeError):
    pass


class RequestPendingError(RequestRecoveryRequired):
    pass


class RequestConflictError(RequestRecoveryRequired):
    pass


class RequestQuarantinedError(RequestRecoveryRequired):
    pass


class RequestJournalError(RequestRecoveryRequired):
    pass


@dataclass
class _Capture:
    session: object
    msg_id: int
    packet_id: int
    responses: list = field(default_factory=list)


_current_capture = ContextVar("ofps_request_journal_capture", default=None)


def _db():
    from utils import db

    return db


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _key(session_generation, msg_id, packet_id, fingerprint=None):
    if int(packet_id) == 0:
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise ValueError("zero packet_id requests require a fingerprint")
        return f"v2:0:{int(session_generation)}:{int(msg_id)}:{fingerprint}"
    return f"v1:{int(session_generation)}:{int(msg_id)}:{int(packet_id)}"


def _record_key(record):
    return _key(
        record["session_generation"],
        record["msg_id"],
        record["packet_id"],
        record["fingerprint"],
    )


def _fingerprint(msg_id, data):
    return hashlib.sha256(bytes(data)).hexdigest()


def _encode_record(record):
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_RECORD_BYTES:
        raise RequestJournalError("request journal record too large")
    return encoded


def _decode_record(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_RECORD_BYTES:
        raise RequestJournalError("invalid request journal record")
    try:
        record = json.loads(raw)
        if (
            not isinstance(record, dict)
            or record.get("version") not in (1, RECORD_VERSION)
            or not _is_int(record.get("player_id"))
            or record["player_id"] <= 0
            or not _is_int(record.get("session_generation"))
            or record["session_generation"] <= 0
            or not _is_int(record.get("channel_id"))
            or not _is_int(record.get("msg_id"))
            or not _is_int(record.get("packet_id"))
            or record["packet_id"] < 0
            or not isinstance(record.get("fingerprint"), str)
            or len(record["fingerprint"]) != 64
            or record.get("status") not in ("pending", "completed", "quarantined")
            or not _is_int(record.get("created_at_ms"))
            or not isinstance(record.get("responses"), list)
            or len(record["responses"]) > MAX_RESPONSES
            or (
                "owner" in record
                and (not isinstance(record["owner"], str) or not record["owner"])
            )
            or (
                "lease_until_ms" in record
                and (not _is_int(record["lease_until_ms"]) or record["lease_until_ms"] < 0)
            )
        ):
            raise RequestJournalError("invalid request journal record")
        for response in record["responses"]:
            if (
                not isinstance(response, dict)
                or not _is_int(response.get("msg_id"))
                or not _is_int(response.get("packet_id"))
                or not isinstance(response.get("data"), str)
            ):
                raise RequestJournalError("invalid request journal response")
            decoded = base64.b64decode(response["data"], validate=True)
            if len(decoded) > MAX_RESPONSE_BYTES:
                raise RequestJournalError("request journal response too large")
        if record["status"] == "completed" and not _is_int(record.get("completed_at_ms")):
            raise RequestJournalError("invalid request journal completion")
        return record
    except RequestJournalError:
        raise
    except (KeyError, TypeError, ValueError, binascii.Error, json.JSONDecodeError) as error:
        raise RequestJournalError("invalid request journal record") from error


def _load(player_id, key):
    raw = _db().get_kv(player_id, NAMESPACE, key)
    return _decode_record(raw) if raw is not None else None


def _quarantine_pending_locked(player_id, key, record, now_ms, error):
    record["status"] = "quarantined"
    record["quarantined_at_ms"] = now_ms
    record["error"] = str(error)[:512]
    _db().set_kv(player_id, NAMESPACE, key, _encode_record(record))
    logger.warning(
        "Quarantining expired request journal record player=%s msg=%s packet=%s",
        record["player_id"],
        record["msg_id"],
        record["packet_id"],
    )


def _prune_locked(player_id):
    keys = _db().get_kv_keys(player_id, NAMESPACE)
    now_ms = int(time.time() * 1000)
    completed = []
    for key in list(keys):
        record = _load(player_id, key)
        if record["status"] == "pending":
            lease_until = record.get(
                "lease_until_ms", record["created_at_ms"] + PENDING_LEASE_MS
            )
            if lease_until <= now_ms:
                _quarantine_pending_locked(
                    player_id, key, record, now_ms, "request execution lease expired"
                )
        elif record["status"] == "completed":
            completed.append(record)
    completed.sort(key=lambda item: item["completed_at_ms"])
    for record in completed:
        if record["completed_at_ms"] >= now_ms - RETENTION_SECONDS * 1000:
            break
        key = _record_key(record)
        if _db().get_kv(player_id, NAMESPACE, key) is not None:
            _db().del_kv(player_id, NAMESPACE, key)
            keys.remove(key)
    if len(keys) >= MAX_RECORDS:
        raise RequestJournalError("request journal is full of retained requests")


def _claim(session, msg_id, packet_id, fingerprint):
    player_id = int(session.player_id)
    key = _key(session.session_generation, msg_id, packet_id, fingerprint)
    with _db().transaction():
        existing = _load(player_id, key)
        if existing is not None:
            if existing["status"] == "pending":
                lease_until = existing.get(
                    "lease_until_ms", existing["created_at_ms"] + PENDING_LEASE_MS
                )
                if lease_until <= int(time.time() * 1000):
                    _quarantine_pending_locked(
                        player_id,
                        key,
                        existing,
                        int(time.time() * 1000),
                        "request execution lease expired",
                    )
            return key, existing, False
        _prune_locked(player_id)
        now_ms = int(time.time() * 1000)
        record = {
            "version": RECORD_VERSION,
            "player_id": player_id,
            "session_generation": int(session.session_generation),
            "channel_id": int(session.channel_id),
            "msg_id": int(msg_id),
            "packet_id": int(packet_id),
            "fingerprint": fingerprint,
            "status": "pending",
            "owner": f"{os.getpid()}:{time.time_ns()}",
            "lease_until_ms": now_ms + PENDING_LEASE_MS,
            "created_at_ms": now_ms,
            "responses": [],
        }
        _db().set_kv(player_id, NAMESPACE, key, _encode_record(record))
        return key, record, True


def _complete(player_id, key, fingerprint, responses):
    with _db().transaction():
        record = _load(player_id, key)
        if (
            record is None
            or record["status"] != "pending"
            or record["fingerprint"] != fingerprint
        ):
            raise RequestJournalError("request journal changed while handler was running")
        record["status"] = "completed"
        record["completed_at_ms"] = int(time.time() * 1000)
        record["responses"] = responses
        _db().set_kv(player_id, NAMESPACE, key, _encode_record(record))


def _quarantine(player_id, key, error):
    try:
        with _db().transaction():
            record = _load(player_id, key)
            if record is None or record["status"] != "pending":
                return
            record["status"] = "quarantined"
            record["quarantined_at_ms"] = int(time.time() * 1000)
            record["error"] = str(error)[:512]
            _db().set_kv(player_id, NAMESPACE, key, _encode_record(record))
    except Exception:
        logger.exception("Unable to quarantine request journal record %s", key)


def capture_response(session, msg_id, data, packet_id, is_bin):
    capture = _current_capture.get()
    if (
        capture is None
        or capture.session is not session
        or capture.packet_id != packet_id
        or (capture.packet_id == 0 and msg_id != capture.msg_id + 1)
    ):
        return False
    if len(capture.responses) >= MAX_RESPONSES or len(data) > MAX_RESPONSE_BYTES:
        raise RequestJournalError("request response exceeds journal limits")
    capture.responses.append(
        {
            "msg_id": int(msg_id),
            "packet_id": int(packet_id),
            "is_bin": bool(is_bin),
            "data": base64.b64encode(bytes(data)).decode("ascii"),
        }
    )
    return True


def _flush(session, responses):
    for response in responses:
        session.send(
            response["msg_id"],
            base64.b64decode(response["data"], validate=True),
            response["packet_id"],
            True,
        )


def _replay(session, record, fingerprint):
    if record["fingerprint"] != fingerprint:
        raise RequestConflictError("packet_id was reused with a different request")
    if record["status"] == "pending":
        raise RequestPendingError("request has an unresolved execution record")
    if record["status"] == "quarantined":
        raise RequestQuarantinedError("request was quarantined after an uncertain failure")
    _flush(session, record["responses"])


def execute(session, msg_id, data, packet_id, callback):
    if (
        packet_id < 0
        or msg_id not in JOURNALED_MESSAGE_IDS
        or not getattr(session, "logged_in", False)
        or not getattr(session, "player_id", 0)
        or not getattr(session, "session_generation", 0)
    ):
        return callback()

    fingerprint = _fingerprint(msg_id, data)
    key, record, claimed = _claim(session, msg_id, packet_id, fingerprint)
    if not claimed:
        _replay(session, record, fingerprint)
        return None

    capture = _Capture(session=session, msg_id=msg_id, packet_id=packet_id)
    token = _current_capture.set(capture)
    try:
        try:
            callback()
        except DecodeError as error:
            responses = [
                {
                    "msg_id": int(msg_id + 1),
                    "packet_id": int(packet_id),
                    "is_bin": True,
                    "data": base64.b64encode(b"\x08\x02").decode("ascii"),
                }
            ]
            try:
                _complete(int(session.player_id), key, fingerprint, responses)
            except Exception as journal_error:
                _quarantine(int(session.player_id), key, journal_error)
                raise journal_error
            raise error
        except Exception as error:
            _quarantine(int(session.player_id), key, error)
            raise
        if not capture.responses:
            error = RequestJournalError("handler completed without a journaled response")
            _quarantine(int(session.player_id), key, error)
            raise error
        try:
            _complete(int(session.player_id), key, fingerprint, capture.responses)
        except Exception as error:
            _quarantine(int(session.player_id), key, error)
            raise
    finally:
        _current_capture.reset(token)
    _flush(session, capture.responses)
    return None


def cleanup(player_id):
    with _db().transaction():
        _prune_locked(int(player_id))
