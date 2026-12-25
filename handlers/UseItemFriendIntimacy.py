from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    UseItemFriendIntimacyReq,
    UseItemFriendIntimacyRsp,
    PackNotice,
    StatusCode,
    FriendStatus,
)
import utils.db as db
from utils.res_loader import find_row, table_rows
from utils import item_mgr
from utils import refresh

"""
# 好友亲密度道具 2651 2652
Item.relate_i_d = 增加的亲密度(1501/1502/1503 -> 5/10/20);
GlobalConfig: IntimacyMax=99999 总上限, IntimacyGiftMaxUseNumber=999 每日赠送次数上限,
IntimacyLevelUnLockGift=1 亲密度等级>=1(即已是好友)才可赠送。
每日赠送计数持久化于 intimacy_daily。
"""


def _config_int(key, default):
    for row in table_rows("GlobalConfig", "config"):
        if not isinstance(row, dict) or row.get("key") != key:
            continue
        values = row.get("values")
        if not isinstance(values, (list, tuple)) or not values:
            return default
        value = values[0]
        return int(value) if isinstance(value, (int, str)) else default
    return default


@packet_handler(MsgId.UseItemFriendIntimacyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UseItemFriendIntimacyReq()
        req.ParseFromString(data)

        rsp = UseItemFriendIntimacyRsp()
        rsp.friend_id = req.friend_id

        # 道具配置(new_bag_item_tag=45 亲密度道具, relate_i_d=增加值)
        cfg = find_row("Item", "item", req.item_id)
        increase_value = cfg.get("relate_i_d") if cfg and cfg.get("new_bag_item_tag") == 45 else None
        increase = int(increase_value) if isinstance(increase_value, (int, str)) else 0
        item_data = db.get_item_detail(session.player_id, req.item_id)
        if increase <= 0 or not item_data:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            rsp.intimacy = 0
            session.send(MsgId.UseItemFriendIntimacyRsp, rsp, packet_id)
            return

        # 双向好友关系校验
        friend_row = db.get_friend_info(
            session.player_id, req.friend_id, "friend_status,friend_intimacy"
        )
        reverse_status = db.get_friend_info(req.friend_id, session.player_id, "friend_status")[0]
        if (req.friend_id == session.player_id or len(friend_row) != 2
                or friend_row[0] != FriendStatus.FriendStatus_FRIEND
                or reverse_status != FriendStatus.FriendStatus_FRIEND):
            rsp.status = StatusCode.StatusCode_FRIEND_NOT_EXIST
            rsp.intimacy = 0
            session.send(MsgId.UseItemFriendIntimacyRsp, rsp, packet_id)
            return
        current_intimacy = friend_row[1] if friend_row[1] is not None else 0
        intimacy_max = _config_int("IntimacyMax", 99999)
        if current_intimacy >= intimacy_max:
            rsp.status = StatusCode.StatusCode_FRIEND_INTIMACY_LIMIT
            rsp.intimacy = current_intimacy
            session.send(MsgId.UseItemFriendIntimacyRsp, rsp, packet_id)
            return

        # 每日赠送次数(IntimacyGiftMaxUseNumber)
        day = refresh.day_index()
        used = int(db.get_intimacy_daily_count(session.player_id, req.friend_id, day) or 0)
        cap = _config_int("IntimacyGiftMaxUseNumber", 999)
        if used >= cap:
            rsp.status = StatusCode.StatusCode_FRIEND_INTIMACY_DAY_GIFT_LIMIT
            rsp.intimacy = current_intimacy
            session.send(MsgId.UseItemFriendIntimacyRsp, rsp, packet_id)
            return

        # 统一扣费并直接同步返回的余额。
        item = item_mgr.take(session.player_id, req.item_id, 1)
        if item is None:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            rsp.intimacy = current_intimacy
            session.send(MsgId.UseItemFriendIntimacyRsp, rsp, packet_id)
            return

        # 亲密度双向同步, IntimacyMax 封顶
        new_intimacy = min(current_intimacy + increase, intimacy_max)
        db.set_friend_info(
            session.player_id, req.friend_id, "friend_intimacy", new_intimacy
        )
        db.set_friend_info(
            req.friend_id, session.player_id, "friend_intimacy", new_intimacy
        )
        db.set_intimacy_daily_count(session.player_id, req.friend_id, day, used + 1)

        rsp.status = StatusCode.StatusCode_OK
        rsp.intimacy = new_intimacy
        session.send(
            MsgId.UseItemFriendIntimacyRsp, rsp, packet_id
        )  # 2651 2652 使用道具增加好友亲密度

        # 数量更新通知
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        pack.items.add().CopyFrom(item)
        session.send(MsgId.PackNotice, pack, packet_id)
