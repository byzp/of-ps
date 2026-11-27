from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    OutfitPresetUpdateReq,
    OutfitPresetUpdateRsp,
    StatusCode,
    Character,
    ServerSceneSyncDataNotice,
    SceneActionType,
)

import utils.db as db
import utils.pb_create as pb_create
from server.scene_data import up_scene_action
from utils import achieve_track


@packet_handler(MsgId.OutfitPresetUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutfitPresetUpdateReq()
        req.ParseFromString(data)

        rsp = OutfitPresetUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.char_id = req.char_id
        rsp.preset.CopyFrom(req.preset)
        # 成就: 更换时装127(方案含任意外观槽位即计);
        # 雨伞144 无独立上报通道不计数

        preset = req.preset
        if preset.clothes or preset.hat or preset.hair or preset.ornament:
            achieve_track.report(session, "wear_outfit")
        session.send(MsgId.OutfitPresetUpdateRsp, rsp, packet_id)
        # 更新角色数据
        chars = db.get_characters(session.player_id, req.char_id)
        if not chars:
            return
        chr = Character()
        chr.ParseFromString(chars[0])
        target = next(
            (p for p in chr.outfit_presets if p.preset_index == req.preset.preset_index),
            None,
        )
        if target is None:
            target = chr.outfit_presets.add()
        target.CopyFrom(req.preset)
        db.set_character(session.player_id, req.char_id, chr.SerializeToString())

        # 广播场景数据
        if req.char_id in db.get_players_info(session.player_id, "team")[0]:
            pb_create.make_ScenePlayer(session)
            sy = ServerSceneSyncDataNotice()
            sy.status = StatusCode.StatusCode_OK
            data = sy.data.add()
            data.player_id = session.player_id
            tmp = data.server_data.add()
            tmp.action_type = SceneActionType.SceneActionType_UPDATE_FASHION
            tmp.player.CopyFrom(session.scene_player)
            up_scene_action(session.scene_id, session.channel_id, sy)
