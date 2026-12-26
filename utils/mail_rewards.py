"""掉落回收与教学邮件，附件保留生成时的实例号及随机属性。"""

import time

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import (
    ItemDetail,
    MailBriefData,
    MailContentType,
    ReceiveMailNotice,
    PackNotice,
    StatusCode,
)
import utils.db as db
from utils import pb_create
from utils.res_loader import find_row, table_rows
from utils.reward_resolver import resolve_reward


def send_mail(session, rewards, model_id, overdue_day=0):
    if not rewards:
        return
    mail = create_mail(session.player_id, rewards, model_id, overdue_day)
    notice = ReceiveMailNotice(status=StatusCode.StatusCode_OK)
    notice.mail.CopyFrom(mail)
    session.send(MsgId.ReceiveMailNotice, notice, 0)


def create_mail(player_id, rewards, model_id, overdue_day=0):
    """共用数据库锁创建邮件；离线收件人登录后也可正常领取。"""
    return db.db.run(_write_mail, player_id, rewards, model_id, overdue_day)


def _write_mail(player_id, rewards, model_id, overdue_day):
    row = db.db.execute(
        "SELECT MAX(mail_id) FROM mail WHERE player_id=?", (player_id,)
    ).fetchone()
    mail_id = (row[0] or 0) + 1
    mail = MailBriefData(
        mail_id=mail_id,
        model_id=model_id,
        send_time=int(time.time()),
        overdue_day=overdue_day,
        content_type=MailContentType.MailContentType_TEXT_ID,
    )
    for item in rewards:
        mail.reward.add().CopyFrom(item)
    db.set_mail(player_id, mail_id, mail.SerializeToString())
    return mail


def recover_drops(session):
    with db.player_scope(session.player_id), session.drop_lock:
        _recover_drops(session)


def _recover_drops(session):
    rewards = []
    for blobs in session.drop_items.values():
        for blob in blobs:
            item = ItemDetail()
            item.ParseFromString(blob)
            rewards.append(item)
    if rewards:
        send_mail(
            session, rewards, Config.LOST_DROP_MAIL_MODEL, Config.LOST_DROP_MAIL_DAYS
        )
        session.drop_items.clear()


def tutorial_reward(session, talk_id):
    cfg = Config.TUTORIAL_TALK_MAIL_REWARDS.get(talk_id)
    if cfg:
        model_id, pool_id = cfg
        _story_reward_mail(session, pool_id, model_id)


def story_reward(session, quest_group):
    """剧情链完成或领取剧情奖励时补齐附赠映像；相同奖池只发一次。"""
    for row in table_rows("Story", "story"):
        if not isinstance(row, dict) or row.get("quest_i_d") != quest_group:
            continue
        reward_id = row.get("reward")
        if isinstance(reward_id, (int, str)):
            _story_reward_mail(
                session, int(reward_id) + Config.STORY_EXTRA_REWARD_OFFSET,
                Config.STORY_REWARD_MAIL_MODEL,
            )


def _story_reward_mail(session, pool_id, model_id):
    if find_row("Reward", "reward_pool", pool_id) is None:
        return
    if any(pool_id == cfg[1] and db.has_claimed(session.player_id, "tutorial_mail", talk_id)
           for talk_id, cfg in Config.TUTORIAL_TALK_MAIL_REWARDS.items()):
        return
    level = db.get_players_info(session.player_id, "level")
    rewards = resolve_reward(pool_id, level[0] if level else 0)
    if not rewards or not db.try_claim(session.player_id, "story_reward_mail", pool_id):
        return
    items = []
    for item_id, count in rewards:
        for _ in range(count):
            item = pb_create.make_item(item_id, 1, session.player_id)
            item.pack_type = ItemDetail.PackType.PackType_TempStorageArea
            items.append(item)
    send_mail(session, items, model_id)


def settle_temp_pack(session):
    notice = PackNotice(status=StatusCode.StatusCode_OK, is_clear_temp_pack=True)
    seen = set()
    for instance_id, blob in session.temp_pack:
        item = ItemDetail()
        item.ParseFromString(blob)
        key = (instance_id, item.main_item.item_id)
        if key in seen:
            continue
        seen.add(key)
        raw = (
            db.get_item_detail(session.player_id, None, instance_id)
            if instance_id
            else db.get_item_detail(session.player_id, item.main_item.item_id)
        )
        if raw:
            notice.items.add().ParseFromString(raw)
    session.send(MsgId.PackNotice, notice, 0)
    session.temp_pack.clear()
