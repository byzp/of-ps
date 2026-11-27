from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    OutFitDyeSaveReq,
    OutFitDyeSaveRsp,
    ItemDetail,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils.res_loader import table_rows
from utils import item_mgr


@packet_handler(MsgId.OutFitDyeSaveReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutFitDyeSaveReq()
        req.ParseFromString(data)

        rsp = OutFitDyeSaveRsp()
        pack = None

        if req.is_save_dye_result:
            # 在任何扣费之前确认衣装及方案有效。
            blob = db.get_item_detail(session.player_id, req.outfit_id)
            if not isinstance(blob, (bytes, bytearray)) or not blob:
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                return
            outfit = ItemDetail()
            outfit.ParseFromString(blob)
            if outfit.main_item.WhichOneof("item") != "outfit":
                rsp.status = StatusCode.StatusCode_OUTFIT_TYPE_DIFFER
                session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                return
            scheme = next(
                (s for s in outfit.main_item.outfit.dye_schemes
                 if s.scheme_index == req.scheme_index),
                None,
            )
            if scheme is None or not scheme.is_un_lock:
                rsp.status = StatusCode.StatusCode_OUTFIT_SCHEME_INDEX_NOT_UNLOCK
                session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                return
            paid = (
                db.get_kv(session.player_id, "outfit_dye", "pending_paid", 0) == 1
                and db.get_kv(session.player_id, "outfit_dye", "pending_outfit") == req.outfit_id
                and db.get_kv(session.player_id, "outfit_dye", "pending_scheme") == req.scheme_index
                and db.get_kv(session.player_id, "outfit_dye", "pending_color")
                == session.color_data[2].SerializeToString()
                and session.color_data[2].pos == req.pos
            )
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            _price = next(
                (
                    e.get("values")
                    for e in table_rows("GlobalConfig", "config")
                    if isinstance(e, dict) and e.get("key") == "Fashion_Customize_Color_Price"
                ),
                "102:100",
            )
            if isinstance(_price, (list, tuple)):
                _price = _price[0] if _price else "102:100"
            if _price is None:
                _price = "102:100"
            if not isinstance(_price, str):
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                return
            _pid, _, _pnum = _price.partition(":")
            # 染剂已经在 OutfitDye 扣除，仅自定义取色收取保存费用。
            if not paid and not item_mgr.consume_items(
                session.player_id,
                [(int(_pid), int(_pnum or 100))],
                pack_notice=pack,
                session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                return

        rsp.status = StatusCode.StatusCode_OK

        if req.is_save_dye_result:
            rsp.scheme_index = req.scheme_index
            rsp.pos_color.CopyFrom(session.color_data[2])
            rsp.pos_color.pos = req.pos
            rsp.is_save_dye_result = True
            find = False
            for color in scheme.colors:
                if color.pos == req.pos:
                    color.red = session.color_data[2].red
                    color.green = session.color_data[2].green
                    color.blue = session.color_data[2].blue
                    find = True
                    break
            if not find:
                color = scheme.colors.add()
                color.CopyFrom(rsp.pos_color)
                color.pos = req.pos
            db.set_item_detail(
                session.player_id, outfit.SerializeToString(), req.outfit_id
            )
            rsp.items.add().CopyFrom(outfit)
        session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
        if pack is not None:
            pack.items.add().CopyFrom(outfit)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
