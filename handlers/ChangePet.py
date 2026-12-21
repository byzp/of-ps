from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import ChangePetReq, ChangePetRsp, StatusCode, ItemDetail

import utils.db as db
from utils import pet_state, player_effects


@packet_handler(MsgId.ChangePetReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangePetReq()
        req.ParseFromString(data)

        rsp = ChangePetRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.pet_instance_id = req.pet_instance_id
        if req.pet_instance_id:
            blob = db.get_item_detail(session.player_id, None, req.pet_instance_id)
            if not blob or ItemDetail.FromString(blob).main_item.WhichOneof("item") != "pet":
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.ChangePetRsp, rsp, packet_id)
                return
        db.set_players_info(session.player_id, "pet_instance_id", req.pet_instance_id)

        session.send(MsgId.ChangePetRsp, rsp, packet_id)
        pet_state.update_scene_pet(session, notify=True)
        player_effects.refresh_player(session.player_id, session)
