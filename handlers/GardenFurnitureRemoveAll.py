from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GardenFurnitureRemoveAllReq,
    GardenFurnitureRemoveAllRsp,
    GardenFurnitureBatchUpdateNotice,
    FurnitureDetailsInfo,
    PackNotice,
    StatusCode,
)
import utils.db as db
from server.scene_data import broadcast_scene
from server import furniture_state

"""
# 移除花园内全部家具 2611 2612 -> 2614
"""


@packet_handler(MsgId.GardenFurnitureRemoveAllReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GardenFurnitureRemoveAllReq()
        req.ParseFromString(data)
        with furniture_state.furniture_lock(session):
            self._remove_all(session, packet_id)

    def _remove_all(self, session, packet_id):
        rsp = GardenFurnitureRemoveAllRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 摆放过的家具都已扣库存；连同拿起但尚未放回的家具一起归还。
        details = {
            row[3]: FurnitureDetailsInfo.FromString(row[-1])
            for row in db.get_furniture(session.scene_id, session.channel_id)
            if row[2] == session.player_id
        }
        for (scene_id, channel_id, furniture_id), item_id in getattr(
            session, "temp_furnitures", {}
        ).items():
            if (scene_id, channel_id) == (session.scene_id, session.channel_id):
                details.setdefault(furniture_id, FurnitureDetailsInfo(
                    furniture_id=furniture_id, furniture_item_id=item_id,
                ))
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        for furniture in details.values():
            furniture_state.return_to_inventory(session, furniture, pack)
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)

        session.send(MsgId.GardenFurnitureRemoveAllRsp, rsp, packet_id)  # 2611,2612

        # 通知同场景频道玩家: 家具已清空
        notice = GardenFurnitureBatchUpdateNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.player_id = session.player_id
        notice.furniture_point_num = 0
        broadcast_scene(
            session.scene_id, session.channel_id, MsgId.GardenFurnitureBatchUpdateNotice, notice, source=session
        )
