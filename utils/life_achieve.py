"""生活成就进度 (GetLifeInfo/GetLifeAchieve/LifeAchieveNotice 共用口径)

官方抓包实锤 (pack0/1772954291.962684, 烹饪熟练度200 的账号):
条目 = 等级表条件成就 + 道具成就族(如 150130141~144), **count 取 achieve
存储的真实计数**(100110101 count:1, 与熟练度无关), 零计数条目不下发。
熟练度变动处(烹饪/钓鱼/制作/手工艺/缝纫成功后)调用 notify() 推送。
"""

from config import Config
from utils import achieve_track

import utils.db as db
from network.msg_id import MsgId
from proto.net_pb2 import (
    LifeAchieveNotice,
    LifeBaseInfo,
    StatusCode,
)
from utils.res_loader import find_row, res, table_rows


_TASK_SPECS = None


def task_specs():
    """生活任务条件 -> (生活类型, 所属等级, 本级最多完成次数)。"""
    global _TASK_SPECS
    if _TASK_SPECS is None:
        specs = {}
        for life_type, (sheet, level_sheet, quest_key) in Config.LIFE_ACHIEVE_LIFE_TABLES.items():
            for row in table_rows(sheet, level_sheet):
                if not isinstance(row, dict) or not row.get("i_d"):
                    continue
                entries = row.get(quest_key)
                if not isinstance(entries, (list, tuple)):
                    continue
                for entry in entries:
                    if isinstance(entry, dict) and entry.get("achieve_condition_i_d"):
                        specs[entry["achieve_condition_i_d"]] = (
                            life_type, row["i_d"], entry["complete_limit"]
                        )
        _TASK_SPECS = specs
    return _TASK_SPECS


def conditions_of(life_type):
    """该生活类型的成就条件 [(achieve_condition_i_d, 需要熟练度), ...]"""
    cfg = Config.LIFE_ACHIEVE_LIFE_TABLES.get(life_type)
    if not cfg:
        return []
    sheet, level_sheet, quest_key = cfg
    out = []
    for entry in res.get(sheet, {}).get(level_sheet, {}).get("datas", ()) or ():
        for info in entry.get(quest_key, ()) or ():
            out.append(
                (
                    info.get("achieve_condition_i_d"),
                    int(info.get("proficiency", 0) or 0),
                )
            )
    return out


def item_family_conditions(life_type):
    """道具成就族条件 achieve_condition_i_d 集合(如烹饪菜品 150130141~)"""
    cfg = Config.LIFE_ACHIEVE_LIFE_ITEM_FAMILIES.get(life_type)
    if not cfg:
        return ()
    sheet, sub, key = cfg
    rows = res.get(sheet, {}).get(sub, {}).get("datas", ()) or ()
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for e in row.get(key, ()) or ():
            if isinstance(e, dict) and e.get("achieve_condition_i_d"):
                out.append(e["achieve_condition_i_d"])
    return out


def progress_entries(player_id, life_type):
    """官方口径条目列表 [(achieve_id, 真实计数)]: 等级表条件成就 +
    道具成就族, count 一律取 achieve 存储, 零计数不下发。"""

    ids = {aid for aid, _need in conditions_of(life_type) if aid}
    ids.update(item_family_conditions(life_type))
    out = []
    for aid in sorted(ids):
        cur = achieve_track.progress(player_id, aid)
        if cur > 0:
            out.append((aid, cur))
    return out


def proficiency_of(player_id, life_type):
    """当前熟练度(无记录返回 0)"""
    blob = db.get_life(player_id, life_type)
    if not blob or not isinstance(blob, (bytes, bytearray)):
        return 0
    info = LifeBaseInfo()
    info.ParseFromString(blob)
    return int(info.proficiency_value)


def proficiency_conditions(life_type, level):
    """当前生活等级的熟练度条件；完成上限属于本级任务。"""
    cfg = Config.LIFE_ACHIEVE_LIFE_TABLES.get(life_type)
    if not cfg:
        return ()
    sheet, level_sheet, quest_key = cfg
    row = find_row(sheet, level_sheet, level)
    entries = row.get(quest_key) if row else None
    return entries if isinstance(entries, (list, tuple)) else ()


def proficiency_snapshot(player_id, conditions):
    """保存事件前本级任务的累计计数，不读写每日基线。"""
    return {
        entry["achieve_condition_i_d"]: achieve_track.progress(player_id, entry["achieve_condition_i_d"])
        for entry in conditions
    }


def proficiency_gain(player_id, conditions, previous):
    """仅按新完成的任务轮数奖励熟练度，不受日期影响。"""
    gain = 0
    for entry in conditions:
        aid = entry["achieve_condition_i_d"]
        before = previous[aid]
        after = achieve_track.progress(player_id, aid)
        target = achieve_track.target_of(aid) or 1
        before, after = max(0, before) // target, max(0, after) // target
        limit = entry.get("complete_limit", 0)
        if limit:
            before, after = min(before, limit), min(after, limit)
        gain += max(0, after - before) * entry.get("proficiency", 0)
    return gain


def build_notice(player_id, life_type, status=StatusCode.StatusCode_OK):
    """构造单个生活类型的 LifeAchieveNotice(真实 achieve 计数口径)"""
    n = LifeAchieveNotice()
    n.status = status
    la = n.life_achieves.add()
    la.life_type = life_type
    for ach_id, cur in progress_entries(player_id, life_type):
        a = la.life_achieve_.add()
        a.achieve_id = ach_id
        a.count = cur
    la.rewarded_life_achieve_id_lst.extend(
        int(key) for key in db.get_claimed(player_id, "life_achieve")
    )
    return n


def notify_rewarded(session, life_type, achieve_id):
    """只刷新本次已领取条目，避免整表重放已完成条件及其提示。"""
    notice = LifeAchieveNotice(status=StatusCode.StatusCode_OK)
    life = notice.life_achieves.add(life_type=life_type)
    life.life_achieve_.add(
        achieve_id=achieve_id, count=achieve_track.progress(session.player_id, achieve_id),
    )
    life.rewarded_life_achieve_id_lst.append(achieve_id)
    session.send(MsgId.LifeAchieveNotice, notice, 0)


def notify(session, life_type, previous=None):
    """推送生活进度；提供当前等级的旧计数时，只推送变化的熟练度条件。

    图鉴条件已通过 AchieveNotice 推送，不能再次整表发送并触发完成提示。
    """
    if previous is None:
        notice = build_notice(session.player_id, life_type)
    else:
        notice = LifeAchieveNotice(status=StatusCode.StatusCode_OK)
        life = notice.life_achieves.add(life_type=life_type)
        for aid, before in previous.items():
            count = achieve_track.progress(session.player_id, aid)
            if count != before and aid in achieve_track.tracker_ids():
                life.life_achieve_.add(achieve_id=aid, count=count)
        if not life.life_achieve_:
            return
        life.rewarded_life_achieve_id_lst.extend(
            int(key) for key in db.get_claimed(session.player_id, "life_achieve")
        )
    session.send(MsgId.LifeAchieveNotice, notice, 0)
