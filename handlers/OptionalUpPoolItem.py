from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    OptionalUpPoolItemReq,
    OptionalUpPoolItemRsp,
    StatusCode,
)

import utils.db as db
from utils import gacha_state


@packet_handler(MsgId.OptionalUpPoolItemReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OptionalUpPoolItemReq()
        req.ParseFromString(data)

        with gacha_state.player_lock(session.player_id):
            self._select(session, req, packet_id)

    def _select(self, session, req, packet_id):
        rsp = OptionalUpPoolItemRsp()
        rsp.status = StatusCode.StatusCode_OK

        info = gacha_state.info_rows().get(req.gacha_id, {})
        fashion = info.get("new_u_i_gacha_type") == 5
        if fashion:
            selected, _ = gacha_state.selection(session.player_id, req.gacha_id)
            if selected:
                if selected != req.item_id:
                    rsp.status = StatusCode.StatusCode_GACHA_OPTIONAL
                gacha_state.fill_info(session.player_id, req.gacha_id, info, rsp.info)
                session.send(MsgId.OptionalUpPoolItemRsp, rsp, packet_id)
                return
            current = gacha_state.banner(session.player_id, req.gacha_id)
            if current is None:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            elif req.item_id not in current["optional_items"]:
                rsp.status = StatusCode.StatusCode_GACHA_ITEM_NOT_EXIST
            if rsp.status != StatusCode.StatusCode_OK:
                session.send(MsgId.OptionalUpPoolItemRsp, rsp, packet_id)
                return

        db.set_gacha_optional(session.player_id, req.gacha_id, req.item_id, req.poo_id)
        if fashion:
            db.set_gacha_guarantee(session.player_id, req.gacha_id, 0)
        gacha_state.fill_info(session.player_id, req.gacha_id, info, rsp.info)

        session.send(MsgId.OptionalUpPoolItemRsp, rsp, packet_id)  # 2207,2208
