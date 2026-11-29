from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PhotoShareSearchReq,
    PhotoShareSearchRsp,
    PhotoSearchType,
    PhotoSearchTextType,
    StatusCode,
)

from config import Config
from utils import photo_share
import utils.db as db


@packet_handler(MsgId.PhotoShareSearchReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PhotoShareSearchReq()
        req.ParseFromString(data)

        rsp = PhotoShareSearchRsp()
        rsp.status = StatusCode.StatusCode_OK

        activity = req.search_type in (PhotoSearchType.PhotoSearchType_Activity,
                                      PhotoSearchType.PhotoSearchType_Activity_Rank)
        filters = {
            "activity": activity,
            "rank": req.search_type in (PhotoSearchType.PhotoSearchType_TODAY,
                                         PhotoSearchType.PhotoSearchType_TOTAL,
                                         PhotoSearchType.PhotoSearchType_Activity_Rank),
            "start": req.start_index, "end": req.end_index,
        }
        if req.search_type == PhotoSearchType.PhotoSearchType_MY_SHARE:
            filters["owner_id"] = session.player_id
        elif req.search_type == PhotoSearchType.PhotoSearchType_MY_FAVORITE:
            filters["favorite"] = True
        elif req.search_type in (PhotoSearchType.PhotoSearchType_SEARCH, PhotoSearchType.PhotoSearchType_SEARCH_PAGE):
            if req.text_type == PhotoSearchTextType.PhotoSearchTextType_CODE:
                filters["code"] = int(req.text) if req.text.isdigit() else 0
            elif req.text_type == PhotoSearchTextType.PhotoSearchTextType_UID:
                filters["owner_id"] = int(req.text) if req.text.isdigit() else 0
            else:
                filters["text"] = req.text
        records, rsp.total_num = db.search_photo_shares(session.player_id, **filters)
        target = rsp.activity_photos if activity else rsp.photos
        for record in records:
            photo_share.fill_preview(target.add(), record)
        rsp.end_index = req.start_index + len(records)
        rsp.today_upload_limit = Config.PHOTO_TODAY_UPLOAD_LIMIT
        rsp.upload_max_num = Config.PHOTO_UPLOAD_MAX_BASE + db.get_photo_upload_grid(session.player_id)

        session.send(MsgId.PhotoShareSearchRsp, rsp, packet_id)  # 2555,2556
