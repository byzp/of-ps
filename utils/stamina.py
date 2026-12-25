"""体力、精力按玩家独立结算；在线、离线及重启共用毫秒恢复时钟。"""

import time

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import PackNotice, StatusCode
from server.scene_data import get_session
from utils import item_mgr
from utils import db
from utils.resource_config import global_int


def caps(player_id):
    return {item_id: item_mgr.resource_cap(player_id, item_id)
            for item_id in (Config.VITALITY_ITEM_ID, Config.ENERGY_ITEM_ID)}


def intervals():
    seconds = global_int("Player_Recover_Vitality_Second")
    if seconds <= 0:
        raise ValueError("Player_Recover_Vitality_Second must be positive")
    return {10: seconds * 1000, 11: 60_000}


def recover(player_id, *, now_ms=None, pack_notice=None):
    """恢复已有资源并返回变化的物品；保留不足一点的时间，满额时不积存。"""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    changed = []
    with db.player_scope(player_id):
        saved = db.get_stamina_recovery(player_id)
        periods = intervals()
        login = db.get_players_info(player_id, "last_login_time") if len(saved) < 2 else None
        fallback = int(login[0]) if login and login[0] else now_ms
        for item_id in (10, 11):
            previous = min(saved.get(item_id, fallback), now_ms)
            ticks = max(0, now_ms - previous) // periods[item_id]
            detail, updated = item_mgr.recover_stack(
                player_id, item_id, ticks,
            )
            if detail is None:
                continue
            anchor = (now_ms if item_mgr.resource_full(player_id, item_id, detail)
                      else previous + ticks * periods[item_id])
            if updated:
                changed.append(detail)
                if pack_notice is not None:
                    pack_notice.items.add().CopyFrom(detail)
            if saved.get(item_id) != anchor:
                db.set_stamina_recovery(player_id, item_id, anchor)
    return changed


def sync_player(player_id):
    """结算恢复并立即通知本服在线玩家，避免查询或扣费失败后丢失通知。"""
    with db.player_scope(player_id):
        session = next((other for other in get_session()
                        if other.player_id == player_id and not getattr(other, "remote", False)), None)
        if session is None:
            recover(player_id)
        else:
            sync_session(session)


def sync_session(session, *, now_ms=None):
    """向正在运行的本服在线玩家推送实际恢复后的库存。"""
    with db.player_scope(session.player_id):
        if (not getattr(session, "running", True) or not getattr(session, "logged_in", False)
                or getattr(session, "remote", False)):
            return
        notice = PackNotice(status=StatusCode.StatusCode_OK)
        recover(session.player_id, now_ms=now_ms, pack_notice=notice)
        if notice.items:
            session.send(MsgId.PackNotice, notice, 0)
