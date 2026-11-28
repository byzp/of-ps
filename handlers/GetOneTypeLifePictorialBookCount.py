from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import utils.db as db

from proto.net_pb2 import (
    GetOneTypeLifePictorialBookCountReq,
    GetOneTypeLifePictorialBookCountRsp,
    StatusCode,
)


@packet_handler(MsgId.GetOneTypeLifePictorialBookCountReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetOneTypeLifePictorialBookCountReq()
        req.ParseFromString(data)

        rsp = GetOneTypeLifePictorialBookCountRsp()
        rsp.status = StatusCode.StatusCode_OK
        for item_id, count in db.get_life_craft_counts(session.player_id, req.life_type).items():
            entry = rsp.life_achieve_count_lst.add()
            entry.id = item_id
            entry.count = count
        session.send(
            MsgId.GetOneTypeLifePictorialBookCountRsp, rsp, packet_id
        )  # 1365,1366
