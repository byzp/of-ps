from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    TakeOutFurnitureReq,
    TakeOutFurnitureRsp,
    PackNotice,
    StatusCode,
)
from server import furniture_state

"""
# 收回家具 1697 1698
# is_put_in_package=True 时归还背包；False 只确认拿起，随后由7001交互移动。
# 广播 SceneGardenFurnitureRemoveNotice 给同场景频道玩家
"""


@packet_handler(MsgId.TakeOutFurnitureReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = TakeOutFurnitureReq()
        req.ParseFromString(data)
        with furniture_state.furniture_lock(session):
            self._take_out(session, req, packet_id)

    def _take_out(self, session, req, packet_id):
        rsp = TakeOutFurnitureRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.furniture_id = req.furniture_id

        details = furniture_state.get_details(session, req.furniture_id)
        if details is None:
            rsp.status = StatusCode.StatusCode_FURNITURE_NOT_EXIST
            session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)
            return

        if not req.is_put_in_package:
            # 客户端仍需要这个场景对象来进入手持状态，不能广播永久移除。
            session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)
            return

        pack = PackNotice(status=StatusCode.StatusCode_OK)
        furniture_state.return_to_inventory(session, details, pack)
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)
        session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)
        furniture_state.notify_removed(session, details)
