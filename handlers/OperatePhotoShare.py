from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import logging

from proto.net_pb2 import (
    OperatePhotoShareReq,
    OperatePhotoShareRsp,
    PhotoOperateType,
    StatusCode,
)

import server.photo_share as ps
import utils.db as db

logger = logging.getLogger(__name__)


@packet_handler(MsgId.OperatePhotoShareReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OperatePhotoShareReq()
        req.ParseFromString(data)

        rsp = OperatePhotoShareRsp()
        rsp.code = req.code

        with ps.lock_photo:
            record = ps.photos.get(req.code)
            if not record:
                rsp.status = StatusCode.StatusCode_PS_NOT_EXIST
                session.send(MsgId.OperatePhotoShareRsp, rsp, packet_id)
                return

            rsp.status = StatusCode.StatusCode_OK
            match req.operate_type:
                case PhotoOperateType.PhotoOperateType_LIKE:
                    if session.player_id not in record["likes"]:
                        db.set_photo_relation(req.code, session.player_id, "likes", True)
                        record["likes"].add(session.player_id)
                case PhotoOperateType.PhotoOperateType_LIKE_CANCEL:
                    if session.player_id in record["likes"]:
                        db.set_photo_relation(req.code, session.player_id, "likes", False)
                        record["likes"].discard(session.player_id)
                case PhotoOperateType.PhotoOperateType_FAVORITE:
                    if session.player_id not in record["favorites"]:
                        db.set_photo_relation(req.code, session.player_id, "favorites", True)
                        record["favorites"].add(session.player_id)
                case PhotoOperateType.PhotoOperateType_FAVORITE_CANCEL:
                    if session.player_id in record["favorites"]:
                        db.set_photo_relation(req.code, session.player_id, "favorites", False)
                        record["favorites"].discard(session.player_id)
                case PhotoOperateType.PhotoOperateType_DEL:
                    if record["player_id"] == session.player_id:
                        db.del_photo_share(str(req.code), session.player_id)
                        del ps.photos[req.code]
                    else:
                        rsp.status = StatusCode.StatusCode_FAIL
                case PhotoOperateType.PhotoOperateType_MOVE:
                    # 照片在活动区/普通区间移动: 切换记录的 activity 归属
                    record["is_activity"] = not record.get("is_activity", False)
                    if record["is_activity"]:
                        record["activity_id"] = req.activity_id
                    db.set_photo_activity(req.code, record["is_activity"], record["activity_id"])
                case _:
                    logger.info(
                        "OperatePhotoShareReq 未知 operate_type=%s", req.operate_type
                    )

        session.send(MsgId.OperatePhotoShareRsp, rsp, packet_id)  # 2559,2560
