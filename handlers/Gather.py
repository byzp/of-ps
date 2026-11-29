import base64
import json
import logging
import random
import time
import uuid

from config import Config
from network.msg_id import MsgId
from network.packet_handler import PacketHandler, packet_handler
from proto.net_pb2 import GatherReq, GatherRsp, PackNotice, StatusCode
import utils.db as db
from server import entity_authority
from utils import achieve_track, item_mgr, refresh
from utils.pb_create import make_Achieve
from utils.res_loader import res

logger = logging.getLogger(__name__)
INTENT_NAMESPACE = "gather_intents"


def _load_intent(session, point_key):
    raw = db.get_kv(session.player_id, INTENT_NAMESPACE, point_key)
    if raw is None:
        return None
    try:
        value = json.loads(bytes(raw).decode("utf-8"))
    except (TypeError, ValueError, UnicodeDecodeError) as error:
        raise item_mgr.EconomyConfigError("gather intent is invalid") from error
    if not isinstance(value, dict) or value.get("status") not in (
        "prepared",
        "completed",
        "aborted",
    ):
        raise item_mgr.EconomyConfigError("gather intent is invalid")
    return value


def _save_intent(session, point_key, intent):
    db.set_kv(
        session.player_id,
        INTENT_NAMESPACE,
        point_key,
        json.dumps(intent, ensure_ascii=False, separators=(",", ":")).encode(),
    )


def _ensure_intent_state(authority, intent):
    current = authority.state(intent["domain"], intent["entity_id"])
    if current is None:
        return False
    if (
        current["state_version"] == intent["next_state_version"]
        and current["state"].get("claim_token") == intent["token"]
    ):
        return True
    if current["state_version"] == intent["state_version"]:
        authority.update_state(
            intent["domain"],
            intent["entity_id"],
            intent["state_version"],
            intent["next_state"],
        )
        return True
    return False


def _complete_gather_intent(session, point_key):
    with (
        item_mgr.player_lock(session.player_id),
        item_mgr.deferred_notifications(),
        db.transaction(),
    ):
        intent = _load_intent(session, point_key)
        if intent is None or intent["status"] == "aborted":
            return None
        if intent["status"] == "completed":
            rsp = GatherRsp()
            rsp.ParseFromString(base64.b64decode(intent["rsp_b64"], validate=True))
            pack = PackNotice()
            pack.ParseFromString(base64.b64decode(intent["pack_b64"], validate=True))
            return rsp, pack, False
        count = item_mgr.validate_counter(
            int(db.get_kv(session.player_id, "gather_daily", intent["daily_key"], 0) or 0),
            label="gather daily count",
        )
        if count != intent["base_count"]:
            intent["status"] = "aborted"
            _save_intent(session, point_key, intent)
            return None
        rsp = GatherRsp(status=StatusCode.StatusCode_OK)
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        item_mgr.grant_items(
            session.player_id,
            [tuple(reward) for reward in intent["reward"]],
            rsp_items=rsp.items,
            pack_notice=pack,
            session=session,
        )
        new_count = item_mgr.checked_add(
            count, 1, limit=Config.ECONOMY_UINT32_MAX
        )
        db.set_kv(session.player_id, "gather_daily", intent["daily_key"], new_count)
        db.set_kv(
            session.player_id,
            "gather_points",
            point_key,
            intent["cooldown_until"],
        )
        rsp.index = intent["entity_id"]
        rsp.item_level = 1
        rsp.group_gather_limit.gather_group_id = intent["group_id"]
        rsp.group_gather_limit.gather_limit.gather_type = intent["gtype"]
        rsp.group_gather_limit.gather_limit.gather_num = new_count
        rsp.group_gather_limit.gather_limit.gather_limit_num = max(intent["limit"], 1)
        rsp.scene_gather_limit.scene_id = intent["scene_id"]
        rsp.scene_gather_limit.gather_limits.add().CopyFrom(
            rsp.group_gather_limit.gather_limit
        )
        intent["status"] = "completed"
        intent["expires_at"] = time.time() + 300
        intent["rsp_b64"] = base64.b64encode(rsp.SerializeToString()).decode("ascii")
        intent["pack_b64"] = base64.b64encode(pack.SerializeToString()).decode("ascii")
        _save_intent(session, point_key, intent)
        return rsp, pack, True


def _rows(sheet, table):
    section = res.get(sheet, {}).get(table, {})
    rows = section.get("datas", ()) if isinstance(section, dict) else ()
    return rows if isinstance(rows, (list, tuple)) else ()


def _scene_rows():
    section = res.get("ScenesConfigAsset", {}).get("Scenes", ())
    rows = section.get("datas", ()) if isinstance(section, dict) else section
    return rows if isinstance(rows, (list, tuple)) else ()


def _resolve_point(session, index, reward_id):
    """索引和奖励必须同时属于服务端当前场景的真实采集点。"""
    item_mgr.validate_counter(index, allow_zero=False, label="gather point index")
    scene = next(
        (row for row in _scene_rows() if row.get("ID") == session.scene_id),
        None,
    )
    if scene is None:
        raise item_mgr.EconomyConfigError("missing gather scene config")
    gather_id = None
    for group in scene.get("GatherPointSetInfo") or ():
        for point in group.get("GatherPointSets") or ():
            for pointer in point.get("LifeGatherPointers") or ():
                if pointer.get("Index") == index:
                    gather_id = pointer.get("GatherID")
                    break
            if gather_id is not None:
                break
        if gather_id is not None:
            break
    if gather_id is None:
        raise item_mgr.EconomyConfigError("gather point is not in current scene")
    group = next((row for row in _rows("Gather", "gather") if row.get("i_d") == gather_id), None)
    if group is None:
        raise item_mgr.EconomyConfigError("missing gather group config")
    info = next(
        (
            row
            for row in group.get("gather_group_info", ())
            if row.get("reward") == reward_id
        ),
        None,
    )
    if info is None:
        raise item_mgr.EconomyConfigError("gather reward does not belong to point")
    return group, info


def _revert_gather_state(authority, domain, entity_id, state_version, state):
    try:
        authority.update_state(
            domain,
            entity_id,
            state_version + 1,
            state,
        )
        return True
    except entity_authority.OwnershipError:
        logger.warning("Unable to revert gather state", exc_info=True)
        return False


def recover_pending(session):
    authority = entity_authority.active()
    if authority is None or authority.store is None:
        return 0
    recovered = 0
    for point_key in db.get_kv_keys(session.player_id, INTENT_NAMESPACE):
        try:
            intent = _load_intent(session, point_key)
            if intent is None:
                continue
            if intent["status"] == "aborted":
                current = authority.state(intent["domain"], intent["entity_id"])
                if (
                    current is not None
                    and current["state_version"] == intent["next_state_version"]
                    and current["state"].get("claim_token") == intent["token"]
                ):
                    if not _revert_gather_state(
                        authority,
                        intent["domain"],
                        intent["entity_id"],
                        intent["next_state_version"],
                        intent["previous_state"],
                    ):
                        continue
                with db.transaction():
                    db.del_kv(session.player_id, INTENT_NAMESPACE, point_key)
                continue
            if intent["status"] != "prepared":
                if float(intent.get("expires_at", 0)) <= time.time():
                    with db.transaction():
                        db.del_kv(session.player_id, INTENT_NAMESPACE, point_key)
                continue
            if not _ensure_intent_state(authority, intent):
                intent["status"] = "aborted"
                _save_intent(session, point_key, intent)
                with db.transaction():
                    db.del_kv(session.player_id, INTENT_NAMESPACE, point_key)
                continue
            completed = _complete_gather_intent(session, point_key)
            if completed is None:
                current = authority.state(intent["domain"], intent["entity_id"])
                if (
                    current is not None
                    and current["state_version"] == intent["next_state_version"]
                    and current["state"].get("claim_token") == intent["token"]
                ):
                    if not _revert_gather_state(
                        authority,
                        intent["domain"],
                        intent["entity_id"],
                        intent["next_state_version"],
                        intent["previous_state"],
                    ):
                        continue
                with db.transaction():
                    db.del_kv(session.player_id, INTENT_NAMESPACE, point_key)
                continue
            rsp, pack, newly_completed = completed
            if newly_completed and pack.items:
                session.send(MsgId.PackNotice, pack, 0)
            recovered += 1
        except Exception:
            logger.exception("Unable to recover gather intent %s", point_key)
    return recovered


@packet_handler(MsgId.GatherReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GatherReq()
        req.ParseFromString(data)
        rsp = GatherRsp()
        try:
            group, info = _resolve_point(
                session, req.gather_item.index, req.gather_item.reward
            )
            reward = next(
                (
                    row
                    for row in _rows("Gather", "gather_reward")
                    if row.get("i_d") == info["reward"]
                ),
                None,
            )
            choices = list(reward.get("gather_reward_group_info", ())) if reward else []
            normal = [choice for choice in choices if not choice.get("lucky")]
            lucky = [choice for choice in choices if choice.get("lucky")]
            if not normal:
                raise item_mgr.EconomyConfigError("missing normal gather reward")
            for choice in choices:
                item_mgr.validate_count(choice.get("count", 1), label="gather reward count")
                item_mgr.validate_item_id(choice.get("item_i_d"))
            gtype = int(info.get("new_weapon_type", 0))
            item_mgr.validate_counter(gtype, label="gather type")
            column = {
                4: "butterfly_num",
                5: "water_num",
                6: "pick_num",
                7: "wood_num",
                8: "stone_num",
                15: "stone_num",
            }.get(gtype)
            if column is None:
                raise item_mgr.EconomyConfigError("unsupported gather type")
            rules = _rows("Gather", "gather_rule")
            if not rules:
                raise item_mgr.EconomyConfigError("missing gather rule")
            limit = item_mgr.validate_counter(
                int(rules[0].get(column, 0) or 0),
                allow_zero=True,
                label="gather limit",
            )
            if not 0 <= Config.GATHER_LUCKY_CHANCE <= 1:
                raise item_mgr.EconomyConfigError("invalid gather lucky chance")
            item_mgr.validate_count(
                Config.GATHER_POINT_REFRESH_SECONDS, label="gather cooldown"
            )
            item_mgr.validate_counter(group["i_d"], label="gather group id")
        except (item_mgr.EconomyConfigError, KeyError, TypeError, ValueError):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.GatherRsp, rsp, packet_id)
            return

        daily_key = f"{column}:{refresh.day_index()}"
        point_key = f"{session.scene_id}:{session.channel_id}:{req.gather_item.index}"
        authority = entity_authority.active()
        if authority is None:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.GatherRsp, rsp, packet_id)
            return
        ownership_domain = entity_authority.entity_domain(
            "gather", session.scene_id, session.channel_id
        )
        try:
            authority.assert_owner(
                ownership_domain,
                req.gather_item.index,
                require_shared=Config.LINK_OTHER_SERVER,
            )
        except entity_authority.OwnershipError:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.GatherRsp, rsp, packet_id)
            return
        now = int(time.time())
        state_record = authority.state(ownership_domain, req.gather_item.index)
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        if state_record is not None:
            rsp.status = StatusCode.StatusCode_GATHER_LIMIT
            newly_completed = False
            try:
                intent = _load_intent(session, point_key)
            except item_mgr.EconomyConfigError:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.GatherRsp, rsp, packet_id)
                return
            if intent is not None and (
                intent["status"] == "aborted"
                or (
                    intent["status"] == "completed"
                    and now >= int(intent["cooldown_until"])
                )
            ):
                with db.transaction():
                    db.del_kv(session.player_id, INTENT_NAMESPACE, point_key)
                intent = None
            if intent is None and float(
                state_record["state"].get("respawn_at", 0)
            ) > now:
                rsp.status = StatusCode.StatusCode_GATHER_LIMIT
                session.send(MsgId.GatherRsp, rsp, packet_id)
                return
            state_claimed = False
            try:
                if intent is not None and intent["status"] == "prepared":
                    state_claimed = _ensure_intent_state(authority, intent)
                    if state_claimed:
                        completed = _complete_gather_intent(session, point_key)
                        if completed is not None:
                            rsp.CopyFrom(completed[0])
                            pack.CopyFrom(completed[1])
                            newly_completed = completed[2]
                    else:
                        intent["status"] = "aborted"
                        _save_intent(session, point_key, intent)
                elif intent is not None and intent["status"] == "completed":
                    completed = _complete_gather_intent(session, point_key)
                    if completed is not None:
                        rsp.CopyFrom(completed[0])
                        pack.CopyFrom(completed[1])
                elif intent is None:
                    with (
                        item_mgr.player_lock(session.player_id),
                        db.transaction(),
                    ):
                        cooldown = item_mgr.validate_counter(
                            int(db.get_kv(session.player_id, "gather_points", point_key, 0) or 0),
                            label="gather cooldown",
                        )
                        count = item_mgr.validate_counter(
                            int(db.get_kv(session.player_id, "gather_daily", daily_key, 0) or 0),
                            label="gather daily count",
                        )
                        if cooldown <= now and not (limit and count >= limit):
                            use_lucky = bool(lucky) and random.random() < Config.GATHER_LUCKY_CHANCE
                            choice = random.choice(lucky if use_lucky else normal)
                            token = uuid.uuid4().hex
                            next_state = {
                                **state_record["state"],
                                "respawn_at": now + Config.GATHER_POINT_REFRESH_SECONDS,
                                "last_gather_at": now,
                                "claim_token": token,
                            }
                            intent = {
                                "status": "prepared",
                                "token": token,
                                "domain": ownership_domain,
                                "entity_id": req.gather_item.index,
                                "scene_id": session.scene_id,
                                "state_version": state_record["state_version"],
                                "next_state_version": state_record["state_version"] + 1,
                                "previous_state": state_record["state"],
                                "next_state": next_state,
                                "reward": [[choice["item_i_d"], int(choice.get("count", 1))]],
                                "group_id": group["i_d"],
                                "gtype": gtype,
                                "limit": limit,
                                "daily_key": daily_key,
                                "base_count": count,
                                "cooldown_until": item_mgr.checked_add(
                                    now,
                                    Config.GATHER_POINT_REFRESH_SECONDS,
                                    limit=Config.ECONOMY_UINT32_MAX,
                                ),
                            }
                            _save_intent(session, point_key, intent)
                    if intent is not None:
                        state_claimed = _ensure_intent_state(authority, intent)
                        if state_claimed:
                            completed = _complete_gather_intent(session, point_key)
                            if completed is not None:
                                rsp.CopyFrom(completed[0])
                                pack.CopyFrom(completed[1])
                                newly_completed = completed[2]
                        else:
                            intent["status"] = "aborted"
                            _save_intent(session, point_key, intent)
            except item_mgr.EconomyConfigError:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                if intent is not None and intent["status"] == "prepared":
                    intent["status"] = "aborted"
                    _save_intent(session, point_key, intent)
            except entity_authority.OwnershipError:
                rsp.status = StatusCode.StatusCode_GATHER_LIMIT
                if intent is not None and intent["status"] == "prepared":
                    intent["status"] = "aborted"
                    _save_intent(session, point_key, intent)
            if rsp.status != StatusCode.StatusCode_OK and state_claimed:
                _revert_gather_state(
                    authority,
                    ownership_domain,
                    req.gather_item.index,
                    intent["next_state_version"],
                    intent["previous_state"],
                )
            rsp.index = req.gather_item.index
            rsp.item_level = 1
            session.send(MsgId.GatherRsp, rsp, packet_id)
            if rsp.status != StatusCode.StatusCode_OK:
                return
            if newly_completed:
                for item in rsp.items:
                    make_Achieve(session, item.main_item.item_id)
                    achieve_track.report(
                        session,
                        "gather",
                        match=item.main_item.item_id,
                        amount=item.main_item.base_item.num,
                        wt=gtype,
                    )
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
            return

        try:
            with (
                item_mgr.player_lock(session.player_id),
                item_mgr.deferred_notifications(),
                db.transaction(),
            ):
                cooldown = item_mgr.validate_counter(
                    int(db.get_kv(session.player_id, "gather_points", point_key, 0) or 0),
                    label="gather cooldown",
                )
                count = item_mgr.validate_counter(
                    int(db.get_kv(session.player_id, "gather_daily", daily_key, 0) or 0),
                    label="gather daily count",
                )
                if cooldown > now:
                    rsp.status = StatusCode.StatusCode_GATHER_LIMIT
                elif limit and count >= limit:
                    rsp.status = StatusCode.StatusCode_GATHER_LIMIT
                else:
                    use_lucky = bool(lucky) and random.random() < Config.GATHER_LUCKY_CHANCE
                    choice = random.choice(lucky if use_lucky else normal)
                    item_mgr.grant_items(
                        session.player_id,
                        [(choice["item_i_d"], int(choice.get("count", 1)))],
                        rsp_items=rsp.items,
                        pack_notice=pack,
                        session=session,
                    )
                    new_count = item_mgr.checked_add(
                        count, 1, limit=Config.ECONOMY_UINT32_MAX
                    )
                    db.set_kv(session.player_id, "gather_daily", daily_key, new_count)
                    db.set_kv(
                        session.player_id,
                        "gather_points",
                        point_key,
                        item_mgr.checked_add(
                            now,
                            Config.GATHER_POINT_REFRESH_SECONDS,
                            limit=Config.ECONOMY_UINT32_MAX,
                        ),
                    )
                    rsp.status = StatusCode.StatusCode_OK
                    rsp.group_gather_limit.gather_group_id = group["i_d"]
                    rsp.group_gather_limit.gather_limit.gather_type = gtype
                    rsp.group_gather_limit.gather_limit.gather_num = new_count
                    rsp.group_gather_limit.gather_limit.gather_limit_num = max(limit, 1)
                    rsp.scene_gather_limit.scene_id = session.scene_id
                    rsp.scene_gather_limit.gather_limits.add().CopyFrom(
                        rsp.group_gather_limit.gather_limit
                    )
        except Exception:
            raise
        rsp.index = req.gather_item.index
        rsp.item_level = 1
        session.send(MsgId.GatherRsp, rsp, packet_id)
        if rsp.status != StatusCode.StatusCode_OK:
            return
        for item in rsp.items:
            make_Achieve(session, item.main_item.item_id)
            achieve_track.report(
                session,
                "gather",
                match=item.main_item.item_id,
                amount=item.main_item.base_item.num,
                wt=gtype,
            )
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)
