from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PetRenameReq,
    PetRenameRsp,
    PackNotice,
    ItemDetail,
    StatusCode,
)

import utils.db as db
from utils import pet_state


@packet_handler(MsgId.PetRenameReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PetRenameReq()
        req.ParseFromString(data)

        rsp = PetRenameRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.pet_instance_id = req.pet_instance_id
        rsp.name = req.name
        pet_b = (
            db.get_item_detail(session.player_id, None, req.pet_instance_id)
            if req.pet_instance_id
            else None
        )
        if not pet_b or isinstance(pet_b, (list, dict)):
            rsp.status = StatusCode.StatusCode_PET_NOT_FOUND
            session.send(MsgId.PetRenameRsp, rsp, packet_id)
            return
        detail = ItemDetail.FromString(pet_b)
        if detail.main_item.WhichOneof("item") != "pet":
            rsp.status = StatusCode.StatusCode_PET_NOT_FOUND
            session.send(MsgId.PetRenameRsp, rsp, packet_id)
            return
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        tmp = rsp1.items.add()
        tmp.CopyFrom(detail)
        tmp.main_item.pet.name = req.name
        db.set_item_detail(
            session.player_id,
            tmp.SerializeToString(),
            None,
            tmp.main_item.pet.instance_id,
        )
        session.send(MsgId.PackNotice, rsp1, 0)
        session.send(MsgId.PetRenameRsp, rsp, packet_id)
        pet_state.update_scene_pet(session, notify=True)
