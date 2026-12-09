"""频道家具的临时状态与离开频道回收。"""

from contextlib import nullcontext

from proto.net_pb2 import FurnitureDetailsInfo, PackNotice, SceneGardenFurnitureRemoveNotice, StatusCode

from network.msg_id import MsgId
from server import scene_data
import utils.db as db
from utils import furniture_inventory, item_mgr


def is_temporary_location(session, scene_id=None, channel_id=None):
    """访客在他人花园频道放置的家具只在当前频道有效。"""
    if scene_id is None:
        scene_id = session.scene_id
    if channel_id is None:
        channel_id = session.channel_id
    return scene_id == 9999 and channel_id != session.player_id


def track(session, scene_id, channel_id, furniture_id, item_id):
    """记录需要回收的家具：访客频道摆放的家具，以及从场景拿起的家具。"""
    lock = getattr(session, "temp_furniture_lock", None)
    with (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if records is None:
            records = {}
            session.temp_furnitures = records
        records[(int(scene_id), int(channel_id), int(furniture_id))] = int(item_id)


def furniture_lock(session):
    lock = getattr(session, "temp_furniture_lock", None)
    return lock if lock is not None else nullcontext()


def tracked_item(session, furniture_id):
    records = getattr(session, "temp_furnitures", None)
    if not records:
        return 0
    return records.get((session.scene_id, session.channel_id, furniture_id), 0)


def get_details(session, furniture_id):
    """读取本人摆放或已从场景拿起的家具，不把背包中尚未放置的家具当作已消耗。"""
    row = db.get_furniture(
        session.scene_id, session.channel_id, session.player_id, furniture_id
    )
    if row:
        return FurnitureDetailsInfo.FromString(row[-1])
    item_id = tracked_item(session, furniture_id)
    if item_id:
        return FurnitureDetailsInfo(furniture_id=furniture_id, furniture_item_id=item_id)
    return None


def return_to_inventory(session, details, pack):
    """调用方持家具锁；只归还已经摆放扣除的道具，不产生获取奖励成就。"""
    db.del_furniture(
        session.scene_id, session.channel_id, session.player_id, details.furniture_id
    )
    untrack(session, session.scene_id, session.channel_id, details.furniture_id)
    if details.furniture_item_id:
        item_mgr.grant_single_item(
            session.player_id, details.furniture_item_id, pack_notice=pack
        )
    holding = session.scene_player.status
    if holding.id == 7001 and holding.value1 == details.furniture_id:
        session.scene_player.ClearField("status")


def notify_removed(session, details):
    notice = SceneGardenFurnitureRemoveNotice(
        status=StatusCode.StatusCode_OK,
        furniture_id=details.furniture_id, item_id=details.furniture_item_id,
    )
    scene_data.broadcast_scene(
        session.scene_id, session.channel_id,
        MsgId.SceneGardenFurnitureRemoveNotice, notice, source=session,
    )


def untrack(session, scene_id, channel_id, furniture_id):
    lock = getattr(session, "temp_furniture_lock", None)
    with (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if not records:
            return
        records.pop((int(scene_id), int(channel_id), int(furniture_id)), None)


def untrack_location(session, scene_id, channel_id):
    lock = getattr(session, "temp_furniture_lock", None)
    with (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if not records:
            return
        location = (int(scene_id), int(channel_id))
        for key in tuple(records):
            if key[:2] == location:
                del records[key]


def reclaim(session):
    """离开频道时归还临时家具和从场景拿起后尚未放回的家具。"""
    with db.player_scope(session.player_id):
        _reclaim(session)


def _reclaim(session):
    lock = getattr(session, "temp_furniture_lock", None)
    pack = PackNotice(status=StatusCode.StatusCode_OK)
    removed = []
    with (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if not records:
            return
        holding = session.scene_player.status
        if holding.id == 7001 and (
            session.scene_id, session.channel_id, holding.value1
        ) in records:
            session.scene_player.ClearField("status")
        db.delete_tracked_furnitures(session.player_id, records)
        for key, item_id in tuple(records.items()):
            scene_id, channel_id, furniture_id = key
            detail = item_mgr.grant_single_item(
                session.player_id,
                item_id,
                num=1,
                pack_notice=pack,
            )
            removed.append((scene_id, channel_id, furniture_id, detail.main_item.item_id))
            del records[key]

    for scene_id, channel_id, furniture_id, item_id in removed:
        notice = SceneGardenFurnitureRemoveNotice(status=StatusCode.StatusCode_OK)
        notice.furniture_id = furniture_id
        notice.item_id = item_id
        scene_data.broadcast_scene(scene_id, channel_id, MsgId.SceneGardenFurnitureRemoveNotice, notice)

    if pack.items and getattr(session, "running", True):
        released = {}
        for _, _, _, item_id in removed:
            released[item_id] = released.get(item_id, 0) + 1
        furniture_inventory.notify_released(session, released)
        session.send(MsgId.PackNotice, pack, 0)
