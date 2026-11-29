from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PhotoShareCopyFashionDyeReq,
    PhotoShareCopyFashionDyeRsp,
    ItemDetail,
    PackNotice,
    PhotoDetailInfo,
    StatusCode,
)

import utils.db as db
from utils.res_loader import table_rows
from utils import item_mgr, shop_state


@packet_handler(MsgId.PhotoShareCopyFashionDyeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PhotoShareCopyFashionDyeReq()
        req.ParseFromString(data)

        with shop_state.purchase_lock(session.player_id):
            self._copy(session, req, packet_id)

    def _copy(self, session, req, packet_id):
        rsp = PhotoShareCopyFashionDyeRsp()

        record = db.get_photo_share(req.code, session.player_id)
        if record is None:
            rsp.status = StatusCode.StatusCode_PS_NOT_EXIST
            session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)
            return
        raw = db.get_photo_appearance(req.code)
        appearance = PhotoDetailInfo.FromString(raw) if raw is not None else PhotoDetailInfo()
        source = next((outfit for outfit in appearance.outfits
                       if outfit.outfit_id == req.outfit.outfit_id), None)
        index = req.outfit.dye_schemes.scheme_index
        if source is None or index >= Config.MAX_DYE_SCHEME_NUM:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)
            return

        # 把分享照片中时装的染色方案复制到自己的同款时装上
        item_b = db.get_item_detail(session.player_id, req.outfit.outfit_id)
        if not item_b or isinstance(item_b, list):
            # 自己没有这件时装
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)
            return

        outfit_item = ItemDetail()
        outfit_item.ParseFromString(item_b)
        if outfit_item.main_item.WhichOneof("item") != "outfit":
            rsp.status = StatusCode.StatusCode_OUTFIT_TYPE_DIFFER
            session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)
            return
        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK
        _cost = next(
            (
                e.get("values")
                for e in table_rows("GlobalConfig", "config")
                if isinstance(e, dict) and e.get("key") == "PhotoWall_CopyDye_Currency"
            ),
            None,
        )
        if _cost:
            if (not isinstance(_cost, (list, tuple)) or len(_cost) != 2
                    or any(not isinstance(value, (int, str)) for value in _cost)):
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)
                return
            _cid, _cnum = map(int, _cost)
            if not item_mgr.consume_items(
                session.player_id,
                [(_cid, _cnum)],
                pack_notice=notice,
                session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)
                return

        schemes = outfit_item.main_item.outfit.dye_schemes
        while len(schemes) <= index:
            schemes.add(scheme_index=len(schemes))
        ds = schemes[index]
        ds.CopyFrom(source.dye_schemes)
        ds.scheme_index = index
        ds.is_un_lock = True
        db.set_item_detail(
            session.player_id,
            outfit_item.SerializeToString(),
            req.outfit.outfit_id,
        )

        # 分享记录的染色下载数 +1
        db.record_photo_dye_download(req.code, session.player_id, req.outfit.outfit_id)

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.PhotoShareCopyFashionDyeRsp, rsp, packet_id)  # 2561,2562

        notice.items.add().CopyFrom(outfit_item)
        session.send(MsgId.PackNotice, notice, 0)
