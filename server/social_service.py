"""跨服好友、在线状态与私聊业务。

稳定身份始终是 (来源服 LINK_SERVER_ID, 原始玩家 UID)。客户端只认识本服分配
的远程别名，因此所有对客户端的响应都把稳定身份重新映射成别名，并把跨服
好友昵称显示为 ``[服务器名]原昵称``。
"""

import logging

from network import remote_link, social_link
from network.msg_id import MsgId
from proto.net_pb2 import (
    ChatChannelType,
    ChatMsgData,
    ChatMsgNotice,
    FriendHandleNotice,
    FriendHandleType,
    FriendStatus,
    PackNotice,
    PlayerBriefInfo,
    SocialEnvelope,
    SocialIntimacySet,
    SocialWishGrant,
    SocialWishQuery,
    SocialWishWanted,
    StatusCode,
    WishListBuyNotice,
    WishListByFriendIdRsp,
)
from server import scene_data
import utils.db as db
from utils.pb_create import make_PlayerBriefInfo

logger = logging.getLogger(__name__)

_OK = int(StatusCode.StatusCode_OK)
_NONE = int(FriendStatus.FriendStatus_NONE)
_APPLY = int(FriendStatus.FriendStatus_APPLY)
_FRIEND = int(FriendStatus.FriendStatus_FRIEND)
_BLACK = int(FriendStatus.FriendStatus_BLACK)


def _local_sessions(player_id):
    return [
        s for s in scene_data.get_session()
        if not getattr(s, "remote", False) and s.player_id == player_id
    ]


def _send_local(player_id, msg_id, message, packet_id=0):
    for session in _local_sessions(player_id):
        session.send(msg_id, message, packet_id)


def _report_new_friend(player_id):
    sessions = _local_sessions(player_id)
    if not sessions:
        return
    try:
        from utils import achieve_track
        achieve_track.report(sessions[0], "new_friend")
    except Exception:
        logger.debug("report new_friend achievement failed", exc_info=True)


def _brief_for_local(player_id, online=None):
    try:
        brief = make_PlayerBriefInfo(player_id)
    except Exception:
        logger.exception("build local brief failed: %s", player_id)
        brief = PlayerBriefInfo(player_id=player_id)
    if online is not None:
        brief.is_online = bool(online)
    return brief


def _brief_bytes_local(player_id, online=None):
    return _brief_for_local(player_id, online).SerializeToString()


def _parse_brief(blob):
    if not blob:
        return None
    try:
        brief = PlayerBriefInfo()
        brief.ParseFromString(bytes(blob))
        return brief
    except Exception:
        logger.warning("invalid PlayerBriefInfo payload", exc_info=True)
        return None


def _label_for(uid, fallback=""):
    return str(remote_link.get_server_label_for_uid(uid) or fallback or "").strip()


def _display_name(label, name):
    name = str(name or "")
    label = str(label or "").strip()
    if not label:
        return name
    prefix = f"[{label}]"
    if name.startswith(prefix):
        return name
    return prefix + name


def _remote_brief(server_uid, player_id, row=None, alias=None, server_name="", label=""):
    """取远程玩家最新名片（在线目录优先，离线用关系表缓存）。"""
    if not alias:
        alias = remote_link.alias_for_remote(server_uid, player_id, server_name, label)
    if not alias:
        return None
    blob = remote_link.get_remote_brief(server_uid, player_id)
    brief = _parse_brief(blob)
    if brief is None and row is not None:
        brief = _parse_brief(row.get("peer_profile"))
    if brief is None:
        if row is None:
            return None
        brief = PlayerBriefInfo()
    brief.player_id = int(alias)
    brief.is_online = bool(remote_link.is_remote_online(server_uid, player_id))
    if not brief.nick_name:
        brief.nick_name = str((row or {}).get("peer_name") or "") or f"p{player_id}"
    return brief


def _ensure_profile(player_id, server_uid, peer_id, *, label="", profile=b"", row=None):
    """缓存对方名片/显示服名，不改变好友状态和备注字段。"""
    brief = _parse_brief(profile)
    name = brief.nick_name if brief is not None else str((row or {}).get("peer_name") or "")
    db.ensure_cross_friend(
        player_id,
        server_uid,
        peer_id,
        server_label=_label_for(server_uid, label),
        peer_name=name,
        profile=profile or None,
    )


# ---------------------------------------------------------------------------
# 本服发起的操作（客户端 handler 调用）
# ---------------------------------------------------------------------------


def request_friend(session, target_alias):
    """返回 (StatusCode, accepted)。target_alias 必须指向已连通的跨服玩家。"""
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), False
    uid, target = info["server_uid"], int(info["player_id"])
    if uid == remote_link.get_server_uid() or target == session.player_id:
        return int(StatusCode.StatusCode_FRIEND_EXIST), False
    owner = session.player_id
    label = _label_for(uid, info.get("server_label", ""))
    row = db.get_cross_friend(owner, uid, target)
    status = int(row["friend_status"]) if row else None
    if status == _BLACK:
        return int(StatusCode.StatusCode_FRIEND_BLACK), False
    if status == _FRIEND:
        return int(StatusCode.StatusCode_FRIEND_EXIST), False

    profile = _brief_bytes_local(owner, True)
    if status == _APPLY:
        # 对方已申请我，互相添加直接确认（与本服 request_friend 语义一致）。
        rpc_status, reply = social_link.call_remote(
            uid, SocialEnvelope.FRIEND_ACCEPT, target, profile, from_player_id=owner
        )
        if rpc_status != _OK:
            return rpc_status, False
        _ensure_profile(owner, uid, target, label=label, profile=reply, row=row)
        db.set_cross_friend_info(owner, uid, target, "friend_status", _FRIEND)
        alias_target = remote_link.alias_for_remote(
            uid, target, info.get("server_name", ""), label
        )
        _send_local(
            owner,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_ADD,
                target_player_id=alias_target,
            ),
        )
        _report_new_friend(owner)
        return _OK, True

    rpc_status, reply = social_link.call_remote(
        uid, SocialEnvelope.FRIEND_ADD, target, profile, from_player_id=owner
    )
    if rpc_status != _OK:
        return rpc_status, False
    target_brief = _parse_brief(reply)
    db.ensure_cross_friend(
        owner,
        uid,
        target,
        server_label=label,
        peer_name=target_brief.nick_name if target_brief is not None else "",
        profile=reply or None,
    )
    return _OK, False


def handle_friend_request(session, target_alias, is_agree):
    """处理好友申请（同意/拒绝），目标必须是跨服别名。"""
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND)
    uid, target = info["server_uid"], int(info["player_id"])
    owner = session.player_id
    label = _label_for(uid, info.get("server_label", ""))
    row = db.get_cross_friend(owner, uid, target)
    if row is None:
        return int(StatusCode.StatusCode_FRIEND_NOT_APPLY)
    status = int(row["friend_status"])
    alias_target = remote_link.alias_for_remote(
        uid, target, info.get("server_name", ""), label
    )

    if status in (_FRIEND, _BLACK):
        if is_agree:
            return int(StatusCode.StatusCode_FRIEND_NOT_APPLY)
        # 与本服 FriendHandle 的非同意分支保持一致：只回执，不改关系。
        _send_local(
            owner,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_DEL,
                target_player_id=alias_target,
            ),
        )
        return _OK
    if status == _NONE:
        return int(StatusCode.StatusCode_FRIEND_NOT_APPLY)

    # status == APPLY：对方申请我
    if not is_agree:
        db.set_cross_friend_info(owner, uid, target, "friend_status", _NONE)
        _send_local(
            owner,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_DEL,
                target_player_id=alias_target,
            ),
        )
        return _OK

    profile = _brief_bytes_local(owner, True)
    rpc_status, reply = social_link.call_remote(
        uid, SocialEnvelope.FRIEND_ACCEPT, target, profile, from_player_id=owner
    )
    if rpc_status != _OK:
        return rpc_status
    _ensure_profile(owner, uid, target, label=label, profile=reply, row=row)
    db.set_cross_friend_info(owner, uid, target, "friend_status", _FRIEND)
    _send_local(
        owner,
        MsgId.FriendHandleNotice,
        FriendHandleNotice(
            status=_OK,
            type=FriendHandleType.FriendHandleType_ADD,
            target_player_id=alias_target,
        ),
    )
    _report_new_friend(owner)
    return _OK


def delete_friend(session, target_alias):
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_OK)
    uid, target = info["server_uid"], int(info["player_id"])
    owner = session.player_id
    row = db.get_cross_friend(owner, uid, target)
    if row is not None and int(row["friend_status"]) == _FRIEND:
        label = _label_for(uid, info.get("server_label", ""))
        db.set_cross_friend_info(owner, uid, target, "friend_status", _NONE)
        alias_target = remote_link.alias_for_remote(
            uid, target, info.get("server_name", ""), label
        )
        _send_local(
            owner,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_DEL,
                target_player_id=alias_target,
            ),
        )
        social_link.call_remote(
            uid, SocialEnvelope.FRIEND_DELETE, target, b"", from_player_id=owner
        )
    return int(StatusCode.StatusCode_OK)


def black_friend(session, target_alias, is_remove):
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND)
    uid, target = info["server_uid"], int(info["player_id"])
    owner = session.player_id
    label = _label_for(uid, info.get("server_label", ""))
    if is_remove:
        row = db.get_cross_friend(owner, uid, target)
        if row is not None and int(row["friend_status"]) == _BLACK:
            db.set_cross_friend_info(owner, uid, target, "friend_status", _NONE)
        return int(StatusCode.StatusCode_OK)

    row = db.get_cross_friend(owner, uid, target)
    if row is None:
        profile = remote_link.get_remote_brief(uid, target)
        db.ensure_cross_friend(
            owner, uid, target, server_label=label, profile=profile or None
        )
        row = db.get_cross_friend(owner, uid, target)
    status = int(row["friend_status"]) if row else _NONE
    if status == _FRIEND:
        alias_target = remote_link.alias_for_remote(
            uid, target, info.get("server_name", ""), label
        )
        _send_local(
            owner,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_DEL,
                target_player_id=alias_target,
            ),
        )
    db.set_cross_friend_info(owner, uid, target, "friend_status", _BLACK)
    social_link.call_remote(
        uid, SocialEnvelope.FRIEND_BLACK, target, b"", from_player_id=owner
    )
    return int(StatusCode.StatusCode_OK)


def set_ext_info(session, target_alias, data_items):
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return False
    uid, target = info["server_uid"], int(info["player_id"])
    for item in data_items:
        if item.type == 2:
            db.set_cross_friend_info(
                session.player_id, uid, target, "friend_tag", item.int_value
            )
        elif item.type == 3:
            db.set_cross_friend_info(
                session.player_id, uid, target, "friend_background", item.int_value
            )
    return True


def send_private_chat(session, target_alias, msg_data):
    """把 ChatMsgData 经互联转发到目标服；返回 StatusCode。"""
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST)
    uid, target = info["server_uid"], int(info["player_id"])
    row = db.get_cross_friend(session.player_id, uid, target)
    if row is None or int(row["friend_status"]) != _FRIEND:
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST)
    payload = msg_data.SerializeToString()
    if not social_link.send_oneway(
        uid,
        SocialEnvelope.PRIVATE_CHAT,
        target,
        payload,
        from_player_id=session.player_id,
    ):
        return int(StatusCode.StatusCode_FAIL)
    return _OK


# ---------------------------------------------------------------------------
# 跨服好友互动：心愿单送礼 / 亲密度道具
# ---------------------------------------------------------------------------


def fetch_remote_wish_list(owner_id, target_alias):
    """返回 (StatusCode, WishListByFriendIdRsp)；目标服不可达时 status=FAIL。"""
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), None
    uid, peer_id = info["server_uid"], int(info["player_id"])
    status, reply = social_link.call_remote(
        uid,
        SocialEnvelope.WISH_LIST,
        peer_id,
        b"",
        from_player_id=owner_id,
    )
    if status != _OK or not reply:
        return status, None
    rsp = WishListByFriendIdRsp()
    try:
        rsp.ParseFromString(reply)
    except Exception:
        return int(StatusCode.StatusCode_FAIL), None
    if rsp.status != _OK:
        return int(rsp.status), None
    rsp.player_id = int(target_alias)
    return _OK, rsp


def wanters_for_item(owner_id, rows, shop_id, grid_id):
    """在给定跨服好友关系行里找出心愿单包含该商品的人，返回 (uid, raw_id) 集合。"""
    groups = {}
    for row in rows:
        if int(row["friend_status"]) != _FRIEND:
            continue
        groups.setdefault(row["peer_server_uid"], []).append(int(row["peer_player_id"]))
    wanted = set()
    for uid, player_ids in groups.items():
        query = SocialWishQuery(
            player_ids=player_ids[:200], shop_id=int(shop_id), grid_id=int(grid_id)
        )
        status, reply = social_link.call_remote(
            uid,
            SocialEnvelope.WISH_WANTERS,
            player_ids[0],
            query.SerializeToString(),
            from_player_id=owner_id,
        )
        if status != _OK or not reply:
            continue
        answer = SocialWishWanted()
        try:
            answer.ParseFromString(reply)
        except Exception:
            continue
        for pid in answer.player_ids:
            if pid in player_ids:
                wanted.add((uid, int(pid)))
    return wanted


def gift_wish_remote(session, target_alias, shop_id, grid_id, pool_id, rewards):
    """向跨服好友赠送其心愿单商品；目标服负责发道具并移除心愿单条目。"""
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST)
    uid, peer_id = info["server_uid"], int(info["player_id"])
    row = db.get_cross_friend(session.player_id, uid, peer_id)
    if row is None or int(row["friend_status"]) != _FRIEND:
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST)
    grant = SocialWishGrant(
        shop_id=int(shop_id), grid_id=int(grid_id), pool_id=int(pool_id)
    )
    for item_id, count in rewards:
        grant.rewards.add(item_id=int(item_id), count=int(count))
    status, _reply = social_link.call_remote(
        uid,
        SocialEnvelope.WISH_GRANT,
        peer_id,
        grant.SerializeToString(),
        from_player_id=session.player_id,
    )
    return status


def sync_intimacy_remote(session, target_alias, intimacy, item_id):
    """把送礼后的新亲密度同步到好友所属服务器。"""
    info = remote_link.describe_remote_alias(target_alias)
    if not info or not info.get("server_uid"):
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST)
    uid, peer_id = info["server_uid"], int(info["player_id"])
    payload = SocialIntimacySet(intimacy=int(intimacy), item_id=int(item_id))
    status, _reply = social_link.call_remote(
        uid,
        SocialEnvelope.INTIMACY_SET,
        peer_id,
        payload.SerializeToString(),
        from_player_id=session.player_id,
    )
    return status


# ---------------------------------------------------------------------------
# 好友列表 / 资料卡 / 搜索：把稳定身份映射为本服别名
# ---------------------------------------------------------------------------


def cross_friend_entry(owner_id, row):
    """返回 (alias, 展示用 PlayerBriefInfo)，昵称带 [来源服务器名] 前缀。"""
    uid = row["peer_server_uid"]
    peer_id = int(row["peer_player_id"])
    label = _label_for(uid, row.get("peer_server_label", ""))
    server_name = remote_link.get_server_name_for_uid(uid)
    alias = remote_link.alias_for_remote(uid, peer_id, server_name, label)
    if not alias:
        return 0, None
    brief = _remote_brief(uid, peer_id, row, alias, server_name, label)
    if brief is None:
        return 0, None
    if not label:
        label = str(row.get("peer_server_label") or "")
    brief.nick_name = _display_name(label, brief.nick_name)
    brief.player_id = int(alias)
    return int(alias), brief


def _refresh_remote_profile(owner_id, info, row, label, timeout=None):
    """向来源服实时拉取完整 PlayerBriefInfo，并刷新目录/好友缓存。"""
    if not info.get("online"):
        return None, row
    uid, peer_id = info["server_uid"], int(info["player_id"])
    status, reply = social_link.call_remote(
        uid,
        SocialEnvelope.PROFILE,
        peer_id,
        b"",
        from_player_id=owner_id,
        timeout=timeout,
    )
    if status != _OK or not reply:
        return None, row
    brief = _parse_brief(reply)
    if brief is None:
        return None, row
    name = brief.nick_name
    remote_link.update_remote_brief(uid, peer_id, reply, name)
    if row is not None:
        db.ensure_cross_friend(
            owner_id, uid, peer_id, server_label=label, peer_name=name, profile=reply
        )
        row = db.get_cross_friend(owner_id, uid, peer_id)
    return brief, row


def lookup_remote_profile(owner_id, alias, refresh=False):
    """返回 (info, row, brief, label) 或 None；refresh=True 时实时拉资料。"""
    info = remote_link.describe_remote_alias(alias)
    if not info or not info.get("server_uid"):
        return None
    uid, peer_id = info["server_uid"], int(info["player_id"])
    row = db.get_cross_friend(owner_id, uid, peer_id)
    label = _label_for(
        uid, info.get("server_label", "") or (row or {}).get("peer_server_label", "")
    )
    brief = None
    if refresh:
        fresh, row = _refresh_remote_profile(owner_id, info, row, label)
        if fresh is not None:
            brief = fresh
            brief.player_id = int(alias)
    if brief is None:
        brief = _remote_brief(
            uid, peer_id, row, alias, info.get("server_name", ""), label
        )
    if brief is None:
        return None
    return info, row, brief, label


def search_remote(owner_id, query):
    """在已同步的远程在线目录里按别名/原始UID/昵称查找，返回 (alias, brief, status)。"""
    query = str(query or "")
    # 1) 直接拿着本服远程别名或原始 UID 查
    if query.isdigit():
        number = int(query)
        info = remote_link.describe_remote_alias(number)
        if info and info.get("server_uid"):
            found = lookup_remote_profile(owner_id, number, refresh=True)
            if found is not None:
                _info, row, brief, _label = found
                return int(number), brief, int(row["friend_status"]) if row else _NONE

    # 2) 在线目录按昵称/原始 UID 精确匹配（跨服 PLAYER 目录全量同步）
    matches = []
    for session in scene_data.get_session():
        if not getattr(session, "remote", False):
            continue
        uid = getattr(session, "server_uid", "")
        if not uid:
            continue
        if query.isdigit():
            if int(query) not in (session.player_id, session.raw_player_id):
                continue
        elif session.player_name != query:
            continue
        matches.append(session)
    for session in sorted(matches, key=lambda s: s.player_id):
        uid, raw = session.server_uid, session.raw_player_id
        found = lookup_remote_profile(owner_id, session.player_id, refresh=True)
        if found is None:
            continue
        _info, row, brief, _label = found
        if brief is None:
            continue
        return (
            int(session.player_id),
            brief,
            int(row["friend_status"]) if row else _NONE,
        )
    return None


# ---------------------------------------------------------------------------
# 对端服 RPC 处理
# ---------------------------------------------------------------------------


def _op_profile(env):
    player_id = int(env.to_player_id)
    if not player_id or not db.get_players_info(player_id, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    return _OK, _brief_bytes_local(player_id)


def _op_friend_add(env, origin_name):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not from_uid or not from_pid or not to_pid:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if from_uid == remote_link.get_server_uid() and from_pid == to_pid:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    status = int(row["friend_status"]) if row else _NONE
    if status == _BLACK:
        return int(StatusCode.StatusCode_FRIEND_BLACK), b""
    if status == _FRIEND:
        return int(StatusCode.StatusCode_FRIEND_EXIST), b""
    if status == _APPLY:
        return int(StatusCode.StatusCode_FRIEND_APPLY_EXIST), b""

    brief = _parse_brief(env.payload)
    if brief is None:
        brief = PlayerBriefInfo()
    brief.player_id = from_pid
    brief.is_online = False
    label = _label_for(from_uid, env.from_server_name)
    db.ensure_cross_friend(
        to_pid,
        from_uid,
        from_pid,
        server_label=label,
        peer_name=brief.nick_name,
        profile=brief.SerializeToString(),
    )
    db.set_cross_friend_info(to_pid, from_uid, from_pid, "friend_status", _APPLY)
    alias_from = remote_link.alias_for_remote(
        from_uid, from_pid, origin_name or "", label
    )
    _send_local(
        to_pid,
        MsgId.FriendHandleNotice,
        FriendHandleNotice(
            status=_OK,
            type=FriendHandleType.FriendHandleType_APPLY,
            target_player_id=alias_from,
        ),
    )
    return _OK, _brief_bytes_local(to_pid)


def _op_friend_accept(env, origin_name):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not from_uid or not from_pid or not to_pid:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    if row is None:
        return int(StatusCode.StatusCode_FRIEND_NOT_APPLY), b""
    status = int(row["friend_status"])
    if status == _BLACK:
        return int(StatusCode.StatusCode_FRIEND_BLACK), b""
    label = _label_for(
        from_uid, env.from_server_name or row.get("peer_server_label", "")
    )
    if env.payload:
        brief = _parse_brief(env.payload)
        if brief is not None:
            brief.player_id = from_pid
            brief.is_online = False
            db.ensure_cross_friend(
                to_pid,
                from_uid,
                from_pid,
                server_label=label,
                peer_name=brief.nick_name,
                profile=brief.SerializeToString(),
            )
    changed = status != _FRIEND
    if changed:
        db.set_cross_friend_info(to_pid, from_uid, from_pid, "friend_status", _FRIEND)
        alias_from = remote_link.alias_for_remote(
            from_uid, from_pid, origin_name or "", label
        )
        _send_local(
            to_pid,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_ADD,
                target_player_id=alias_from,
            ),
        )
        _report_new_friend(to_pid)
    return _OK, _brief_bytes_local(to_pid)


def _op_friend_delete(env, origin_name):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    if row is not None and int(row["friend_status"]) == _FRIEND:
        label = _label_for(
            from_uid, env.from_server_name or row.get("peer_server_label", "")
        )
        db.set_cross_friend_info(to_pid, from_uid, from_pid, "friend_status", _NONE)
        alias_from = remote_link.alias_for_remote(
            from_uid, from_pid, origin_name or "", label
        )
        _send_local(
            to_pid,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_DEL,
                target_player_id=alias_from,
            ),
        )
    return _OK, b""


def _op_friend_black(env, origin_name):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    if row is None:
        return _OK, b""
    status = int(row["friend_status"])
    if status == _FRIEND:
        label = _label_for(
            from_uid, env.from_server_name or row.get("peer_server_label", "")
        )
        db.set_cross_friend_info(to_pid, from_uid, from_pid, "friend_status", _NONE)
        alias_from = remote_link.alias_for_remote(
            from_uid, from_pid, origin_name or "", label
        )
        _send_local(
            to_pid,
            MsgId.FriendHandleNotice,
            FriendHandleNotice(
                status=_OK,
                type=FriendHandleType.FriendHandleType_DEL,
                target_player_id=alias_from,
            ),
        )
    elif status == _APPLY:
        # 对端拉黑，撤销待处理申请。
        db.set_cross_friend_info(to_pid, from_uid, from_pid, "friend_status", _NONE)
    return _OK, b""


def _op_private_chat(env, origin_name):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not from_uid or not from_pid or not to_pid:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    if row is None or int(row["friend_status"]) != _FRIEND:
        logger.info(
            "drop cross-server private chat: %s:%s is not friend of %s",
            from_uid, from_pid, to_pid,
        )
        return _OK, b""
    msg = ChatMsgData()
    try:
        msg.ParseFromString(bytes(env.payload))
    except Exception:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    label = _label_for(from_uid, env.from_server_name)
    alias_from = remote_link.alias_for_remote(
        from_uid, from_pid, origin_name or "", label
    )
    msg.player_id = alias_from
    notice = ChatMsgNotice(
        status=_OK, type=ChatChannelType.ChatChannel_Private
    )
    notice.msg.CopyFrom(msg)
    _send_local(to_pid, MsgId.ChatMsgNotice, notice)
    # 即使接收方暂时离线也写入其本服历史；上线后 PrivateChatMsgRecord 可读。
    record = {
        "player_id": alias_from,
        "head": msg.head,
        "badge": msg.badge,
        "name": msg.name,
        "text": msg.text,
        "expression": msg.expression,
        "send_time": msg.send_time,
        "avatar_frame": msg.avatar_frame,
    }
    low, high = sorted((int(to_pid), int(alias_from)))
    try:
        db.append_chat_history(
            int(ChatChannelType.ChatChannel_Private),
            record,
            f"{low}:{high}",
        )
    except Exception:
        logger.exception("store cross-server private chat failed to=%s", to_pid)
    return _OK, b""


def _op_wish_list(env):
    player_id = int(env.to_player_id)
    if not player_id or not db.get_players_info(player_id, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    rsp = WishListByFriendIdRsp(status=_OK, player_id=player_id)
    for entry in db.get_wish_list(player_id).values():
        info = rsp.wish_list.add()
        info.shop_id = entry["shop_id"]
        info.grid_id = entry["grid_id"]
        info.pool_id = entry["pool_id"]
        info.create_time = entry["create_time"]
    rsp.week_send_count = db.get_wish_weekly_count(player_id)
    return _OK, rsp.SerializeToString()


def _op_wish_wanters(env):
    query = SocialWishQuery()
    try:
        query.ParseFromString(bytes(env.payload))
    except Exception:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    wanted = []
    for pid in query.player_ids:
        if not pid or not db.get_players_info(int(pid), "player_id"):
            continue
        if (int(query.shop_id), int(query.grid_id)) in db.get_wish_list(int(pid)):
            wanted.append(int(pid))
    return _OK, SocialWishWanted(player_ids=wanted).SerializeToString()


def _op_wish_grant(env, origin_name):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not from_uid or not from_pid or not to_pid:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    if row is None or int(row["friend_status"]) != _FRIEND:
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST), b""
    grant = SocialWishGrant()
    try:
        grant.ParseFromString(bytes(env.payload))
    except Exception:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if not grant.shop_id or not grant.grid_id:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if (int(grant.shop_id), int(grant.grid_id)) not in db.get_wish_list(to_pid):
        return int(StatusCode.StatusCode_WISH_LIST_NOT_EXIST), b""
    rewards = [
        (int(item.item_id), int(item.count))
        for item in grant.rewards
        if item.item_id > 0 and item.count > 0
    ]
    if not rewards:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    from utils import item_mgr

    target_notice = PackNotice(status=_OK)
    item_mgr.grant_items(to_pid, rewards, pack_notice=target_notice)
    db.delete_wish_entry(to_pid, int(grant.shop_id), int(grant.grid_id))
    # 通知里的 grids 使用购买方点击的步骤，保持与本服 WishListBuy 一致。
    notice = WishListBuyNotice(status=_OK, shop_id=int(grant.shop_id))
    notice.grids.id = int(grant.shop_id)
    notice.grids.grid_id = int(grant.grid_id)
    notice.grids.pool_id = int(grant.pool_id)
    for session in _local_sessions(to_pid):
        session.send(MsgId.WishListBuyNotice, notice, 0)
        if target_notice.items:
            session.send(MsgId.PackNotice, target_notice, 0)
    return _OK, b""


def _op_intimacy_set(env):
    from_uid = str(env.from_server_uid or "")
    from_pid = int(env.from_player_id)
    to_pid = int(env.to_player_id)
    if not from_uid or not from_pid or not to_pid:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if not db.get_players_info(to_pid, "player_id"):
        return int(StatusCode.StatusCode_PLAYER_NOT_FOUND), b""
    row = db.get_cross_friend(to_pid, from_uid, from_pid)
    if row is None or int(row["friend_status"]) != _FRIEND:
        return int(StatusCode.StatusCode_FRIEND_NOT_EXIST), b""
    update = SocialIntimacySet()
    try:
        update.ParseFromString(bytes(env.payload))
    except Exception:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    if update.intimacy < 0:
        return int(StatusCode.StatusCode_BAD_REQ), b""
    db.set_cross_friend_info(
        to_pid, from_uid, from_pid, "friend_intimacy", int(update.intimacy)
    )
    return _OK, b""


def handle_envelope(env, origin_name, origin_uid):
    """处理目标为本服的 SocialEnvelope，返回 (StatusCode, reply_payload)。"""
    op = int(env.op)
    if op == int(SocialEnvelope.PROFILE):
        return _op_profile(env)
    if op == int(SocialEnvelope.FRIEND_ADD):
        return _op_friend_add(env, origin_name)
    if op == int(SocialEnvelope.FRIEND_ACCEPT):
        return _op_friend_accept(env, origin_name)
    if op == int(SocialEnvelope.FRIEND_DELETE):
        return _op_friend_delete(env, origin_name)
    if op == int(SocialEnvelope.FRIEND_BLACK):
        return _op_friend_black(env, origin_name)
    if op == int(SocialEnvelope.PRIVATE_CHAT):
        return _op_private_chat(env, origin_name)
    if op == int(SocialEnvelope.WISH_LIST):
        return _op_wish_list(env)
    if op == int(SocialEnvelope.WISH_WANTERS):
        return _op_wish_wanters(env)
    if op == int(SocialEnvelope.WISH_GRANT):
        return _op_wish_grant(env, origin_name)
    if op == int(SocialEnvelope.INTIMACY_SET):
        return _op_intimacy_set(env)
    return int(StatusCode.StatusCode_BAD_REQ), b""
