"""按聊天表情的真实获取条件同步解锁，支持旧库存和获得历史恢复。"""

from functools import lru_cache

from proto.net_pb2 import Achieve, ChatUnLockExpressionNotice, ItemDetail, StatusCode
from network.msg_id import MsgId
from server import scene_data
from utils import db
from utils.res_loader import table_rows

_NAMESPACE = "chat_expression"


@lru_cache(maxsize=1)
def _specs():
    conditions = {
        int(row["i_d"]): row for row in table_rows("Achieve", "achieve")
        if isinstance(row, dict) and isinstance(row.get("i_d"), (int, str))
    }
    result = {}
    for row in table_rows("Chat", "chat_emotion"):
        if not isinstance(row, dict):
            continue
        expression_id, condition_id = row.get("i_d"), row.get("achieve_condition_i_d")
        if not isinstance(expression_id, (int, str)) or not isinstance(condition_id, (int, str)):
            continue
        condition_id = int(condition_id)
        condition = conditions.get(condition_id)
        if not condition or condition.get("new_achieve_condition") != 2:
            continue
        params, needed = condition.get("param"), condition.get("count_param")
        if (
            not isinstance(params, (list, tuple)) or len(params) != 1
            or not isinstance(params[0], (int, str)) or not isinstance(needed, (int, str))
        ):
            continue
        item_id, needed = int(params[0]), int(needed)
        if item_id > 0 and needed > 0:
            result[int(expression_id)] = (condition_id, item_id, needed)
    return result


def _has_item(player_id, item_id, needed):
    blob = db.get_item_detail(player_id, item_id)
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return False
    detail = ItemDetail()
    detail.ParseFromString(blob)
    return (
        detail.main_item.item_id == item_id
        and detail.main_item.WhichOneof("item") == "base_item"
        and detail.main_item.base_item.num >= needed
    )


def _condition_complete(player_id, condition_id, needed):
    blob = db.get_achieve(player_id, condition_id)
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return False
    progress = Achieve()
    progress.ParseFromString(blob)
    return progress.count >= needed


def notify_granted(player_id, item_ids, session=None):
    """返回本次新解锁的表情 ID，并通知该玩家的在线客户端。"""
    candidates = set(item_ids)
    new_ids = []
    for expression_id, (_, item_id, needed) in _specs().items():
        if item_id not in candidates or not _has_item(player_id, item_id, needed):
            continue
        if db.try_claim(player_id, _NAMESPACE, expression_id):
            new_ids.append(expression_id)
    if new_ids:
        notice = ChatUnLockExpressionNotice(status=StatusCode.StatusCode_OK, expression_id=new_ids)
        targets = [session] if session is not None and session.player_id == player_id else [
            other for other in scene_data.get_session()
            if other.player_id == player_id and not getattr(other, "remote", False)
        ]
        for target in targets:
            target.send(MsgId.ChatUnLockExpressionNotice, notice, 0)
    return new_ids


def unlocked_ids(player_id):
    """恢复已解锁状态；库存、历史获得或实际完成条件均可证明获取。"""
    specs = _specs()
    if not specs:
        return []
    unlocked = {int(key) for key in db.get_claimed(player_id, _NAMESPACE)} & specs.keys()
    got_ids = {int(key) for key in db.get_claimed(player_id, "got_ids")}
    for expression_id, (condition_id, item_id, needed) in specs.items():
        if expression_id in unlocked:
            continue
        if (
            (needed == 1 and item_id in got_ids)
            or _has_item(player_id, item_id, needed)
            or _condition_complete(player_id, condition_id, needed)
        ):
            db.try_claim(player_id, _NAMESPACE, expression_id)
            unlocked.add(expression_id)
    return sorted(unlocked)


def send_login_notice(session):
    ids = unlocked_ids(session.player_id)
    if ids:
        notice = ChatUnLockExpressionNotice(status=StatusCode.StatusCode_OK, expression_id=ids)
        session.send(MsgId.ChatUnLockExpressionNotice, notice, 0)
