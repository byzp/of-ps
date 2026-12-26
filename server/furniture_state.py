"""频道家具的临时状态与离开频道回收。"""

from contextlib import contextmanager, nullcontext

from proto.net_pb2 import EBagItemTag, FurnitureDetailsInfo, ItemDetail, PackNotice, SceneGardenFurnitureRemoveNotice, StatusCode

from network.msg_id import MsgId
from server import scene_data
import utils.db as db
from utils import furniture_inventory, item_mgr
from utils.res_loader import table_rows


def is_temporary_location(session, scene_id=None, channel_id=None):
    """只有本人私人花园的已放置家具长期保留，其余地点均随离场回收。"""
    if scene_id is None:
        scene_id = session.scene_id
    if channel_id is None:
        channel_id = session.channel_id
    return (scene_id, channel_id) != (9999, session.player_id)


def track(session, scene_id, channel_id, furniture_id, item_id):
    """记录需要回收的家具：访客频道摆放的家具，以及从场景拿起的家具。"""
    lock = getattr(session, "temp_furniture_lock", None)
    with db.player_scope(session.player_id), (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if records is None:
            records = {}
            session.temp_furnitures = records
        key = (int(scene_id), int(channel_id), int(furniture_id))
        records[key] = int(item_id)


@contextmanager
def furniture_lock(session):
    """库存和临时家具共用固定锁顺序，与换频道回收一致。"""
    lock = getattr(session, "temp_furniture_lock", None)
    with db.player_scope(session.player_id):
        with (lock if lock is not None else nullcontext()):
            yield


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


def placed_furnitures(session):
    """公共家具拿起时保留原记录用于重启返还，但不再作为落地家具展示或使用。"""
    players = scene_data.get_scene_sessions(session.scene_id, session.channel_id)
    if not any(player is session for player in players):
        players.append(session)
    held = {(player.player_id, player.scene_player.status.value1) for player in players
            if player.scene_player.status.id == 7001}
    return [row for row in db.get_furniture(session.scene_id, session.channel_id)
            if (row[2], row[3]) not in held]


def save_placement(session, details, pack):
    """调用方持家具锁；两种放置协议首次落地均扣一件，移动与重放不重复扣。"""
    item_id = details.furniture_item_id
    if details.furniture_id <= 0:
        return StatusCode.StatusCode_BAD_REQ
    config = next((row for row in table_rows("HomeItem", "home_item")
                   if isinstance(row, dict) and row.get("item_i_d") == item_id), None)
    if config is None:
        return StatusCode.StatusCode_FURNITURE_NOT_EXIST
    current = get_details(session, details.furniture_id)
    if current is not None:
        if current.furniture_item_id != item_id:
            return StatusCode.StatusCode_BAD_REQ
    else:
        raw = db.get_item_detail(session.player_id, item_id)
        inventory = ItemDetail.FromString(raw) if raw else None
        if (inventory is None or inventory.main_item.item_tag != EBagItemTag.EBagItemTag_Furniture
                or inventory.main_item.WhichOneof("item") != "base_item"):
            return StatusCode.StatusCode_ITEM_NOT_ENOUGH
        remaining = item_mgr.take(session.player_id, item_id, 1)
        if remaining is None:
            return StatusCode.StatusCode_ITEM_NOT_ENOUGH
        pack.items.add().CopyFrom(remaining)
    db.set_furniture(session.scene_id, session.channel_id, session.player_id,
                     details.furniture_id, details.SerializeToString())
    if is_temporary_location(session):
        track(session, session.scene_id, session.channel_id, details.furniture_id, item_id)
    else:
        untrack(session, session.scene_id, session.channel_id, details.furniture_id)
    return StatusCode.StatusCode_OK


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
    with db.player_scope(session.player_id), (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        if records:
            records.pop((int(scene_id), int(channel_id), int(furniture_id)), None)


def untrack_location(session, scene_id, channel_id):
    lock = getattr(session, "temp_furniture_lock", None)
    with db.player_scope(session.player_id), (lock if lock is not None else nullcontext()):
        records = getattr(session, "temp_furnitures", None)
        location = (int(scene_id), int(channel_id))
        if records:
            for key in tuple(records):
                if key[:2] == location:
                    del records[key]


def _saved_records(player_id):
    records = {}
    for scene_id, channel_id, _owner, furniture_id, blob in db.get_player_furnitures(player_id):
        if (scene_id, channel_id) != (9999, player_id):
            detail = FurnitureDetailsInfo.FromString(blob)
            records[(scene_id, channel_id, furniture_id)] = detail.furniture_item_id
    return records


def _refund_records(player_id, records, pack):
    """调用方持玩家锁；删除场景记录，同一实例仅归还一次。"""
    db.delete_tracked_furnitures(player_id, records)
    for item_id in records.values():
        item_mgr.grant_single_item(player_id, item_id, pack_notice=pack)


def recover_saved():
    """启动、尚无在线会话时，用原有家具表归还上次进程遗留的公共家具。"""
    players = db.db.execute(
        "SELECT DISTINCT player_id FROM furnitures WHERE scene_id<>9999 OR channel_id<>player_id"
    ).fetchall()
    for (player_id,) in players:
        with db.player_scope(player_id):
            _refund_records(player_id, _saved_records(player_id), None)


def reclaim(session):
    """离开频道时归还临时家具和从场景拿起后尚未放回的家具。"""
    with db.player_scope(session.player_id):
        _reclaim(session)


def _reclaim(session):
    lock = getattr(session, "temp_furniture_lock", None)
    pack = PackNotice(status=StatusCode.StatusCode_OK)
    removed = []
    with (lock if lock is not None else nullcontext()):
        session.pending_furniture = None
        if session.scene_player.status.id == 7001:
            session.scene_player.ClearField("status")
        tracked = getattr(session, "temp_furnitures", None)
        # 只回收该连接登记的实例；顶号后的旧连接稍后 close 不能碰新连接的摆放。
        records = dict(tracked) if tracked else {}
        if not records:
            return
        _refund_records(session.player_id, records, pack)
        for key, item_id in records.items():
            scene_id, channel_id, furniture_id = key
            removed.append((scene_id, channel_id, furniture_id, item_id))
        if tracked:
            tracked.clear()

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
