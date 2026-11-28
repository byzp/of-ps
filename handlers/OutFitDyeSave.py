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


@packet_handler(MsgId.OutFitDyeSaveReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutFitDyeSaveReq()
        req.ParseFromString(data)

        rsp = OutFitDyeSaveRsp()
        pack = None

        if req.is_save_dye_result:
            # 保存只检查衣装及方案；生成颜色时已结算，不检查任何资源余额。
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
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK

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
