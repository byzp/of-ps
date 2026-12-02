from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GetAllCharacterEquipReq,
    GetAllCharacterEquipRsp,
    StatusCode,
    ItemDetail,
)
import utils.db as db


@packet_handler(MsgId.GetAllCharacterEquipReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetAllCharacterEquipReq()
        req.ParseFromString(data)

        rsp = GetAllCharacterEquipRsp()
        rsp.status = StatusCode.StatusCode_OK

        items_data = db.get_item_detail(session.player_id, table="items_s")
        if items_data:
            for item_blob in items_data:
                item = ItemDetail()
                item.ParseFromString(item_blob)
                kind = item.main_item.WhichOneof("item")
                if kind not in ("weapon", "armor", "poster"):
                    continue
                wearer = getattr(item.main_item, kind).wearer_id
                # 场景同步只有装备型号/星级，仍需下发队伍成员的完整实例。
                if wearer:
                    rsp.items.add().CopyFrom(item)

        session.send(
            MsgId.GetAllCharacterEquipRsp, rsp, packet_id
        )  # 打开探索员界面响应全部装备
