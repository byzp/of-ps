from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    TakeOutHandingFurnitureReq,
    TakeOutHandingFurnitureRsp,
    PackNotice,
    StatusCode,
)
from server import furniture_state


@packet_handler(MsgId.TakeOutHandingFurnitureReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = TakeOutHandingFurnitureReq()
        req.ParseFromString(data)
        with furniture_state.furniture_lock(session):
            self._take_out(session, req, packet_id)

    def _take_out(self, session, req, packet_id):
        rsp = TakeOutHandingFurnitureRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.furniture_id = req.furniture_id

        details = furniture_state.get_details(session, req.furniture_id)
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        if details is not None:
            furniture_state.return_to_inventory(session, details, pack)
        else:
            holding = session.scene_player.status
            if holding.id != 7001 or holding.value1 != req.furniture_id:
                rsp.status = StatusCode.StatusCode_FURNITURE_NOT_EXIST
            else:
                # 从背包拿出但尚未摆放的家具没有扣库存，只结束手持状态。
                session.scene_player.ClearField("status")
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)
        session.send(MsgId.TakeOutHandingFurnitureRsp, rsp, packet_id)
        if details is not None:
            furniture_state.notify_removed(session, details)
