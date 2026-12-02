from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    CharacterEquipPresetSwitchReq, CharacterEquipPresetSwitchRsp, Character,
    ItemDetail, StatusCode,
)
from utils import db, character_equipment


@packet_handler(MsgId.CharacterEquipPresetSwitchReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterEquipPresetSwitchReq.FromString(data)
        rsp = CharacterEquipPresetSwitchRsp(status=StatusCode.StatusCode_BAD_REQ)
        chars = db.get_characters(session.player_id, req.char_id)
        if chars:
            character = Character.FromString(chars[0])
            preset = next((p for p in character.equipment_presets
                           if p.preset_index == req.preset_index), None)
            if preset is not None:
                update = character_equipment.update_preset(session, character, preset, activate=True)
                rsp.status = update.status
                if update.status == StatusCode.StatusCode_OK:
                    rsp.preset_index = req.preset_index
                    # 切换响应也返回未变化的现用装备。
                    ids = set().union(*character_equipment.preset_instances(preset).values())
                    current = db.get_instance_items(session.player_id, ids)
                    rsp.items.extend(ItemDetail.FromString(blob) for blob in current.values())
                    for item in update.items:
                        equipment = getattr(item.main_item, item.main_item.WhichOneof("item"))
                        if equipment.instance_id not in ids:
                            rsp.items.add().CopyFrom(item)
                    if len(update.character) > 1:
                        session.send(MsgId.CharacterEquipUpdateRsp, update, 0)
        session.send(MsgId.CharacterEquipPresetSwitchRsp, rsp, packet_id)
