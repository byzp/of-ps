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

        head = 0
        character_id = 0
        head, character_id = db.get_players_info(session.player_id, "head,character_id")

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
            "character_id": character_id or 0,
            "weapon_id": 0,  # 拍照时的武器/时装快照客户端未上报, 置 0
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
