"""客户端家具数量：背包为拥有总量，独立快照为已占用数量。"""

from network.msg_id import MsgId
from proto.net_pb2 import (
    EBagItemTag, FurnitureDetailsInfo, FurnitureItemChangeNotice,
    PackNotice, PackNotShowNotice, StatusCode,
)
from utils import item_mgr
from utils import db


def occupied(player_id, session=None):
    """跨场景统计本人已扣库存的家具；手持和临时记录按实例去重。"""
    instances = {
        (row[0], row[1], row[3]): FurnitureDetailsInfo.FromString(row[4]).furniture_item_id
        for row in db.get_player_furnitures(player_id)
    }
    if session is not None:
        for key, item_id in getattr(session, "temp_furnitures", {}).items():
            instances.setdefault(key, item_id)
    counts = {}
    for item_id in instances.values():
        counts[item_id] = counts.get(item_id, 0) + 1
    return counts


def inventory(player_id, session=None):
    """登录快照是已占用数量；未摆放的家具不进入该表。"""
    return [item_mgr.base_item(item_id, count)
            for item_id, count in sorted(occupied(player_id, session).items())]


def project_pack(session, message):
    """仅在发送库存包时转成拥有总量，保留数据库的可用库存及奖励展示数量。

    客户端用背包总量减已占用数量判断能否放置；2312 则是占用数的减量，
    不能拿来发送剩余库存。复制消息避免同一包再次发送时重复加算。
    """
    furniture = [detail for detail in message.items
                 if detail.main_item.item_tag == EBagItemTag.EBagItemTag_Furniture
                 and detail.main_item.WhichOneof("item") == "base_item"]
    if not furniture:
        return message
    with db.player_scope(session.player_id, read_only=True):
        counts = occupied(session.player_id, session)
        result = PackNotice() if isinstance(message, PackNotice) else PackNotShowNotice()
        result.CopyFrom(message)
        for detail in result.items:
            if (detail.main_item.item_tag != EBagItemTag.EBagItemTag_Furniture
                    or detail.main_item.WhichOneof("item") != "base_item"):
                continue
            item_id = detail.main_item.item_id
            raw = db.get_item_detail(session.player_id, item_id)
            available = 0
            if raw:
                stored = type(detail).FromString(raw)
                available = stored.main_item.base_item.num
            detail.CopyFrom(item_mgr.project_total(detail, available, counts.get(item_id, 0)))
        return result


def notify_released(session, counts):
    """频道回收没有客户端收回回调，用 2312 告知占用数减少了多少。"""
    for item_id, count in sorted(counts.items()):
        notice = FurnitureItemChangeNotice(status=StatusCode.StatusCode_OK)
        notice.furniture_item_info.CopyFrom(item_mgr.base_item(item_id, count))
        session.send(MsgId.FurnitureItemChangeNotice, notice, 0)
