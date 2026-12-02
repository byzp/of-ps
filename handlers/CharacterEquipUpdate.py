from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    CharacterEquipUpdateReq, CharacterEquipUpdateRsp, Character, StatusCode,
)
from utils import db, character_equipment


@packet_handler(MsgId.CharacterEquipUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterEquipUpdateReq.FromString(data)
        chars = db.get_characters(session.player_id, req.char_id)
        if not chars:
            rsp = CharacterEquipUpdateRsp(status=StatusCode.StatusCode_BAD_REQ)
        else:
            rsp = character_equipment.update_preset(
                session, Character.FromString(chars[0]), req.equipment_preset,
            )
        session.send(MsgId.CharacterEquipUpdateRsp, rsp, packet_id)
