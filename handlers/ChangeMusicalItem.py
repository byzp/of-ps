from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ChangeMusicalItemReq,
    ChangeMusicalItemRsp,
    ServerSceneSyncDataNotice,
    StatusCode,
    SceneActionType,
    FurnitureDetailsInfo,
    MusicalItemSource,
)

from server.scene_data import up_scene_action
from server import furniture_state
from utils.res_loader import res


@packet_handler(MsgId.ChangeMusicalItemReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeMusicalItemReq()
        req.ParseFromString(data)

        # Self 传物品ID；Furniture 传场景中的家具实例ID。
        musical_item_id = 0
        if req.musical_item_instance_id:
            if req.source == MusicalItemSource.MusicalItemSource_Self:
                musical_item_id = req.musical_item_instance_id
            elif req.source == MusicalItemSource.MusicalItemSource_Furniture:
                for row in furniture_state.placed_furnitures(session):
                    if row[3] == req.musical_item_instance_id:
                        furniture = FurnitureDetailsInfo.FromString(row[4])
                        musical_item_id = furniture.furniture_item_id
                        break
            _musica = {
                m["i_d"]
                for m in res.get("HomeItem", {}).get("musica_item", {}).get("datas", [])
            }
            if musical_item_id and _musica and musical_item_id not in _musica:
                musical_item_id = 0

        rsp = ChangeMusicalItemRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.source = req.source
        rsp.musical_item_instance_id = req.musical_item_instance_id
        rsp.musical_item_id = musical_item_id
        session.send(MsgId.ChangeMusicalItemRsp, rsp, packet_id)  # 2671,2672

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        data_entry = notice.data.add()
        data_entry.player_id = session.player_id
        server_data_entry = data_entry.server_data.add()
        server_data_entry.action_type = (
            SceneActionType.SceneActionType_UPDATE_MUSICAL_ITEM
        )
        session.scene_player.musical_item_id = musical_item_id
        session.scene_player.musical_item_instance_id = req.musical_item_instance_id
        session.scene_player.musical_item_source = req.source
        session.scene_player.ClearField("playing_music_note")
        server_data_entry.player.CopyFrom(session.scene_player)
        up_scene_action(session.scene_id, session.channel_id, notice)
