"""照片墙的协议组装和本地图片路径；所有业务状态直接读取数据库。"""

from pathlib import Path

from config import Config
from proto.net_pb2 import PhotoDetailInfo, PhotoOperateType, StatusCode
from utils import db, pb_create


def photo_path(code):
    """上传与HTTP读取共用路径，bin文件中保存原始WebP字节。"""
    return Path(Config.PHOTO_STORAGE_DIR).resolve() / f"{int(code)}.bin"


def upload_limit():
    """历史扩容记录不再增加容量，配置只能进一步收紧10张上限。"""
    return min(10, max(0, Config.PHOTO_UPLOAD_MAX_BASE))


def valid_upload(content):
    return 0 < len(content) <= min(10 * 1024 * 1024, Config.PHOTO_UPLOAD_MAX_BYTES)


class _PendingUpload:
    """保存失败时清理本次文件及记录，异常继续交给分发层处理。"""

    def __init__(self, target, code, player_id):
        self.target = target
        self.code = code
        self.player_id = player_id

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is not None:
            self.target.unlink(missing_ok=True)
            db.del_photo_share(str(self.code), self.player_id)


def appearance_snapshot(session, character_id):
    """按当前领队及其使用中的衣装、染色方案构造不可随换装变化的快照。"""
    scene_leader = session.scene_player.team.char1
    character_id = scene_leader.char_id or character_id
    character = pb_create.make_SceneTeam(session.player_id, [character_id]).char1
    info = PhotoDetailInfo(
        character_id=character.char_id, weapon_id=character.weapon_id,
        badge=character.character_appearance.badge or Config.DEFAULT_BADGE_ID,
    )
    preset = character.outfit_preset
    for field, outfit_id in preset.ListFields():
        if field.type != field.TYPE_UINT32 or not outfit_id:
            continue
        dye_field = {"clothes": "cloth_dye_scheme", "ornament": "orn_dye_scheme"}.get(
            field.name, field.name + "_dye_scheme",
        )
        outfit = info.outfits.add(outfit_id=outfit_id)
        outfit.dye_schemes.CopyFrom(getattr(preset, dye_field))
    return info


@db.operation
def upload(record, content):
    """持锁校验现有玩家、图片及额度；拒绝时返回None，不产生照片或文件。"""
    player_id = record["player_id"]
    if not valid_upload(content) or not db.get_players_info(player_id, "player_id"):
        return None
    if db.count_photo_shares(player_id) >= upload_limit():
        return None
    record["code"] = db.next_photo_code()
    target = photo_path(record["code"])
    # 不覆盖已有分享或遗留文件，分享码只能由服务端分配。
    while db.get_photo_share(record["code"], player_id) is not None or target.exists():
        record["code"] += 1
        target = photo_path(record["code"])
    target.parent.mkdir(parents=True, exist_ok=True)
    with _PendingUpload(target, record["code"], player_id):
        db.save_social_photo(record)
        stored = db.get_photo_share(record["code"], player_id)
        if stored is None or stored["player_id"] != player_id:
            raise ValueError("photo upload record was not saved")
        target.write_bytes(content)
    return stored


def fill_preview(info, record):
    for field in ("code", "player_id", "player_name", "head", "title", "likes_total",
                  "likes_status", "activity_id"):
        setattr(info, field, record[field])
    info.player_label = record["player_id"]
    info.status = 1  # AuditStatus_SUCCESS


def fill_detail(info, record, viewer_id=None):
    for field in ("code", "player_id", "player_name", "head", "upload_time", "title",
                  "tag1", "tag2", "tag3", "likes_total", "favorite_total",
                  "dye_download_total", "likes_status", "favorite_status",
                  "character_id", "weapon_id", "activity_id"):
        setattr(info, field, record[field])
    info.player_label = record["player_id"]
    if record["camera_param"]:
        info.camera_param.ParseFromString(record["camera_param"])
    appearance = db.get_photo_appearance(record["code"])
    if appearance is not None:
        snapshot = PhotoDetailInfo.FromString(appearance)
        info.badge = snapshot.badge
        info.outfits.extend(snapshot.outfits)
    # outfit_ids是查看者已复制过的衣装，不是照片所穿衣装列表。
    info.outfit_ids.extend(db.get_photo_dye_downloads(
        record["code"], record["player_id"] if viewer_id is None else viewer_id,
    ))
    info.status = 1  # AuditStatus_SUCCESS


@db.operation
def change_title(player_id, req):
    record = db.get_photo_share(req.code, player_id)
    if record is None or record["player_id"] != player_id:
        return StatusCode.StatusCode_PS_NOT_EXIST
    db.update_photo_title(req.code, req.title, req.tag1, req.tag2)
    return StatusCode.StatusCode_OK


@db.operation
def operate(player_id, req):
    record = db.get_photo_share(req.code, player_id)
    if record is None:
        return StatusCode.StatusCode_PS_NOT_EXIST
    match req.operate_type:
        case PhotoOperateType.PhotoOperateType_LIKE:
            db.set_photo_relation(req.code, player_id, "likes", True)
        case PhotoOperateType.PhotoOperateType_LIKE_CANCEL:
            db.set_photo_relation(req.code, player_id, "likes", False)
        case PhotoOperateType.PhotoOperateType_FAVORITE:
            db.set_photo_relation(req.code, player_id, "favorites", True)
        case PhotoOperateType.PhotoOperateType_FAVORITE_CANCEL:
            db.set_photo_relation(req.code, player_id, "favorites", False)
        case PhotoOperateType.PhotoOperateType_DEL:
            if record["player_id"] != player_id:
                return StatusCode.StatusCode_FAIL
            # 文件删除失败时保留记录和额度，允许重试，不能留下无限制的孤儿文件。
            photo_path(record["code"]).unlink(missing_ok=True)
            db.del_photo_share(str(req.code), player_id)
        case PhotoOperateType.PhotoOperateType_MOVE:
            if record["player_id"] != player_id:
                return StatusCode.StatusCode_FAIL
            active = not record["is_activity"]
            db.set_photo_activity(req.code, active, req.activity_id if active else record["activity_id"])
    return StatusCode.StatusCode_OK
