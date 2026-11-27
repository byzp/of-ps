"""频道家具的临时状态与离开频道回收。"""

from contextlib import nullcontext

from proto.net_pb2 import PackNotice, SceneGardenFurnitureRemoveNotice, StatusCode

from network.msg_id import MsgId
from server import scene_data
import utils.db as db
from utils import item_mgr


def is_temporary_location(session, scene_id=None, channel_id=None):
    """访客在他人花园频道放置的家具只在当前频道有效。"""
    if scene_id is None:
        scene_id = session.scene_id
    if channel_id is None:
        channel_id = session.channel_id
    return scene_id == 9999 and channel_id != session.player_id


def track(session, scene_id, channel_id, furniture_id, item_id):
    """记录本次连接在访客频道放置的家具。"""
    lock = getattr(session, "temp_furniture_lock", None)
    with (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if records is None:
            records = {}
            session.temp_furnitures = records
        records[(int(scene_id), int(channel_id), int(furniture_id))] = int(item_id)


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
    """离开频道时删除临时家具并归还家具道具。"""
    lock = getattr(session, "temp_furniture_lock", None)
    pack = PackNotice(status=StatusCode.StatusCode_OK)
    removed = []
    with (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if not records:
            return
        for key, item_id in tuple(records.items()):
            scene_id, channel_id, furniture_id = key
            row = db.get_furniture(scene_id, channel_id, session.player_id, furniture_id)
            if row:
                db.del_furniture(scene_id, channel_id, session.player_id, furniture_id)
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
        for other in scene_data.get_session():
            if other.scene_id == scene_id and other.channel_id == channel_id:
                other.send(MsgId.SceneGardenFurnitureRemoveNotice, notice, 0)

    if pack.items and getattr(session, "running", True):
        session.send(MsgId.PackNotice, pack, 0)
