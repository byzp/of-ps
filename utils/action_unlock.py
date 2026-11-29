"""按 Expression 中的获取条件同步永久动作，并在登录时恢复动作列表。"""

from functools import lru_cache

from network.msg_id import MsgId
from proto.net_pb2 import Achieve, AchieveActionUnLockNotice, ItemDetail, StatusCode
from server import scene_data
from utils import db
from utils.res_loader import table_rows


@lru_cache(maxsize=1)
def _specs():
    conditions = {
        int(row["i_d"]): row for row in table_rows("Achieve", "achieve")
        if isinstance(row, dict) and isinstance(row.get("i_d"), (int, str))
    }
    result = {}
    for row in table_rows("Expression", "expression"):
        if not isinstance(row, dict):
            continue
        groups = row.get("expression_group_info")
        if not isinstance(groups, (list, tuple)):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            action_id = group.get("action_i_d")
            condition_id = group.get("achieve_condition_i_d")
            if not isinstance(action_id, (int, str)) or not isinstance(condition_id, (int, str)):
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
            action_id, item_id, needed = int(action_id), int(params[0]), int(needed)
            if action_id > 0 and item_id > 0 and needed > 0:
                result[action_id] = (condition_id, item_id, needed)
    return result


def _has_item(player_id, item_id, needed):
    raw = db.get_item_detail(player_id, item_id)
    if not raw:
        return False
    item = ItemDetail.FromString(raw)
    return (
        item.main_item.WhichOneof("item") == "base_item"
        and item.main_item.base_item.num >= needed
    )


def notify_granted(player_id, item_ids, session=None):
    """物品落库后解锁对应动作；重复获取不重复发送解锁提示。"""
    candidates = set(item_ids)
    new_ids = []
    for action_id, (_, item_id, needed) in _specs().items():
        if item_id not in candidates or not _has_item(player_id, item_id, needed):
            continue
        if db.unlock_action(player_id, action_id):
            new_ids.append(action_id)
    if new_ids:
        notice = AchieveActionUnLockNotice(
            status=StatusCode.StatusCode_OK, action_id_lst=new_ids,
        )
        targets = [session] if session is not None and session.player_id == player_id else [
            other for other in scene_data.get_session()
            if other.player_id == player_id and not getattr(other, "remote", False)
        ]
        for target in targets:
            target.send(MsgId.AchieveActionUnLockNotice, notice, 0)
    return new_ids


def learn_action(session, action_id):
    """学习也永久有效，但只放入 study_action，不能继续传授。"""
    learned_time = db.learn_action(session.player_id, action_id)
    if learned_time is not None:
        notice = AchieveActionUnLockNotice(status=StatusCode.StatusCode_OK)
        notice.study_action[action_id] = learned_time
        session.send(MsgId.AchieveActionUnLockNotice, notice, 0)


def send_login_notice(session):
    """正式获取与学习动作分别回放；学习时间不用于过期判断。"""
    player_id = session.player_id
    unlocked = {int(key) for key in db.get_claimed(player_id, "action_unlock")}
    got_ids = {int(key) for key in db.get_claimed(player_id, "got_ids")}
    for action_id, (condition_id, item_id, needed) in _specs().items():
        if action_id in unlocked:
            continue
        raw = db.get_achieve(player_id, condition_id)
        if (
            _has_item(player_id, item_id, needed)
            or (needed == 1 and item_id in got_ids)
            or (raw and Achieve.FromString(raw).count >= needed)
        ):
            db.unlock_action(player_id, action_id)
            unlocked.add(action_id)
    notice = AchieveActionUnLockNotice(
        status=StatusCode.StatusCode_OK, action_id_lst=sorted(unlocked),
    )
    notice.study_action.update({
        action_id: learned_time
        for action_id, learned_time in db.get_actions(player_id).items()
        if action_id not in unlocked
    })
    if notice.action_id_lst or notice.study_action:
        session.send(MsgId.AchieveActionUnLockNotice, notice, 0)
