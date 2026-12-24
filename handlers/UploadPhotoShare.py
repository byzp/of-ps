from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import time

from proto.net_pb2 import UploadPhotoShareReq, UploadPhotoShareRsp, StatusCode

import utils.db as db
from utils import achieve_track, photo_share


@packet_handler(MsgId.UploadPhotoShareReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UploadPhotoShareReq()
        req.ParseFromString(data)

        rsp = UploadPhotoShareRsp()

        if not photo_share.valid_upload(req.file):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)
            return
        player = db.get_players_info(session.player_id, "head,character_id")
        if not player:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)
            return
        head, character_id = player
        appearance = photo_share.appearance_snapshot(session, character_id)

        record = {
            "player_id": session.player_id,
            "player_name": session.player_name,
            "head": head or 0,
            "upload_time": int(time.time()),
            "title": req.title,
            "tag1": req.tag1,
            "tag2": req.tag2,
            "tag3": req.tag3,
            "camera_param": req.camera_param.SerializeToString(),
            "is_activity": req.is_activity,
            "activity_id": 0,
            "likes": set(),
            "favorites": set(),
            "dye_download_total": 0,
            "character_id": appearance.character_id,
            "weapon_id": appearance.weapon_id,
            "appearance": appearance.SerializeToString(),
        }
        stored = photo_share.upload(record, req.file)
        if stored is None:
            rsp.status = StatusCode.StatusCode_PS_UPLOAD_LIMIT
            session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)
            return

        # 只统计成功发布的照片，上传超限不增加进度。
        achieve_track.collection(session, "photo")
        rsp.status = StatusCode.StatusCode_OK
        photo_share.fill_detail(rsp.info, stored)
        session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)  # 2551,2552
