"""角色生日在配置的日界线投递给在线拥有者，其余拥有者仅在当天登录时补发。"""

import calendar
import time
from functools import lru_cache

from network.msg_id import MsgId
from proto.net_pb2 import ReceiveMailNotice, StatusCode
from utils import db, mail_rewards, pb_create, refresh
from utils.res_loader import table_rows


_last_day = None


def server_date(now=None):
    """当前游戏日的年月日，与每日刷新使用同一时区及日界线。"""
    return refresh.day_date(now)


@lru_cache(maxsize=1)
def birthdays():
    """日期来自角色介绍，未知生日不猜测；邮件模板使用同一个角色ID。"""
    profiles = {row["i_d"]: row for row in table_rows("String_Simplified", "string_character_name")
                if isinstance(row, dict) and row.get("i_d")}
    mails = {row["i_d"]: row for row in table_rows("Mail", "mail")
             if isinstance(row, dict) and row.get("i_d")}
    result = {}
    for row in table_rows("Character", "character"):
        if not isinstance(row, dict) or not row.get("i_d"):
            continue
        cid = row["i_d"]
        texts = profiles.get(row.get("name_i_d", cid), {}).get("text", ())
        if not isinstance(texts, (list, tuple)) or len(texts) <= 5 or cid not in mails:
            continue
        text = texts[5]
        if not isinstance(text, str) or not text.startswith("生日：") or not text.endswith("日"):
            continue
        parts = text[3:-1].split("月")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        month, day = int(parts[0]), int(parts[1])
        if 1 <= month <= 12 and 1 <= day <= calendar.monthrange(2000, month)[1]:
            result.setdefault((month, day), []).append((cid, mails[cid]))
    return result


def _send(player_id, character_id, config, year, now):
    with db.player_scope(player_id):
        # 跨日投递与登录补发可能并发，认领及邮件编号分配共用数据库锁。
        return db.db.run(_write, player_id, character_id, config, year, now)


def _write(player_id, character_id, config, year, now):
    key = f"{year}:{character_id}"
    if not db.get_characters(player_id, character_id) or db.has_claimed(player_id, "character_birthday", key):
        return None
    rewards = []
    if config.get("item_i_d"):
        rewards.append(pb_create.make_item(config["item_i_d"], 1, player_id))
    mail = mail_rewards._create_mail(player_id, rewards, config["i_d"], config.get("day", 0))
    mail.send_time = int(now)
    db.set_mail(player_id, mail.mail_id, mail.SerializeToString())
    db.try_claim(player_id, "character_birthday", key)
    return mail


def _notify(session, mail):
    if mail is not None and session is not None and getattr(session, "logged_in", False):
        notice = ReceiveMailNotice(status=StatusCode.StatusCode_OK)
        notice.mail.CopyFrom(mail)
        session.send(MsgId.ReceiveMailNotice, notice, 0)


def for_player(session, now=None):
    """当天登录或当天获得角色后打开邮箱时补发；同角色每年最多一封。"""
    now = time.time() if now is None else now
    year, month, day = server_date(now)
    for cid, config in birthdays().get((month, day), ()):
        _notify(session, _send(session.player_id, cid, config, year, now))


def sync(sessions=(), now=None, force=False):
    """跨游戏日只检查在线玩家；不扫描离线账号，不补发往日生日。"""
    global _last_day
    now = time.time() if now is None else now
    date = server_date(now)
    if not force and _last_day == date:
        return
    year, month, day = date
    online = {s.player_id: s for s in sessions
              if getattr(s, "logged_in", False) and getattr(s, "running", True)
              and not getattr(s, "remote", False)}
    for cid, config in birthdays().get((month, day), ()):
        for player_id, session in online.items():
            _notify(session, _send(player_id, cid, config, year, now))
    _last_day = date
