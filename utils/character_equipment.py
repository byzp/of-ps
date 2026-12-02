"""装备方案校验、实例穿戴关系及场景同步。"""

from network.msg_id import MsgId
from proto.net_pb2 import (
    Character, CharacterEquipUpdateRsp, EquipmentPreset, ItemDetail,
    SceneActionType, ServerSceneSyncDataNotice, StatusCode,
)
from server.scene_data import up_scene_action
from utils import achieve_track, db
from utils.pb_create import make_SceneTeam


def preset_instances(preset):
    return {
        "weapon": {preset.weapon} - {0},
        "armor": {a.armor_id for a in preset.armors} - {0},
        "poster": {p.poster_id for p in preset.posters} - {0},
    }


def clear_reference(character, kind, instance_id):
    """清空实例引用，保留槽位及索引供客户端再次装备。"""
    changed = False
    for preset in character.equipment_presets:
        if kind == "weapon":
            if preset.weapon == instance_id:
                preset.weapon = 0
                changed = True
        else:
            field = f"{kind}_id"
            for slot in getattr(preset, f"{kind}s"):
                if getattr(slot, field) == instance_id:
                    setattr(slot, field, 0)
                    changed = True
    return changed


def _validated_preset(player_id, source):
    if source.preset_index not in (0, 1, 2):
        return None, {}
    preset = EquipmentPreset()
    preset.CopyFrom(source)
    slots = [p.poster_index for p in preset.posters]
    if len(set(slots)) != len(slots) or any(index not in (0, 1, 2) for index in slots):
        return None, {}
    posters = {p.poster_index: p.poster_id for p in preset.posters}
    del preset.posters[:]
    for index in range(3):
        preset.posters.add(poster_index=index, poster_id=posters.get(index, 0))
    instances = preset_instances(preset)
    ids = set().union(*instances.values())
    blobs = db.get_instance_items(player_id, ids)
    if ids - blobs.keys():
        return None, {}
    items = {iid: ItemDetail.FromString(blob) for iid, blob in blobs.items()}
    for kind, values in instances.items():
        if any(items[iid].main_item.WhichOneof("item") != kind for iid in values):
            return None, {}
    # 同一角色内按映像种类判重，不同角色可使用同名的不同实例。
    names = [items[p.poster_id].main_item.poster.poster_id
             for p in preset.posters if p.poster_id]
    if len(names) != len(set(names)):
        return None, {}
    return preset, items


def update_preset(session, character, source, *, activate=False):
    """完整校验后应用方案；失败不修改存档，成功返回装备更新响应。"""
    rsp = CharacterEquipUpdateRsp(status=StatusCode.StatusCode_BAD_REQ)
    preset, items = _validated_preset(session.player_id, source)
    if preset is None:
        return rsp
    target = next((p for p in character.equipment_presets
                   if p.preset_index == preset.preset_index), None)
    if not activate and preset.preset_index != character.in_use_equipment_preset_index:
        if target is None:
            target = character.equipment_presets.add(preset_index=preset.preset_index)
        target.CopyFrom(preset)
        db.set_character(session.player_id, character.character_id, character.SerializeToString())
        rsp.status = StatusCode.StatusCode_OK
        rsp.character.add().CopyFrom(character)
        return rsp

    old = next((p for p in character.equipment_presets
                if p.preset_index == character.in_use_equipment_preset_index), EquipmentPreset())
    previous, current = preset_instances(old), preset_instances(preset)
    old_ids = set().union(*previous.values()) - items.keys()
    items.update({iid: ItemDetail.FromString(blob)
                  for iid, blob in db.get_instance_items(session.player_id, old_ids).items()})
    characters = {character.character_id: character}
    changed_items = {}
    events = []
    for kind in ("weapon", "armor", "poster"):
        for iid in previous[kind] - current[kind]:
            # 旧实例已被消耗/删除时仍允许更换该槽位。
            item = items.get(iid)
            if item is None or item.main_item.WhichOneof("item") != kind:
                continue
            equipment = getattr(item.main_item, kind)
            if equipment.wearer_id == character.character_id:
                equipment.wearer_id = 0
                changed_items[iid] = item
        for iid in current[kind]:
            item = items[iid]
            equipment = getattr(item.main_item, kind)
            wearer = equipment.wearer_id
            if wearer and wearer != character.character_id:
                other = characters.get(wearer)
                if other is None:
                    blobs = db.get_characters(session.player_id, wearer)
                    other = Character.FromString(blobs[0]) if blobs else None
                if other is not None:
                    clear_reference(other, kind, iid)
                    characters[wearer] = other
            if wearer != character.character_id or iid not in previous[kind]:
                equipment.wearer_id = character.character_id
                changed_items[iid] = item
        if current[kind] - previous[kind]:
            events.append(f"wear_{kind}")
    if target is None:
        target = character.equipment_presets.add(preset_index=preset.preset_index)
    target.CopyFrom(preset)
    if activate:
        character.in_use_equipment_preset_index = preset.preset_index
    for iid, item in changed_items.items():
        db.set_item_detail(session.player_id, item.SerializeToString(), None, iid)
        rsp.items.add().CopyFrom(item)
        for index, (stored_id, _) in enumerate(session.temp_pack):
            if stored_id == iid:
                temp_item = ItemDetail()
                temp_item.CopyFrom(item)
                temp_item.pack_type = ItemDetail.PackType.PackType_TempPack
                temp_item.main_item.temp_pack_index = index + 1
                session.temp_pack[index] = (iid, temp_item.SerializeToString())
    for changed in characters.values():
        db.set_character(session.player_id, changed.character_id, changed.SerializeToString())
        rsp.character.add().CopyFrom(changed)
    rsp.status = StatusCode.StatusCode_OK
    with achieve_track.batch(session):
        for event in events:
            achieve_track.report(session, event)
    sync_scene(session, characters.keys())
    return rsp


def sync_scene(session, character_ids):
    team = db.get_players_info(session.player_id, "team")[0]
    if not set(character_ids).intersection(team):
        return
    updated = make_SceneTeam(session.player_id, team)
    for field in ("char1", "char2", "char3"):
        target = getattr(session.scene_player.team, field)
        if target.char_id in character_ids:
            source = getattr(updated, field)
            target.weapon_id = source.weapon_id
            target.weapon_star = source.weapon_star
            target.armors.clear()
            target.armors.extend(source.armors)
            target.posters.clear()
            target.posters.extend(source.posters)
    notice = ServerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
    sync = notice.data.add(player_id=session.player_id).server_data.add()
    sync.action_type = SceneActionType.SceneActionType_UPDATE_EQUIP
    sync.player.CopyFrom(session.scene_player)
    up_scene_action(session.scene_id, session.channel_id, notice)
