"""花园与探索玩法的持久化层，状态存对应领域表。"""

from config import Config
from utils import item_mgr as items_util, life_skill_store, mail_rewards, pb_create

from proto.net_pb2 import ItemDetail, IntervalChangeNotice, ReceiveMailNotice, StatusCode
from network.msg_id import MsgId
from server.scene_data import get_session


import random
import threading
import time

import utils.db as db
from utils.res_loader import res

_interval_locks = {}


def interval_lock(player_id):
    """同一主人间隙的开始、加入和领奖共享锁，防止重复扣费或发奖。"""
    return _interval_locks.setdefault(player_id, threading.RLock())


def now_ms():
    return int(time.time() * 1000)


# ---------------- Explore.json 配置访问(容错, 表缺失返回空/None) ----------------


def explore_area_cfg(explore_id):
    """Explore.json explore_area 行, 不存在返回 None"""
    for row in res["Explore"]["explore_area"]["datas"]:
        if row.get("i_d") == explore_id:
            return row
    return None


def explore_area_ids():
    """全部探索点 id(Explore.json explore_area.i_d)"""
    return [r["i_d"] for r in res["Explore"]["explore_area"]["datas"] if "i_d" in r]


def explore_collect_items(explore_id):
    """探索点采集物列表(Explore.json explore_area.explore_area_item.rewar_item_i_d)"""
    cfg = explore_area_cfg(explore_id)
    if not cfg:
        return []
    return [
        it["rewar_item_i_d"]
        for it in cfg.get("explore_area_item", ())
        if it.get("rewar_item_i_d")
    ]


def interval_cfg(interval_id):
    """Explore.json explore_interval 行, 不存在返回 None"""
    for row in res["Explore"]["explore_interval"]["datas"]:
        if row.get("i_d") == interval_id:
            return row
    return None


def random_interval_cfg():
    """随机取一条 explore_interval 配置(开启新间隙用), 表缺失返回 None"""
    rows = res["Explore"]["explore_interval"]["datas"]
    if rows:
        return random.choice(rows)
    return None


def discover_interval(player_id, explore_id):
    """调查领奖时按难度发现一个待开启的间隙，不覆盖待开启或进行中的间隙。"""
    with interval_lock(player_id):
        return _discover_interval(player_id, explore_id)


def _discover_interval(player_id, explore_id):
    cfg = explore_area_cfg(explore_id)
    if cfg is None:
        return 0
    difficulty = cfg.get("new_explore_difficulty", 0)
    chance = Config.EXPLORE_INTERVAL_CHANCES.get(difficulty, 0)
    interval_id = Config.EXPLORE_INTERVAL_IDS.get(difficulty, 0)
    interval = interval_cfg(interval_id)
    if not interval or chance <= 0:
        return 0
    current = get_interval(player_id)
    now = now_ms()
    if current is not None:
        current_cfg = interval_cfg(current["interval_id"])
        retention = current_cfg.get("retention_time", 0) * 1000 if current_cfg else 0
        if current["finish_time"] > now:
            return 0
        if not current["finish_time"] and (
            not retention or now < current["create_time"] + retention
        ):
            return 0
    if chance < 1 and random.random() >= chance:
        return 0
    state = {
        "interval_id": interval_id, "finish_time": 0,
        "create_time": now, "member": [],
    }
    # 旧间隙尚未领取的奖励转为资源表提供的补发邮件，不阻塞主人再次发现。
    mails = db.db.run(_replace_interval, player_id, current, state)
    for other in get_session():
        for recipient, mail in mails:
            if other.player_id == recipient:
                notice = ReceiveMailNotice(status=StatusCode.StatusCode_OK)
                notice.mail.CopyFrom(mail)
                other.send(MsgId.ReceiveMailNotice, notice, 0)
    return interval_id


def _replace_interval(player_id, current, state):
    """补发和替换共用数据库锁，邮件认领记录防止重试重复发放。"""
    mails = []
    if current is not None and current["finish_time"]:
        key = f"{player_id}:{current['interval_id']}:{current['create_time']}"
        for member in current["member"]:
            recipient = member["player_id"]
            if member["is_reward"] or not db.try_claim(recipient, "interval_reward_mail", key):
                continue
            items = [pb_create.make_item(iid, count, recipient) for iid, count in interval_rewards()]
            for item in items:
                item.pack_type = ItemDetail.PackType.PackType_TempStorageArea
            mail = mail_rewards.create_mail(recipient, items, Config.INTERVAL_REWARD_MAIL_MODEL)
            mails.append((recipient, mail))
    set_interval(player_id, state)
    return mails


# ---------------- 探索 ----------------


def get_explore(player_id, explore_id):
    """获取(必要时创建)玩家某探索点的进度 dict"""
    state = db.get_explore(player_id, explore_id)
    state["collect_item_id"] = db.get_explore_collections(player_id, explore_id)
    return state


def set_explore(player_id, explore_id, state):
    """持久化探索进度"""
    db.set_explore(player_id, explore_id, state)


def fill_explore_info(info, explore_id, e):
    """把进度写入 PlayerExploreInfo，只返回此探索点实际获得过的奖励类型。"""
    info.explore_id = explore_id
    info.times = e["times"]
    info.start_time = e["start_time"]
    info.is_quick_finish = e["is_quick_finish"]
    del info.collect_item_id[:]
    for item_id in e["collect_item_id"]:
        info.collect_item_id.append(item_id)
    info.collect_reward = e["collect_reward"]


# ---------------- 好友间隙 ----------------


def get_interval(player_id, create=False):
    """获取玩家自己的间隙; create=True 时不存在则新建。
    新建时随机选一条 explore_interval 配置, 持续时长取表字段 time(秒)。"""
    info = db.get_interval(player_id)
    if info is None and create:
        t = now_ms()
        cfg = random_interval_cfg()
        if not cfg or not cfg.get("i_d") or not cfg.get("time"):
            return None
        interval_id = cfg["i_d"]
        duration_ms = cfg["time"] * 1000
        info = {
            "interval_id": interval_id,
            "finish_time": t + duration_ms,
            "create_time": t,
            "member": [],
        }
        db.set_interval(player_id, info)
    return info


def reset_interval(player_id):
    """删除玩家当前的间隙(用于重新开启)"""
    db.del_interval(player_id)


def set_interval(player_id, state):
    """持久化间隙状态"""
    db.set_interval(player_id, state)


def fill_interval_info(target, owner_id, info):
    target.interval_id = info["interval_id"]
    target.finish_time = info["finish_time"]
    target.player_id = owner_id
    target.create_time = info["create_time"]
    for member in info["member"]:
        target.member.add(**member)


def notify_interval_change(owner_id, info):
    recipients = {pid for pid, status in db.get_friend_info(owner_id, None, "friend_id,friend_status")
                  if status == 2}
    recipients.update(member["player_id"] for member in info["member"])
    notice = IntervalChangeNotice(
        status=StatusCode.StatusCode_OK, player_id=owner_id,
        interval_id=info["interval_id"], finish_time=info["finish_time"],
    )
    for other in get_session():
        if other.player_id in recipients:
            other.send(MsgId.IntervalChangeNotice, notice, 0)


def interval_rewards():
    """完成奖励与进入消耗分离；四季钥匙四选一，两个稀有奖励独立判定。"""
    rewards = [(random.choice(Config.INTERVAL_KEY_ITEMS), 1)]
    rewards.extend(Config.INTERVAL_FIXED_REWARDS)
    rewards.extend(
        (item_id, count) for item_id, count, chance in Config.INTERVAL_RANDOM_REWARDS
        if random.random() < chance
    )
    return rewards


# ---------------- 家具方案 ----------------


def save_scheme(player_id, scheme_id, furnitures):
    db.save_scheme_furniture(player_id, scheme_id, furnitures)


def get_scheme(player_id, scheme_id):
    return db.get_scheme(player_id, scheme_id)


def set_scheme_name(player_id, scheme_id, name):
    db.set_scheme_name(player_id, scheme_id, name)


def get_scheme_names(player_id):
    """返回 {scheme_id: name}，补齐客户端用于选择保存目标的三个默认槽位。"""
    with db.player_scope(player_id):
        names = db.get_scheme_names(player_id)
        for scheme_id in (1, 2, 3):
            if scheme_id not in names:
                name = f"预设{scheme_id}"
                db.set_scheme_name(player_id, scheme_id, name)
                names[scheme_id] = name
        return dict(sorted(names.items()))


# ---------------- 花园开关/密码 ----------------


def set_garden_password(player_id, password, expire_time):
    db.set_garden_password(player_id, password, expire_time)


def get_garden_password(player_id):
    return db.get_garden_password(player_id)


# ---------------- 点赞 ----------------


def channel_owner_id(session):
    """花园频道ID就是主人ID，不能因主人记录缺失回退为访客自己。"""
    return session.channel_id


def consume_like(player_id, target_player_id):
    """消耗对指定花园的一次今日点赞次数，返回剩余次数；用尽返回 None。"""
    return db.consume_like(player_id, target_player_id, like_limit(player_id))


def get_like_left(player_id, target_player_id):
    return db.get_like_left(player_id, target_player_id, like_limit(player_id))


def like_limit(player_id):
    effects = life_skill_store.active_effects(player_id, 3)
    return Config.DAILY_LIKE_LIMIT + max(0, int(effects.get(20, (0, 0))[0]))


def add_like_record(target_player_id, liker_player_id):
    db.add_like_record(target_player_id, liker_player_id)


def get_like_records(player_id):
    """返回 [(点赞者 player_id, 次数)]"""
    return db.get_like_records(player_id)


# ---------------- 发奖/扣道具(委托 utils/items.py) ----------------


def grant_stack_item(player_id, item_id, num):
    """给玩家增加 num 个可堆叠物品并持久化。
    返回 (gain, total): gain 为本次获得数量的 ItemDetail(放 Rsp 展示),
    total 为增加后的完整 ItemDetail(放 PackNotice 同步背包)。
    """

    from proto.net_pb2 import PackNotice

    gains = PackNotice()
    totals = items_util.grant_items(player_id, [(item_id, num)], rsp_items=gains.items)
    return (gains.items[0], totals[0]) if totals else (None, None)


def consume_stack_item(player_id, item_id, num):
    """扣除玩家 num 个可堆叠物品并持久化。
    数量足够返回扣除后的完整 ItemDetail(放 PackNotice 同步背包), 不足返回 None。
    """

    pack = None
    if items_util.consume_items(player_id, [(item_id, num)]):
        # consume_items 成功后重新读取总量(已在锁内写回)

        raw = db.get_item_detail(player_id, item_id)
        if raw:
            total = ItemDetail()
            total.ParseFromString(raw)
            return total
    return None
