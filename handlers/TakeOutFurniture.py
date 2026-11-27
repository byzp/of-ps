from utils import item_mgr

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    TakeOutFurnitureReq,
    TakeOutFurnitureRsp,
    FurnitureDetailsInfo,
    SceneGardenFurnitureRemoveNotice,
    StatusCode,
)
import utils.db as db
from server import scene_data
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

        rsp = TakeOutFurnitureRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.furniture_id = req.furniture_id

        row = db.get_furniture(
            session.scene_id, session.channel_id, session.player_id, req.furniture_id
        )
        holding = session.scene_player.status
        if row:
            details = FurnitureDetailsInfo.FromString(row[-1])
        elif (
            holding.id == 7001 and holding.value1 == req.furniture_id and holding.value2
        ):
            # 拿起后的摆放记录已由7001移除，家具信息保留在手持状态中。
            details = FurnitureDetailsInfo(
                furniture_id=req.furniture_id, furniture_item_id=holding.value2
            )
        else:
            rsp.status = StatusCode.StatusCode_FURNITURE_NOT_EXIST
            session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)
            return

        if not req.is_put_in_package:
            # 客户端仍需要这个场景对象来进入手持状态，不能广播永久移除。
            session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)
            return

        db.del_furniture(
            session.scene_id, session.channel_id, session.player_id, req.furniture_id
        )
        furniture_state.untrack(
            session, session.scene_id, session.channel_id, req.furniture_id
        )

        # 归还家具道具(客户端勾选"放入背包")
        if req.is_put_in_package and details.furniture_item_id:

            item_mgr.grant_items(
                session.player_id, [(details.furniture_item_id, 1)], session=session
            )

        if holding.id == 7001 and holding.value1 == req.furniture_id:
            session.scene_player.ClearField("status")

        session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)

        # 场景广播移除
        notice = SceneGardenFurnitureRemoveNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.furniture_id = req.furniture_id
        notice.item_id = details.furniture_item_id
        for s in scene_data.get_session():
            if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
                s.send(MsgId.SceneGardenFurnitureRemoveNotice, notice, 0)
