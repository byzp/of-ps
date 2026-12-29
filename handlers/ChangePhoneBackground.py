from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ChangePhoneBackgroundReq,
    ChangePhoneBackgroundRsp,
    EBagItemTag,
    StatusCode,
)

import utils.db as db
from utils.res_loader import res
from network.remote_link import sync_player


@packet_handler(MsgId.ChangePhoneBackgroundReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangePhoneBackgroundReq()
        req.ParseFromString(data)

        rsp = ChangePhoneBackgroundRsp()

        # Phone.phone 只配置手机壳；壁纸来自 Item.item 的 WallPaper 分类。
        wallpapers = {
            row["i_d"]
            for row in res.get("Item", {}).get("item", {}).get("datas", [])
            if isinstance(row, dict)
            and row.get("new_bag_item_tag") == EBagItemTag.EBagItemTag_WallPaper
        }
        if req.phone_background not in wallpapers:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ChangePhoneBackgroundRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK

        rsp.phone_background = req.phone_background
        db.set_players_info(session.player_id, "phone_background", req.phone_background)
        sync_player(session)

        session.send(
            MsgId.ChangePhoneBackgroundRsp, rsp, packet_id
        )  # 更换手机背景 1517 1518
