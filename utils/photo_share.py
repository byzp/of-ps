"""照片墙的协议组装和本地图片路径；所有业务状态直接读取数据库。"""

from pathlib import Path

from config import Config
from proto.net_pb2 import PhotoOperateType, StatusCode
from utils import db


def photo_path(code):
    """上传与HTTP读取共用路径，bin文件中保存原始WebP字节。"""
    return Path(Config.PHOTO_STORAGE_DIR).resolve() / f"{int(code)}.bin"


@db.operation
def upload(record, content):
    """持锁检查额度并保存图片与元数据；超限返回None，不产生照片或文件。"""
    limit = Config.PHOTO_UPLOAD_MAX_BASE + db.get_photo_upload_grid(record["player_id"])
    if db.count_photo_shares(record["player_id"]) >= limit:
        return None
    record["code"] = db.next_photo_code()
    if content:
        target = photo_path(record["code"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    db.save_social_photo(record)
    return db.get_photo_share(record["code"], record["player_id"])


def fill_preview(info, record):
    for field in ("code", "player_id", "player_name", "head", "title", "likes_total",
                  "likes_status", "activity_id"):
        setattr(info, field, record[field])
    info.player_label = record["player_id"]
    info.status = 1  # AuditStatus_SUCCESS


def fill_detail(info, record):
    for field in ("code", "player_id", "player_name", "head", "upload_time", "title",
                  "tag1", "tag2", "tag3", "likes_total", "favorite_total",
                  "dye_download_total", "likes_status", "favorite_status",
                  "character_id", "weapon_id", "activity_id"):
        setattr(info, field, record[field])
    info.player_label = record["player_id"]
    if record["camera_param"]:
        info.camera_param.ParseFromString(record["camera_param"])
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
            db.del_photo_share(str(req.code), player_id)
        case PhotoOperateType.PhotoOperateType_MOVE:
            active = not record["is_activity"]
            db.set_photo_activity(req.code, active, req.activity_id if active else record["activity_id"])
    return StatusCode.StatusCode_OK
