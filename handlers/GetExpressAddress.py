from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GetExpressAddressReq, GetExpressAddressRsp, StatusCode

from utils import db, item_mgr


@packet_handler(MsgId.GetExpressAddressReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetExpressAddressReq()
        req.ParseFromString(data)

        rsp = GetExpressAddressRsp()
        rsp.status = StatusCode.StatusCode_OK

        record = db.get_express_address(session.player_id)
        if record:
            rsp.name = record["name"]
            rsp.phone = record["phone"]
            rsp.address = record["address"]
            rsp.order_no = record["order_no"]
            for item_id, num in record["items"]:
                item = rsp.items.add()
                item.CopyFrom(item_mgr.base_item(item_id, num))

        session.send(MsgId.GetExpressAddressRsp, rsp, packet_id)  # 2571,2572
