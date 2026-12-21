"""跟随宠物的场景快照和同步。"""

from proto.net_pb2 import ItemDetail, SceneActionType, ServerSceneSyncDataNotice, StatusCode
from server import scene_data
from utils import db


def update_scene_pet(session, notify=False):
    """从库存恢复跟随宠物；变化时同步同频道玩家和跨服目录。"""
    equipped = db.get_players_info(session.player_id, "pet_instance_id")[0]
    blob = db.get_item_detail(session.player_id, None, equipped) if equipped else None
    item_id, name = 0, ""
    if blob:
        detail = ItemDetail.FromString(blob)
        if detail.main_item.WhichOneof("item") == "pet":
            item_id, name = detail.main_item.pet.item_id, detail.main_item.pet.name
    with scene_data.scene_lock(session):
        player = session.scene_player
        changed = (player.pet_item_id, player.pet_name) != (item_id, name)
        player.pet_item_id, player.pet_name = item_id, name
        if notify and changed:
            notice = ServerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
            event = notice.data.add(player_id=session.player_id).server_data.add(
                action_type=SceneActionType.SceneActionType_UPDATA_PET
            )
            event.player.CopyFrom(player)
            scene_data.up_scene_action(session.scene_id, session.channel_id, notice, source=session)
    if notify and changed:
        from network.remote_link import sync_player
        sync_player(session)
    return changed
