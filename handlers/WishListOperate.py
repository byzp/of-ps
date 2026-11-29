from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import WishListOperateReq, WishListOperateRsp
from utils import wish_list


@packet_handler(MsgId.WishListOperateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = WishListOperateReq()
        req.ParseFromString(data)
        pool_id = wish_list.find_pool_id(req.shop_id, req.grid_id)
        rsp = WishListOperateRsp(
            operate_type=req.operate_type, shop_id=req.shop_id, grid_id=req.grid_id,
            pool_id=pool_id, status=wish_list.operate(session.player_id, req, pool_id),
        )
        session.send(MsgId.WishListOperateRsp, rsp, packet_id)
