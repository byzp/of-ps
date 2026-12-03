#!/usr/bin/env python3
"""Restore persistent account data from USER0 pcapng captures or raw ZIPs.

The capture format uses a USER0 pcapng interface. Each enhanced packet block
contains one game packet, with the direction encoded by the interface id.
"""

from __future__ import annotations

import argparse
import heapq
import json
import pickle
import re
import sqlite3
import struct
import sys
import tempfile
import zipfile
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from cramjam import snappy

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import Config
from network.packet_factory import id_to_name
from proto import net_pb2
import utils.db as db

RAW_NAME = re.compile(r"^(\d+)_s(\d+)_(c2s|s2c)_(\d+)_([^/]+)\.bin$")
MAX_CHAT = 50
_ITEM_TAGS = None
_EQUIPMENT_CONFIG = {}
OUTFIT_SLOTS = (
    "hat", "hair", "clothes", "ornament", "pend_top", "pend_chest",
    "pend_pelvis", "pend_up_face", "pend_down_face", "pend_left_hand",
    "pend_right_hand", "pend_left_foot", "pend_right_foot",
)
PROFILE_ITEMS = (
    "head", "team_leader_badge", "phone_background", "phone_case",
    "avatar_frame", "pendant",
)
INSTANCE_TAGS = frozenset((
    net_pb2.EBagItemTag_Weapon, net_pb2.EBagItemTag_Armor,
    net_pb2.EBagItemTag_Poster, net_pb2.EBagItemTag_Pet,
    net_pb2.EBagItemTag_TreasureMap,
))
IDENTITY_MESSAGES = frozenset(
    (
        "PlayerMainDataRsp",
        "OtherPlayerInfoRsp",
        "FriendRsp",
        "SceneDataNotice",
    )
)
RESTORE_MESSAGES = IDENTITY_MESSAGES | frozenset(
    (
        "PackNotice",
        "GetMailsRsp",
        "GetLifeInfoRsp",
        "GetAchieveOneGroupRsp",
        "WorldLevelAchieveListRsp",
        "SceneGardenFurnitureUpdateNotice",
        "SceneGardenFurnitureRemoveNotice",
        "ChatMsgRecordInitNotice",
        "ChangeSceneChannelRsp",
        "ChangeChatChannelRsp",
        "GardenPlaceCharacterNotice",
        "PlayerLoginRsp",
        "QuestNotice",
        "AchieveNotice",
        "ChatMsgNotice",
        "GardenFurnitureBatchUpdateNotice",
        "BlessTreeNotice",
        "SupplyBoxInfoRsp",
        "PlayerBuffNotice",
        "ServerSceneSyncDataNotice",
    )
)
IDENTITY_IDS = frozenset(
    mid for mid, name in id_to_name.items() if name in IDENTITY_MESSAGES
)
RESTORE_IDS = frozenset(
    mid for mid, name in id_to_name.items() if name in RESTORE_MESSAGES
)


def _item_tag(item_id):
    global _ITEM_TAGS
    if _ITEM_TAGS is None:
        data = json.loads(
            (ROOT / "resources" / "data" / "Item.json").read_text(encoding="utf-8")
        )
        _ITEM_TAGS = {
            int(row["i_d"]): int(row.get("new_bag_item_tag", 0))
            for row in data["item"]["datas"]
        }
    return _ITEM_TAGS.get(int(item_id), 0)


def _copy_message(message):
    result = message.__class__()
    result.CopyFrom(message)
    return result


def _field(message, name, default=0):
    return getattr(message, name, default)


def _set_latest(store, key, value, stamp):
    old = store.get(key)
    if old is None or stamp >= old[0]:
        store[key] = (stamp, value)


def _packet_body(payload, message_ids=None):
    if len(payload) < 2:
        raise ValueError("truncated game packet length")
    header_len = struct.unpack(">H", payload[:2])[0]
    end_header = 2 + header_len
    if end_header > len(payload):
        raise ValueError("truncated game packet header")
    head = net_pb2.PacketHead()
    head.ParseFromString(payload[2:end_header])
    if message_ids is not None and head.msg_id not in message_ids:
        return None
    end_body = end_header + head.body_len
    if end_body > len(payload):
        raise ValueError("truncated game packet body")
    body = payload[end_header:end_body]
    if head.flag:
        body = bytes(snappy.decompress_raw(body))
    return head, body


def _iter_pcap(path, message_ids=None):
    """Stream game packets, normalising interface timestamps to microseconds."""
    with Path(path).open("rb") as capture:
        endian = "<"
        interfaces = []
        offset = 0
        while header := capture.read(8):
            if len(header) != 8:
                raise ValueError(f"{path}:{offset}: truncated pcapng header")
            section = header[:4] == b"\x0a\x0d\x0d\x0a"
            magic = capture.read(4) if section else b""
            if section:
                if magic not in (b"\x4d\x3c\x2b\x1a", b"\x1a\x2b\x3c\x4d"):
                    raise ValueError(f"{path}:{offset}: invalid pcapng byte order")
                endian = "<" if magic == b"\x4d\x3c\x2b\x1a" else ">"
                interfaces = []
            block_type, block_len = struct.unpack(endian + "II", header)
            if block_len < (28 if section else 12) or block_len % 4:
                raise ValueError(f"{path}:{offset}: invalid pcapng block length")
            block = magic + capture.read(block_len - 8 - len(magic))
            if len(block) != block_len - 8 or struct.unpack(endian + "I", block[-4:])[0] != block_len:
                raise ValueError(f"{path}:{offset}: truncated or damaged pcapng block")
            if block_type == 1:
                if block_len < 20:
                    raise ValueError(f"{path}:{offset}: truncated interface block")
                link_type = struct.unpack_from(endian + "H", block)[0]
                ticks = 1_000_000
                direction = len(interfaces)
                pos = 8
                while pos + 4 <= len(block) - 4:
                    code, size = struct.unpack_from(endian + "HH", block, pos)
                    pos += 4
                    if not code:
                        break
                    value = block[pos:pos + size]
                    if len(value) != size or pos + size > len(block) - 4:
                        raise ValueError(f"{path}:{offset}: truncated interface option")
                    if code == 9 and size == 1:
                        resolution = value[0]
                        ticks = 2 ** (resolution & 127) if resolution & 128 else 10 ** resolution
                    elif code == 2 and value in (b"client-to-server", b"server-to-client"):
                        direction = int(value == b"server-to-client")
                    pos += (size + 3) & ~3
                interfaces.append((link_type, ticks, direction))
            elif block_type == 6:
                if block_len < 32:
                    raise ValueError(f"{path}:{offset}: truncated packet block")
                interface_id, ts_high, ts_low, cap_len, _ = struct.unpack_from(endian + "IIIII", block)
                if interface_id >= len(interfaces) or 20 + cap_len > len(block) - 4:
                    raise ValueError(f"{path}:{offset}: invalid packet interface or length")
                link_type, ticks, direction = interfaces[interface_id]
                if link_type != 147:
                    raise ValueError(f"{path}:{offset}: expected USER0 game packets, got link type {link_type}")
                parsed = _packet_body(block[20:20 + cap_len], message_ids)
                if parsed is not None:
                    head, body = parsed
                    stamp = (((ts_high << 32) | ts_low) * 1_000_000) // ticks
                    yield direction, stamp, head.msg_id, body
            offset += block_len


def _iter_zip(path):
    with zipfile.ZipFile(path) as archive:
        names = []
        for name in archive.namelist():
            if not name.startswith("raw/") or not name.endswith(".bin"):
                continue
            match = RAW_NAME.match(name[4:])
            if match is None or match.group(3) != "s2c":
                continue
            names.append(
                (int(match.group(1)), name, int(match.group(4)), match.group(5))
            )
        names.sort()
        # ZIPs are owner snapshots. Import priority, rather than timestamps
        # from different capture formats, determines precedence over PCAP.
        stamp = 1
        for sequence, name, msg_id, _ in names:
            yield 1, stamp + sequence, msg_id, archive.read(name)


def _message(msg_id, body):
    name = id_to_name.get(msg_id)
    cls = getattr(net_pb2, name, None) if name else None
    if cls is None:
        return name, None
    return name, cls.FromString(body)


def _main_player_ids(stream):
    """Return account IDs represented by PlayerMainDataRsp packets."""
    result = set()
    for _, _, msg_id, body in stream:
        name, message = _message(msg_id, body)
        if name == "PlayerMainDataRsp" and message is not None:
            result.add(int(message.player_id))
    return result


def _base_item_detail(base_item, tag):
    detail = net_pb2.ItemDetail()
    detail.main_item.item_id = base_item.item_id
    detail.main_item.item_tag = tag
    detail.main_item.base_item.CopyFrom(base_item)
    return detail


def _item_key(detail):
    main = detail.main_item
    which = main.WhichOneof("item")
    if which in ("weapon", "armor", "poster"):
        instance_id = getattr(getattr(main, which), "instance_id", 0)
        if instance_id:
            return "instance", int(instance_id)
    if which == "pet":
        instance_id = getattr(main.pet, "instance_id", 0)
        if instance_id:
            return "instance", int(instance_id)
    if main.item_id:
        return "stack", int(main.item_id)
    return None


def _normalise_outfits(character):
    by_index = {int(p.preset_index): p for p in character.outfit_presets}
    source = next((p for p in by_index.values() if p.ByteSize()), None)
    if source is None:
        source = net_pb2.OutfitPreset()
    result = []
    for index in range(3):
        preset = by_index.get(index)
        if preset is None:
            preset = _copy_message(source)
        preset.preset_index = index
        result.append(preset)
    del character.outfit_presets[:]
    character.outfit_presets.extend(result)


def _scene_preset_to_outfit(scene_preset):
    preset = net_pb2.OutfitPreset()
    for name in OUTFIT_SLOTS:
        if hasattr(scene_preset, name):
            setattr(preset, name, getattr(scene_preset, name))
            dye_name = {"clothes": "cloth", "ornament": "orn"}.get(name, name) + "_dye_scheme"
            if hasattr(scene_preset, dye_name):
                setattr(preset, name + "_dye_scheme_index", getattr(scene_preset, dye_name).scheme_index)
    preset.outfit_hide_info.CopyFrom(scene_preset.hide_info)
    return preset


def _outfit_signature(preset):
    result = _copy_message(preset)
    result.ClearField("preset_index")
    return result.SerializeToString(deterministic=True)


def _dye_signature(scheme):
    result = _copy_message(scheme)
    result.ClearField("scheme_index")
    result.is_un_lock = True
    return result.SerializeToString(deterministic=True)


def _remember_outfit(character, preset):
    """Keep the latest three distinct observations in the client's slots."""
    presets = [preset]
    seen = {_outfit_signature(preset)}
    for previous in character.outfit_presets:
        if not any(getattr(previous, name) for name in OUTFIT_SLOTS):
            continue
        signature = _outfit_signature(previous)
        if signature not in seen:
            presets.append(_copy_message(previous))
            seen.add(signature)
        if len(presets) == 3:
            break
    del character.outfit_presets[:]
    for index, value in enumerate(presets):
        value.preset_index = index
        character.outfit_presets.add().CopyFrom(value)
    character.in_use_outfit_preset_index = 0
    _normalise_outfits(character)


def _equipment_config(kind):
    if kind not in _EQUIPMENT_CONFIG:
        data = json.loads((ROOT / f"resources/data/{kind.title()}.json").read_text(encoding="utf-8"))
        _EQUIPMENT_CONFIG[kind] = (
            {int(row["i_d"]): row for row in data[kind]["datas"]},
            {int(row["i_d"]): row for row in data[f"{kind}_property"]["datas"]},
        )
    return _EQUIPMENT_CONFIG[kind]


class CaptureRestore:
    def __init__(self):
        self.aliases = {}
        self.players = {}
        self.main_stamps = {}
        self.characters = {}
        self.items = {}
        self.observed_equipment = {}
        self.equipped = defaultdict(dict)
        self.scene_instances = {}
        self.mails = {}
        self.quests = defaultdict(dict)
        self.chapters = defaultdict(dict)
        self.achieves = {}
        self.world_levels = defaultdict(set)
        self.month_cards = {}
        self.bless_trees = {}
        self.buffs = {}
        self.life_base = defaultdict(dict)
        self.life_skills = defaultdict(dict)
        self.furnitures = {}
        self.garden_info = {}
        self.placements = {}
        self.chat = defaultdict(dict)
        self.friends = {}
        self.scene_state = {}
        self.current_scene = None
        self.current_chat_channel = None
        self.active_uid = None
        self.login_response = None
        self.stats = defaultdict(int)
        self.import_priority = 0

    def uid(self, source_id):
        source_id = int(source_id or 0)
        return int(self.aliases.get(source_id, source_id))

    def add_alias(self, source_id, label):
        if source_id and label:
            self.aliases[int(source_id)] = int(label)

    def add_player_brief(self, brief):
        source_id = int(brief.player_id)
        uid = self.uid(source_id)
        if not uid:
            return
        if uid in self.main_stamps:
            return
        self.players.setdefault(uid, {}).update(
            {
                "player_name": brief.nick_name,
                "level": int(brief.level),
                "head": int(brief.head),
                "last_login_time": int(brief.last_login_time),
                "sex": int(brief.sex),
                "phone_background": int(brief.phone_background),
                "sign": brief.sign,
                "guild_name": brief.guild_name,
                "team_leader_badge": int(brief.team_leader_badge),
                "character_id": int(brief.character_id),
                "create_time": int(brief.create_time),
                "garden_like_num": int(brief.garden_like_num),
                "account_type": int(brief.account_type),
                "birthday": brief.birthday,
                "hide_value": int(brief.hide_value),
                "avatar_frame": int(brief.avatar_frame),
                "phone_case": int(brief.phone_case),
            }
        )
        if brief.character_id and (uid, int(brief.character_id)) not in self.characters:
            self._merge_scene_character(uid, net_pb2.SceneCharacter(char_id=brief.character_id))
        for field in PROFILE_ITEMS:
            self._add_scene_item(uid, getattr(brief, field, 0), 0)

    def collect_identity(self, message):
        if getattr(message, "status", 0) not in (0, net_pb2.StatusCode_OK):
            return
        if isinstance(message, net_pb2.PlayerMainDataRsp):
            self.add_alias(message.player_id, message.player_label)
            self.active_uid = self.uid(message.player_id)
        elif isinstance(message, net_pb2.OtherPlayerInfoRsp):
            if message.HasField("other_info"):
                self.add_alias(
                    message.other_info.player_id, message.other_info.player_label
                )
        elif isinstance(message, net_pb2.FriendRsp):
            for wrapper in message.info:
                self.add_alias(wrapper.info.player_id, wrapper.info.player_label)
        elif isinstance(message, net_pb2.SceneDataNotice):
            data = message.data
            self.add_alias(data.channel_id, data.channel_label)

    def _merge_player_main(self, message, stamp):
        uid = self.uid(message.player_id)
        if not uid:
            return
        self.active_uid = uid
        old_stamp = self.main_stamps.get(uid, (0, -1))
        old_priority, old_value = (
            old_stamp if isinstance(old_stamp, tuple) else (0, old_stamp)
        )
        if self.import_priority < old_priority or (
            self.import_priority == old_priority and stamp < old_value
        ):
            return
        self.main_stamps[uid] = (self.import_priority, stamp)
        self.active_uid = uid
        self.players[uid] = {
            "player_name": message.player_name,
            "unlock_functions": list(message.unlock_functions),
            "level": int(message.level),
            "exp": int(message.exp),
            "head": int(message.head),
            "sign": message.sign,
            "phone_background": int(message.phone_background),
            "world_level": int(message.world_level),
            "create_time": int(message.create_time),
            "sex": int(message.sex),
            "birthday": message.birthday or "1992-02-25",
            "is_hide_birthday": int(message.is_hide_birthday),
            "hide_value": int(message.hide_value),
            "account_type": int(message.account_type),
            "avatar_frame": int(message.appearance.avatar_frame),
            "pendant": int(message.appearance.pendant),
            "pet_instance_id": int(message.pet_instance_id),
            "garden_like_num": int(message.garden_likes_num),
            "phone_case": int(message.phone_case),
            "team": (
                int(message.team.char1),
                int(message.team.char2),
                int(message.team.char3),
            ),
            "last_login_time": int(stamp // 1000),
            "dye_guarantee": int(message.total_guarantee_dye_num),
        }
        if self.login_response is not None:
            self.players[uid].update({
                "register_time": int(self.login_response.register_time),
                "region_name": self.login_response.region_name,
                "server_time_zone": int(self.login_response.server_time_zone),
            })
        self.month_cards[uid] = (
            int(message.month_card_over_due_time), int(message.month_card_reward_days)
        )
        self._merge_buffs(uid, message.player_buffs)
        for item in message.furniture_item_info:
            self._add_item(uid, _base_item_detail(item, _item_tag(item.item_id)), stamp)
        self.characters = {
            key: value for key, value in self.characters.items() if key[0] != uid
        }
        for character in message.characters:
            current = _copy_message(character)
            _normalise_outfits(current)
            self.characters[(uid, int(current.character_id))] = (stamp, current)
        self.quests[uid].clear()
        self.chapters[uid].clear()
        for quest in message.quest_detail.quests:
            self._merge_quest(uid, quest, stamp)
        for chapter in message.quest_detail.chapters:
            self.chapters[uid][int(chapter.chapter_id)] = (
                stamp,
                _copy_message(chapter),
            )

    def _add_item(self, uid, detail, stamp):
        key = _item_key(detail)
        if key is None:
            return
        detail = _copy_message(detail)
        detail.main_item.is_new = False
        _set_latest(self.items, (uid, key[0], key[1]), detail, (self.import_priority, stamp))

    def _add_scene_item(self, uid, item_id, stamp, count=1):
        """Construct a stack item observed only in another player's scene."""
        item_id = int(item_id or 0)
        uid = int(uid or 0)
        tag = _item_tag(item_id)
        if (not uid or not item_id or not tag or tag in INSTANCE_TAGS
                or tag == net_pb2.EBagItemTag_Card):
            return
        if (uid, "stack", item_id) in self.items:
            return
        detail = net_pb2.ItemDetail()
        detail.main_item.item_id = item_id
        detail.main_item.item_tag = tag
        if tag == 21:
            detail.main_item.outfit.outfit_id = item_id
            detail.main_item.outfit.dye_schemes.add().is_un_lock = True
        else:
            detail.main_item.base_item.item_id = item_id
            detail.main_item.base_item.num = count
        self._add_item(uid, detail, stamp)

    def _merge_scene_character(self, uid, scene_character, action_type=None, stamp=0):
        cid = int(scene_character.char_id)
        if not cid:
            return
        key = (uid, cid)
        existing = self.characters.get(key)
        if existing is not None and uid in self.main_stamps:
            # A scene only contains a projection of the active preset. Keep
            # the owner's complete character and dye scheme indices intact.
            character = existing[1]
        else:
            character = _copy_message(existing[1]) if existing else net_pb2.Character(
                character_id=cid, level=1, max_level=20
            )
            if scene_character.char_lv:
                character.level = int(scene_character.char_lv)
            if scene_character.char_break_lv:
                character.max_level = int(scene_character.char_break_lv)
            if scene_character.char_lv or action_type == net_pb2.SceneActionType_UPDATE_CHARACTER_STAR:
                character.star = int(scene_character.char_star)
            if scene_character.gather_weapon:
                character.gather_weapon = int(scene_character.gather_weapon)
            if scene_character.HasField("character_appearance"):
                character.character_appearance.CopyFrom(scene_character.character_appearance)
                for field in ("badge", "umbrella_id"):
                    self._add_scene_item(uid, getattr(scene_character.character_appearance, field), stamp)
            if not character.equipment_presets:
                for index in range(3):
                    character.equipment_presets.add(preset_index=index)
            if scene_character.HasField("outfit_preset"):
                scene_preset = scene_character.outfit_preset
                if any(getattr(scene_preset, name) for name in OUTFIT_SLOTS):
                    preset = _scene_preset_to_outfit(scene_preset)
                    self._merge_scene_dyes(uid, scene_preset, preset)
                    _remember_outfit(character, preset)
            _normalise_outfits(character)
            self.characters[key] = (0, character)
            self._merge_scene_equipment(uid, scene_character, action_type)
        for preset in character.outfit_presets:
            for name in OUTFIT_SLOTS:
                self._add_scene_item(uid, getattr(preset, name), stamp)

    def _merge_scene_dyes(self, uid, scene_preset, preset):
        for name in OUTFIT_SLOTS:
            dye_name = {"clothes": "cloth", "ornament": "orn"}.get(name, name) + "_dye_scheme"
            if not hasattr(scene_preset, dye_name):
                continue
            item_id = int(getattr(scene_preset, name))
            if not item_id:
                continue
            self._add_scene_item(uid, item_id, 0)
            stored = self.items.get((uid, "stack", item_id))
            if stored is None or stored[1].main_item.WhichOneof("item") != "outfit":
                continue
            if not scene_preset.HasField(dye_name):
                continue
            scheme = getattr(scene_preset, dye_name)
            schemes = stored[1].main_item.outfit.dye_schemes
            signature = _dye_signature(scheme)
            index = next((i for i, existing in enumerate(schemes)
                          if existing.is_un_lock and _dye_signature(existing) == signature), None)
            if index is None:
                index = int(scheme.scheme_index)
                if index < len(schemes) and schemes[index].is_un_lock:
                    index = next((i for i, existing in enumerate(schemes) if not existing.is_un_lock), len(schemes))
                while len(schemes) <= index:
                    schemes.add(scheme_index=len(schemes))
                schemes[index].CopyFrom(scheme)
                schemes[index].scheme_index = index
                schemes[index].is_un_lock = True
            setattr(preset, name + "_dye_scheme_index", index)

    def _merge_scene_equipment(self, uid, scene_character, action_type):
        cid = int(scene_character.char_id)
        current = self.equipped[(uid, cid)]
        full = action_type == net_pb2.SceneActionType_UPDATE_EQUIP or (
            scene_character.char_lv and action_type in (
                None, net_pb2.SceneActionType_ENTER, net_pb2.SceneActionType_UPDATE_TEAM,
            )
        )
        if scene_character.weapon_id or full:
            current["weapon"] = int(scene_character.weapon_id)
        if scene_character.inscription_id or full:
            current["inscription"] = (int(scene_character.inscription_id), int(scene_character.inscription_lv))
        for kind in ("armor", "poster"):
            values = getattr(scene_character, kind + "s")
            if values or full:
                current[kind] = tuple(int(getattr(value, kind + "_id")) for value in values)
            for value in values:
                item_id = int(getattr(value, kind + "_id"))
                if item_id:
                    self.observed_equipment[(uid, cid, kind, item_id)] = int(getattr(value, kind + "_star"))
        if scene_character.weapon_id:
            self.observed_equipment[(uid, cid, "weapon", int(scene_character.weapon_id))] = int(scene_character.weapon_star)

    def _merge_scene_player(self, owner_uid, player, stamp=0, action_type=None):
        uid = self.uid(player.player_id)
        if not uid:
            return
        brief = self.players.setdefault(uid, {"player_name": player.player_name})
        if player.player_name:
            brief["player_name"] = player.player_name
        for name in ("avatar_frame", "phone_case", "musical_item_id", "vehicle_item_id"):
            self._add_scene_item(uid, getattr(player, name), stamp)
        full_team = action_type in (None, net_pb2.SceneActionType_ENTER, net_pb2.SceneActionType_UPDATE_TEAM)
        if uid not in self.main_stamps and action_type in (None, net_pb2.SceneActionType_ENTER):
            if stamp:
                brief["last_login_time"] = stamp // 1000
            brief["avatar_frame"] = int(player.avatar_frame)
            brief["phone_case"] = int(player.phone_case)
        if (uid not in self.main_stamps and (full_team or not brief.get("team"))
                and player.team.char1.char_id):
            brief["character_id"] = int(player.team.char1.char_id)
            brief["team"] = tuple(
                int(getattr(player.team, name).char_id)
                for name in ("char1", "char2", "char3")
            )
        for field_name in ("char1", "char2", "char3"):
            scene_char = getattr(player.team, field_name)
            if scene_char.char_id:
                self._merge_scene_character(uid, scene_char, action_type, stamp)
        if action_type == net_pb2.SceneActionType_UPDATE_PHONE_CASE and uid not in self.main_stamps:
            brief["phone_case"] = int(player.phone_case)

    def _scene_key(self, data):
        source_channel = int(data.channel_id)
        channel_label = int(data.channel_label)
        channel_uid = channel_label or self.uid(source_channel)
        if not channel_uid:
            channel_uid = source_channel
        return int(data.scene_id), int(channel_uid), channel_label

    def _merge_placed_character(self, uid, placed, stamp=0):
        self.players.setdefault(uid, {})
        scene_character = net_pb2.SceneCharacter(char_id=placed.character_id)
        if placed.HasField("outfit_preset"):
            scene_character.outfit_preset.CopyFrom(placed.outfit_preset)
        self._merge_scene_character(uid, scene_character, stamp=stamp)

    def _merge_scene(self, message, stamp):
        data = message.data
        scene_id, channel_uid, channel_label = self._scene_key(data)
        key = (scene_id, channel_uid)
        self.current_scene = key
        old = self.scene_state.get(key)
        if old is not None and (
            self.import_priority < old.get("priority", 0)
            or (self.import_priority == old.get("priority", 0) and stamp < old["stamp"])
        ):
            return
        garden_owner = bool(channel_uid) and scene_id == 9999 and (
            channel_uid > 1000000 or channel_uid in self.players
            or data.scene_garden_data.garden_furniture_info_map or data.placed_characters
        )
        if garden_owner:
            self.players.setdefault(channel_uid, {})
        state = {
            "stamp": stamp,
            "priority": self.import_priority,
            "furniture": {},
            "players": {},
            "placements": {},
        }
        for (
            furniture_id,
            info,
        ) in data.scene_garden_data.garden_furniture_info_map.items():
            state["furniture"][int(furniture_id)] = _copy_message(info)
            self._add_scene_item(channel_uid, info.furniture_item_id, stamp)
        for player in data.players:
            uid = self.uid(player.player_id)
            if uid:
                clone = _copy_message(player)
                clone.player_id = uid
                state["players"][uid] = clone
                self._merge_scene_player(channel_uid, player, stamp)
        for placed in data.placed_characters:
            self._merge_placed_character(channel_uid, placed, stamp)
            state["placements"][f"{int(placed.furniture_id)}:{int(placed.seat_id)}"] = (
                int(placed.character_id)
            )
        self.scene_state[key] = state
        if garden_owner:
            self.garden_info[channel_uid] = (
                int(data.scene_garden_data.likes_num),
                int(data.scene_garden_data.access_player_num),
                len(state["furniture"]),
            )
            self.placements[channel_uid] = dict(state["placements"])

    def _scene_update(self, message, stamp, remove=False):
        if self.current_scene is None:
            return
        state = self.scene_state.get(self.current_scene)
        if state is None:
            return
        if self.import_priority < state.get("priority", 0) or (
            self.import_priority == state.get("priority", 0) and stamp < state["stamp"]
        ):
            return
        if remove:
            state["furniture"].pop(int(message.furniture_id), None)
            state["placements"] = {
                key: value
                for key, value in state["placements"].items()
                if int(key.split(":", 1)[0]) != -int(message.furniture_id)
            }
        else:
            state["furniture"][int(message.furniture_info.furniture_id)] = (
                _copy_message(message.furniture_info)
            )
            if self.current_scene[1] in self.players:
                self._add_scene_item(
                    self.current_scene[1], message.furniture_info.furniture_item_id, stamp
                )
        state["stamp"] = stamp
        if self.current_scene[0] == 9999 and self.current_scene[1] in self.players:
            self.placements[self.current_scene[1]] = dict(state["placements"])
            self.garden_info[self.current_scene[1]] = (
                self.garden_info.get(self.current_scene[1], (0, 0, 0))[0],
                self.garden_info.get(self.current_scene[1], (0, 0, 0))[1],
                len(state["furniture"]),
            )

    def _merge_chat(self, message):
        chat_type = int(message.type)
        if chat_type not in (0, 1):
            return
        if chat_type == 0:
            if self.current_scene is None:
                return
            scope = self.current_scene
        else:
            if self.current_chat_channel is None:
                return
            scope = (0, self.current_chat_channel)
        entries = [message.msg] if isinstance(message, net_pb2.ChatMsgNotice) else message.msg
        for item in entries:
            value = {
                "player_id": self.uid(item.player_id),
                "head": int(item.head),
                "badge": int(item.badge),
                "name": item.name,
                "text": item.text,
                "expression": int(item.expression),
                "send_time": int(item.send_time),
                "avatar_frame": int(item.avatar_frame),
            }
            signature = (
                value["player_id"],
                value["send_time"],
                value["text"],
                value["expression"],
            )
            self.chat[(chat_type, *scope)][signature] = value
        # Captures can contain days of live chat; retain only the server's
        # history window in each scene or chatroom while reading them.
        messages = self.chat[(chat_type, *scope)]
        if len(messages) > max(MAX_CHAT, Config.CHAT_HISTORY_MAX):
            newest = sorted(messages, key=lambda key: messages[key]["send_time"])
            for signature in newest[:-max(MAX_CHAT, Config.CHAT_HISTORY_MAX)]:
                del messages[signature]

    def _merge_quest(self, uid, quest, stamp):
        if quest.quest_id:
            self.quests[uid][int(quest.quest_id)] = (stamp, _copy_message(quest))
        else:
            # Login/QuestNotice also carry quest trackers without quest_id.
            # Their conditions are the achievement counters used at runtime.
            for condition in quest.conditions:
                if condition.condition_id:
                    achieve = net_pb2.Achieve(
                        achieve_id=condition.condition_id, count=condition.progress
                    )
                    self.achieves[(uid, int(achieve.achieve_id))] = (stamp, achieve)

    def _merge_buffs(self, uid, groups):
        for group in groups:
            kind = {1: "global", 2: "life"}.get(int(group.system_type))
            if kind is not None:
                self.buffs[(uid, kind)] = {
                    int(buff.buff_id): int(buff.end_time) for buff in group.buff_lst
                }

    def apply(self, name, message, stamp):
        if message is None:
            return
        if getattr(message, "status", 0) not in (0, net_pb2.StatusCode_OK):
            return
        if name == "PlayerLoginRsp":
            self.login_response = _copy_message(message)
            self.active_uid = None
            self.current_scene = None
            self.current_chat_channel = None
        elif name == "PlayerMainDataRsp":
            self._merge_player_main(message, stamp)
        elif name == "OtherPlayerInfoRsp" and message.HasField("other_info"):
            self.add_player_brief(message.other_info)
        elif name == "FriendRsp":
            owner = self.active_uid
            for wrapper in message.info:
                if owner:
                    friend_uid = self.uid(wrapper.info.player_id)
                    self.friends[(owner, friend_uid)] = (
                        int(wrapper.friend_tag),
                        int(wrapper.friend_intimacy),
                        int(wrapper.friend_background),
                        wrapper.alias,
                    )
                self.add_player_brief(wrapper.info)
        elif name == "PackNotice":
            if self.active_uid:
                for item in message.items:
                    self._add_item(self.active_uid, item, stamp)
        elif name == "QuestNotice" and self.active_uid:
            for quest in message.quests:
                self._merge_quest(self.active_uid, quest, stamp)
        elif name == "AchieveNotice" and self.active_uid:
            for achieve in message.achieves:
                self.achieves[(self.active_uid, int(achieve.achieve_id))] = (
                    stamp, _copy_message(achieve)
                )
        elif name == "BlessTreeNotice" and self.active_uid:
            self.bless_trees[self.active_uid] = {
                int(key): list(value.tree_ids) for key, value in message.trees.items()
            }
        elif name == "SupplyBoxInfoRsp" and self.active_uid:
            self.players[self.active_uid]["supply_box_next"] = int(message.next_reward_time)
        elif name == "PlayerBuffNotice" and self.active_uid:
            self._merge_buffs(self.active_uid, message.player_buffs)
        elif name == "GetMailsRsp":
            if self.active_uid:
                self.mails[self.active_uid] = {
                    int(mail.mail_id): (stamp, _copy_message(mail))
                    for mail in message.mails
                }
        elif name == "GetLifeInfoRsp" and self.active_uid:
            base = message.life_base_info
            life_type = int(base.life_type or message.life_skill.life_type)
            if life_type:
                self.life_base[self.active_uid][life_type] = (
                    stamp,
                    _copy_message(base),
                )
            skills = {
                int(skill.skill_id): (int(skill.lv), int(skill.start_study_time))
                for skill in message.life_skill.life_skill_info
            }
            if skills:
                self.life_skills[self.active_uid][life_type] = (stamp, skills)
            for achieve in message.life_achieve.life_achieve_:
                self.achieves[(self.active_uid, int(achieve.achieve_id))] = (
                    stamp,
                    _copy_message(achieve),
                )
        elif name == "GetAchieveOneGroupRsp" and self.active_uid:
            for achieve in message.current_group_achieve_info.achieve_lst:
                self.achieves[(self.active_uid, int(achieve.achieve_id))] = (
                    stamp,
                    _copy_message(achieve),
                )
        elif name == "WorldLevelAchieveListRsp" and self.active_uid:
            self.world_levels[self.active_uid].update(message.unlock_world_levels)
            for achieve in message.achieves:
                self.achieves[(self.active_uid, int(achieve.achieve_id))] = (
                    stamp, _copy_message(achieve),
                )
        elif name == "SceneDataNotice":
            self._merge_scene(message, stamp)
        elif name == "ServerSceneSyncDataNotice":
            for entry in message.data:
                for update in entry.server_data:
                    if not update.HasField("player"):
                        continue
                    player = update.player
                    if not (player.player_name or player.HasField("team")
                            or update.action_type == net_pb2.SceneActionType_UPDATE_PHONE_CASE):
                        continue
                    clone = _copy_message(player)
                    clone.player_id = entry.player_id or player.player_id
                    self._merge_scene_player(0, clone, stamp, update.action_type)
        elif name == "SceneGardenFurnitureUpdateNotice":
            self._scene_update(message, stamp)
        elif name == "SceneGardenFurnitureRemoveNotice":
            self._scene_update(message, stamp, remove=True)
            if self.active_uid:
                for item in message.update_items:
                    self._add_item(self.active_uid, item, stamp)
        elif name == "GardenFurnitureBatchUpdateNotice" and self.current_scene is not None:
            for info in message.new_furniture_list:
                update = net_pb2.SceneGardenFurnitureUpdateNotice()
                update.furniture_info.CopyFrom(info)
                self._scene_update(update, stamp)
        elif name in ("ChatMsgRecordInitNotice", "ChatMsgNotice"):
            self._merge_chat(message)
        elif name == "ChangeChatChannelRsp":
            self.current_chat_channel = int(message.channel_id)
        elif name == "ChangeSceneChannelRsp":
            if message.scene_id or message.channel_id or message.channel_label:
                channel_uid = int(message.channel_label or self.uid(message.channel_id))
                self.current_scene = (int(message.scene_id), channel_uid)
        elif name == "GardenPlaceCharacterNotice" and self.current_scene is not None:
            state = self.scene_state.get(self.current_scene)
            if state is None:
                return
            if self.import_priority < state["priority"] or (
                self.import_priority == state["priority"] and stamp < state["stamp"]
            ):
                return
            if message.remove_character_id:
                for key, value in list(state["placements"].items()):
                    if value == int(message.remove_character_id):
                        state["placements"].pop(key, None)
            elif message.character.character_id:
                placed = message.character
                self._merge_placed_character(self.current_scene[1], placed, stamp)
                for key, value in list(state["placements"].items()):
                    if value == int(placed.character_id):
                        del state["placements"][key]
                state["placements"][
                    f"{int(placed.furniture_id)}:{int(placed.seat_id)}"
                ] = int(placed.character_id)
            self.placements[self.current_scene[1]] = dict(state["placements"])

    def collect_pcap_identities(self, path):
        for direction, _, msg_id, body in _iter_pcap(path, IDENTITY_IDS):
            if direction != 1:
                continue
            name, message = _message(msg_id, body)
            if message is not None:
                self.collect_identity(message)

    def import_stream(self, stream, priority=0):
        self.import_priority = priority
        self.active_uid = None
        self.current_scene = None
        self.current_chat_channel = None
        self.login_response = None
        for direction, stamp, msg_id, body in stream:
            if direction != 1:
                continue
            name = id_to_name.get(msg_id)
            self.stats[name] += 1
            if name not in RESTORE_MESSAGES:
                continue
            name, message = _message(msg_id, body)
            if message is None:
                continue
            self.apply(name, message, stamp)

    def import_pcaps(self, paths):
        """Merge overlapping files by timestamp, keeping each login's context."""
        fields = ("active_uid", "current_scene", "current_chat_channel", "login_response")
        contexts = [[None] * len(fields) for _ in paths]

        def events(index, path):
            for direction, stamp, msg_id, body in _iter_pcap(path, RESTORE_IDS):
                if direction == 1:
                    yield stamp, index, msg_id, body

        streams = [events(index, path) for index, path in enumerate(paths)]
        self.import_priority = 0
        for stamp, index, msg_id, body in heapq.merge(*streams, key=lambda row: row[0]):
            for field, value in zip(fields, contexts[index]):
                setattr(self, field, value)
            name, message = _message(msg_id, body)
            self.stats[name] += 1
            self.apply(name, message, stamp)
            contexts[index] = [getattr(self, field) for field in fields]

    def prepare_players(self):
        """Use observed teams; construct only characters known from a brief."""
        rows = json.loads(
            (ROOT / "resources/data/Character.json").read_text(encoding="utf-8")
        )["character"]["datas"]
        characters = {int(row["i_d"]): row for row in rows}
        for uid, data in self.players.items():
            team = data.get("team")
            if not team:
                team = (int(data.get("character_id") or 101001), 0, 0)
            data["team"] = tuple(team)
            data["character_id"] = int(team[0])
            if uid not in self.main_stamps:
                defaults = _ensure_player_defaults(data)
                for field in PROFILE_ITEMS:
                    self._add_scene_item(uid, defaults[field], 0)
            for cid in team:
                if not cid or (uid, cid) in self.characters:
                    continue
                if uid in self.main_stamps:
                    raise ValueError(
                        f"player {uid}: team character {cid} missing from snapshot"
                    )
                if cid not in characters:
                    raise ValueError(f"player {uid}: unknown team character {cid}")
                scene_character = net_pb2.SceneCharacter(
                    char_id=cid, char_lv=1, char_break_lv=20
                )
                self._merge_scene_character(uid, scene_character)
        for (uid, _), (_, character) in self.characters.items():
            if uid in self.main_stamps:
                continue
            cfg = characters.get(int(character.character_id))
            if cfg is not None:
                defaults = net_pb2.OutfitPreset(
                    hat=cfg.get("hat_i_d") or 0,
                    hair=cfg.get("hair_i_d") or 0,
                    clothes=cfg.get("cloth_i_d") or 0,
                )
                ornaments = cfg.get("orn_i_d") or ()
                defaults.ornament = ornaments[0] if ornaments else 0
                for name in OUTFIT_SLOTS:
                    self._add_scene_item(uid, getattr(defaults, name), 0)
                # A player may only appear in a level/equipment delta. The
                # server renders empty presets using Character defaults, so
                # materialise those outfits and their inventory together.
                for preset in character.outfit_presets:
                    if not any((preset.hat, preset.hair, preset.clothes, preset.ornament)):
                        preset.hat = cfg.get("hat_i_d") or 0
                        preset.hair = cfg.get("hair_i_d") or 0
                        preset.clothes = cfg.get("cloth_i_d") or 0
                        ornaments = cfg.get("orn_i_d") or ()
                        preset.ornament = ornaments[0] if ornaments else 0
                    for name in OUTFIT_SLOTS:
                        self._add_scene_item(uid, getattr(preset, name), 0)
            appearance = character.character_appearance
            # Other-player scene data exposes foreign instance IDs, not the
            # corresponding inventory. Those IDs cannot equip local items.
            for field, value in list(appearance.ListFields()):
                if (
                    field.name.endswith("_instance_id")
                    and (uid, "instance", int(value)) not in self.items
                ):
                    appearance.ClearField(field.name)
        self._prepare_scene_equipment()
        self._compact_scene_dyes()

    def _prepare_scene_equipment(self):
        """Restore known item IDs/stars with local instances and baseline stats."""
        next_ids = defaultdict(int)
        for uid, kind, value in self.items:
            if kind == "instance":
                next_ids[uid] = max(next_ids[uid], value)
        for key, star in sorted(self.observed_equipment.items()):
            uid, cid, kind, item_id = key
            if uid not in self.players or uid in self.main_stamps:
                continue
            expected_tag = getattr(net_pb2, "EBagItemTag_" + kind.title())
            if _item_tag(item_id) != expected_tag:
                raise ValueError(f"player {uid}: unknown observed {kind} {item_id}")
            instance_id = self.scene_instances.get(key)
            if instance_id is None:
                next_ids[uid] += 1
                instance_id = next_ids[uid]
                self.scene_instances[key] = instance_id
            detail = net_pb2.ItemDetail()
            detail.main_item.item_id = item_id
            detail.main_item.item_tag = expected_tag
            equipment = getattr(detail.main_item, kind)
            setattr(equipment, kind + "_id", item_id)
            equipment.instance_id = instance_id
            if kind == "poster":
                equipment.star = star
            else:
                configs, properties = _equipment_config(kind)
                cfg = configs[item_id]
                groups = properties[int(cfg[kind + "_property_i_d"])][kind + "_property_group_info"]
                equipment.level = int(groups[0]["min_level"])
                equipment.property_index = 1
                if kind == "weapon":
                    equipment.star = star
                else:
                    equipment.strength_level = star
            self._add_item(uid, detail, 0)
        for (uid, cid), current in self.equipped.items():
            if uid not in self.players or uid in self.main_stamps:
                continue
            character = self.characters[(uid, cid)][1]
            preset = character.equipment_presets[0]
            preset.Clear()
            character.in_use_equipment_preset_index = 0
            for kind in ("weapon", "armor", "poster"):
                values = (current.get(kind, 0),) if kind == "weapon" else current.get(kind, ())
                for index, item_id in enumerate(values):
                    if not item_id:
                        continue
                    instance_id = self.scene_instances[(uid, cid, kind, item_id)]
                    detail = self.items[(uid, "instance", instance_id)][1]
                    getattr(detail.main_item, kind).wearer_id = cid
                    if kind == "weapon":
                        preset.weapon = instance_id
                    elif kind == "poster":
                        preset.posters.add(poster_index=index, poster_id=instance_id)
                    else:
                        cfg = _equipment_config("armor")[0][item_id]
                        preset.armors.add(equip_type=int(cfg.get("new_equip_type", 0)), armor_id=instance_id)
            inscription_id, level = current.get("inscription", (0, 0))
            if inscription_id and preset.weapon:
                if _item_tag(inscription_id) != net_pb2.EBagItemTag_Inscription:
                    raise ValueError(f"player {uid}: unknown observed inscription {inscription_id}")
                detail = net_pb2.ItemDetail()
                detail.main_item.item_id = inscription_id
                detail.main_item.item_tag = net_pb2.EBagItemTag_Inscription
                detail.main_item.inscription.inscription_id = inscription_id
                detail.main_item.inscription.level = level
                detail.main_item.inscription.weapon_instance_id = preset.weapon
                self._add_item(uid, detail, 0)
                self.items[(uid, "instance", preset.weapon)][1].main_item.weapon.inscription1 = inscription_id

    def _compact_scene_dyes(self):
        """Fit equipped colours into the client's dye slots."""
        palettes = defaultdict(dict)
        characters = [(uid, character) for (uid, _), (_, character) in self.characters.items()
                      if uid not in self.main_stamps]

        def reserve(uid, preset):
            parts = []
            additions = defaultdict(set)
            for name in OUTFIT_SLOTS:
                item_id = getattr(preset, name)
                stored = self.items.get((uid, "stack", item_id))
                if not item_id or stored is None:
                    continue
                schemes = stored[1].main_item.outfit.dye_schemes
                index = getattr(preset, name + "_dye_scheme_index")
                if index >= len(schemes):
                    raise ValueError(f"player {uid}: outfit {item_id} missing dye {index}")
                signature = _dye_signature(schemes[index])
                key = (uid, item_id)
                if signature not in palettes[key]:
                    additions[key].add(signature)
                parts.append((name, key, signature))
            if any(len(palettes[key]) + len(values) > Config.MAX_DYE_SCHEME_NUM
                   for key, values in additions.items()):
                return False
            for name, key, signature in parts:
                palette = palettes[key]
                if signature not in palette:
                    palette[signature] = len(palette)
                setattr(preset, name + "_dye_scheme_index", palette[signature])
            return True

        # Reserve every active outfit before spending slots on older outfits.
        # Work on copies so an index remap never changes a later source read.
        updated = {id(character): [_copy_message(p) for p in character.outfit_presets]
                   for _, character in characters}
        for uid, character in characters:
            if not reserve(uid, updated[id(character)][0]):
                raise ValueError(f"player {uid}: active outfits exceed the client dye slot limit")
        for uid, character in characters:
            presets = updated[id(character)]
            for index in range(1, len(presets)):
                if not reserve(uid, presets[index]):
                    presets[index].CopyFrom(presets[0])
                presets[index].preset_index = index
            del character.outfit_presets[:]
            character.outfit_presets.extend(presets)
        for (uid, kind, item_id), (_, detail) in self.items.items():
            if uid in self.main_stamps or kind != "stack" or detail.main_item.WhichOneof("item") != "outfit":
                continue
            schemes = detail.main_item.outfit.dye_schemes
            palette = palettes[(uid, item_id)]
            for scheme in reversed(schemes):
                signature = _dye_signature(scheme)
                if scheme.is_un_lock and signature not in palette and len(palette) < Config.MAX_DYE_SCHEME_NUM:
                    palette[signature] = len(palette)
            del schemes[:]
            for signature, index in palette.items():
                scheme = schemes.add()
                scheme.ParseFromString(signature)
                scheme.scheme_index = index

    def exclude_collectors(self):
        """Keep public observations of other players, removing capture owners."""
        collectors = set(self.main_stamps)
        for store in (
            self.players, self.mails, self.quests, self.chapters, self.world_levels,
            self.life_base, self.life_skills, self.garden_info, self.placements,
            self.month_cards, self.bless_trees,
        ):
            for uid in collectors:
                store.pop(uid, None)
        for store in (self.characters, self.items, self.achieves, self.buffs,
                      self.observed_equipment, self.equipped,
                      self.scene_instances):
            for key in list(store):
                if key[0] in collectors:
                    del store[key]
        for key in list(self.friends):
            if collectors.intersection(key):
                del self.friends[key]
        for key in list(self.scene_state):
            if key[1] in collectors:
                del self.scene_state[key]
        for messages in self.chat.values():
            for key in list(messages):
                if messages[key]["player_id"] in collectors:
                    del messages[key]

    def remap_player_ids(self, mapping):
        """Apply one UID mapping to player ownership and all scene/chat links."""
        translate = lambda uid: mapping.get(uid, uid)
        if len({translate(uid) for uid in self.players}) != len(self.players):
            raise ValueError("player UID mapping is not one-to-one")
        for name in (
            "players", "main_stamps", "mails", "quests", "chapters", "world_levels",
            "month_cards", "bless_trees", "life_base", "life_skills", "garden_info", "placements",
        ):
            store = getattr(self, name)
            values = {translate(uid): value for uid, value in store.items()}
            store.clear()
            store.update(values)
        for name in (
            "characters", "items", "achieves", "buffs",
            "observed_equipment", "equipped", "scene_instances",
        ):
            store = getattr(self, name)
            values = {(translate(key[0]), *key[1:]): value for key, value in store.items()}
            store.clear()
            store.update(values)
        self.friends = {(translate(owner), translate(friend)): value
                        for (owner, friend), value in self.friends.items()}
        scenes = {}
        for (scene_id, channel), state in self.scene_state.items():
            state["players"] = {translate(uid): player for uid, player in state["players"].items()}
            for uid, player in state["players"].items():
                player.player_id = uid
            scenes[(scene_id, translate(channel))] = state
        self.scene_state = scenes
        chat = defaultdict(dict)
        for (kind, scene_id, channel), messages in self.chat.items():
            destination = (kind, scene_id, translate(channel) if kind == 0 else channel)
            for message in messages.values():
                message["player_id"] = translate(message["player_id"])
                key = (message["player_id"], message["send_time"], message["text"], message["expression"])
                chat[destination][key] = message
        self.chat = chat
        self.aliases = {raw: translate(uid) for raw, uid in self.aliases.items()}
        self.active_uid = translate(self.active_uid)
        if self.current_scene is not None:
            self.current_scene = (self.current_scene[0], translate(self.current_scene[1]))


def _ensure_player_defaults(data):
    result = {
        "player_name": "",
        "level": 1,
        "exp": 0,
        "sex": 0,
        "world_level": 0,
        "head": 41101,
        "team_leader_badge": 5000,
        "sign": "",
        "guild_name": "",
        "character_id": 101001,
        "garden_like_num": 0,
        "register_time": 0,
        "create_time": 0,
        "region_name": "cn_prod_main",
        "server_time_zone": 28800,
        "phone_background": 8000,
        "phone_case": 0,
        "dye_guarantee": 0,
        "supply_box_next": None,
        "birthday": "1992-02-25",
        "is_hide_birthday": 0,
        "hide_value": 0,
        "account_type": 9999,
        "avatar_frame": 0,
        "pendant": 0,
        "pet_instance_id": 0,
        "last_login_time": 0,
        "unlock_functions": [],
        "team": (101001, 0, 0),
    }
    result.update(data)
    return result


def _upsert_player(conn, uid, data):
    data = _ensure_player_defaults(data)
    columns = (
        "player_name, level, exp, sex, world_level, head, team_leader_badge, sign, guild_name,"
        "character_id, register_time, create_time, region_name, server_time_zone,"
        "phone_background, birthday, is_hide_birthday, hide_value, account_type, unlock_functions,"
        "team, avatar_frame, pendant, pet_instance_id, last_login_time, phone_case,"
        "dye_guarantee, supply_box_next"
    )
    values = (
        data["player_name"],
        data["level"],
        data["exp"],
        data["sex"],
        data["world_level"],
        data["head"],
        data["team_leader_badge"],
        data["sign"],
        data["guild_name"],
        data["character_id"],
        data["register_time"],
        data["create_time"],
        data["region_name"],
        data["server_time_zone"],
        data["phone_background"],
        data["birthday"],
        data["is_hide_birthday"],
        data["hide_value"],
        data["account_type"],
        pickle.dumps(data["unlock_functions"]),
        pickle.dumps(tuple(data["team"])),
        data["avatar_frame"],
        data["pendant"],
        data["pet_instance_id"],
        data["last_login_time"],
        data["phone_case"],
        data["dye_guarantee"],
        data["supply_box_next"],
    )
    existing = conn.execute(
        "SELECT 1 FROM players WHERE player_id=?", (uid,)
    ).fetchone()
    if existing:
        assignments = ", ".join(f"{column.strip()}=?" for column in columns.split(","))
        conn.execute(
            f"UPDATE players SET {assignments} WHERE player_id=?", values + (uid,)
        )
    else:
        conn.execute(
            f"INSERT INTO players (player_id, {columns}) VALUES (?, {','.join('?' for _ in values)})",
            (uid,) + values,
        )


def _write_db(restore, db_path):
    restore.prepare_players()
    old_path, old_memory = Config.DB_PATH, Config.IN_MEMORY
    Config.DB_PATH = str(db_path)
    Config.IN_MEMORY = False

    db.init()
    conn = db.conn
    conn.commit()
    conn.execute("BEGIN")
    try:
        # Write all known player labels first so foreign-key rows can refer to
        # both full accounts and players discovered only in a scene snapshot.
        for uid, data in sorted(restore.players.items(), key=lambda row: (row[0] not in restore.main_stamps, row[0])):
            if uid:
                _upsert_player(conn, uid, data)
                conn.execute(
                    "INSERT INTO garden_info(player_id,like_num) VALUES (?,?) "
                    "ON CONFLICT(player_id) DO UPDATE SET like_num=MAX(garden_info.like_num,excluded.like_num)",
                    (uid, int(data.get("garden_like_num", 0))),
                )
                if conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is None:
                    username = data.get("player_name") or str(uid)
                    if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                        username = f"{username}#{uid}"
                    while conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                        username += "#"
                    conn.execute(
                        "INSERT INTO users (id, username, password, user_token) VALUES (?, ?, '', '')",
                        (uid, username),
                    )

        for (uid, cid), (_, character) in restore.characters.items():
            conn.execute(
                "INSERT OR REPLACE INTO characters (player_id, character_id, character_blob) VALUES (?, ?, ?)",
                (uid, cid, character.SerializeToString()),
            )
        for uid, levels in restore.world_levels.items():
            db.add_unlocked_world_levels(uid, levels)
        for uid, (over_due_time, reward_days) in restore.month_cards.items():
            db.set_month_card_over_due_time(uid, over_due_time)
            db.set_month_card_reward_days(uid, reward_days)
        for uid, trees in restore.bless_trees.items():
            conn.execute("DELETE FROM bless_tree WHERE player_id=?", (uid,))
            for def_id, tree_ids in trees.items():
                db.set_bless_tree(uid, def_id, tree_ids)
        for (uid, kind), buffs in restore.buffs.items():
            conn.execute("DELETE FROM player_buffs WHERE player_id=? AND kind=?", (uid, kind))
            for buff_id, end_time in buffs.items():
                db.extend_buff(uid, kind, buff_id, end_time)
        for uid, data in restore.players.items():
            if set(Config.TUTORIAL_UNLOCK_FUNCTIONS) <= set(data.get("unlock_functions", ())):
                db.record_tutorial(uid, 9)

        for (uid, kind, key), (_, detail) in restore.items.items():
            table = "items_s" if kind == "instance" else "items"
            column = "instance_id" if kind == "instance" else "item_id"
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (player_id, {column}, item_detail_blob) VALUES (?, ?, ?)",
                (uid, key, detail.SerializeToString()),
            )
        acquired = defaultdict(set)
        for uid, cid in restore.characters:
            acquired[uid].add(cid)
        for (uid, _, _), (_, detail) in restore.items.items():
            acquired[uid].add(int(detail.main_item.item_id))
        for uid, item_ids in acquired.items():
            db.record_item_acquisitions(uid, item_ids)

        # New rewards must not reuse an imported equipment instance ID.
        conn.execute(
            "INSERT OR REPLACE INTO instance (player_id, instance_id) "
            "SELECT player_id, MAX(instance_id) FROM items_s GROUP BY player_id"
        )

        for uid, mails in restore.mails.items():
            conn.execute("DELETE FROM mail WHERE player_id=?", (uid,))
            for mail_id, (_, mail) in mails.items():
                conn.execute(
                    "INSERT OR REPLACE INTO mail (player_id, mail_id, mail_blob) VALUES (?, ?, ?)",
                    (uid, mail_id, mail.SerializeToString()),
                )

        for uid, quests in restore.quests.items():
            conn.execute("DELETE FROM quests WHERE player_id=?", (uid,))
            for quest_id, (_, quest) in quests.items():
                conn.execute(
                    "INSERT OR REPLACE INTO quests (player_id, quest_id, quest_blob) VALUES (?, ?, ?)",
                    (uid, quest_id, quest.SerializeToString()),
                )
        for uid, chapters in restore.chapters.items():
            conn.execute("DELETE FROM chapters WHERE player_id=?", (uid,))
            for chapter_id, (_, chapter) in chapters.items():
                conn.execute(
                    "INSERT OR REPLACE INTO chapters (player_id, chapter_id, chapter_blob) VALUES (?, ?, ?)",
                    (uid, chapter_id, chapter.SerializeToString()),
                )

        for (uid, achieve_id), (_, achieve) in restore.achieves.items():
            conn.execute(
                "INSERT OR REPLACE INTO achieve (player_id, achieve_id, achieve_blob) VALUES (?, ?, ?)",
                (uid, achieve_id, achieve.SerializeToString()),
            )

        for uid, life_map in restore.life_base.items():
            for life_type, (_, value) in life_map.items():
                conn.execute(
                    "INSERT INTO life_info (player_id, life_type, life_blob) VALUES (?, ?, ?) "
                    "ON CONFLICT(player_id, life_type) DO UPDATE SET life_blob=excluded.life_blob",
                    (uid, life_type, value.SerializeToString()),
                )
        for uid, life_map in restore.life_skills.items():
            for life_type, (_, skills) in life_map.items():
                db.set_life_skills(uid, life_type, skills)

        for uid, (likes, access, furniture_num) in restore.garden_info.items():
            conn.execute(
                "INSERT INTO garden_info (player_id, like_num, access_num, furniture_num, furniture_limit_num, is_open) "
                "VALUES (?, ?, ?, ?, 50000, 1) ON CONFLICT(player_id) DO UPDATE SET "
                "like_num=MAX(garden_info.like_num,excluded.like_num), access_num=excluded.access_num, "
                "furniture_num=excluded.furniture_num",
                (uid, likes, access, furniture_num),
            )
            if uid in restore.placements:
                db.set_placements(uid, restore.placements[uid])

        for (scene_id, channel_uid), state in restore.scene_state.items():
            if channel_uid not in restore.players:
                continue
            conn.execute(
                "DELETE FROM furnitures WHERE scene_id=? AND channel_id=?",
                (scene_id, channel_uid),
            )
            for furniture_id, info in state["furniture"].items():
                conn.execute(
                    "INSERT OR REPLACE INTO furnitures (scene_id, channel_id, player_id, furniture_id, furniture_detail_blob) VALUES (?, ?, ?, ?, ?)",
                    (
                        scene_id,
                        channel_uid,
                        channel_uid,
                        furniture_id,
                        info.SerializeToString(),
                    ),
                )

        for (chat_type, scene_id, channel_id), messages in restore.chat.items():
            columns = ('player_id', 'head', 'badge', 'name', 'text', 'expression', 'send_time', 'avatar_frame')
            existing = [dict(zip(columns, row)) for row in conn.execute(
                'SELECT '+','.join(columns)+' FROM chat_messages WHERE chat_type=? AND pair_low=0 AND pair_high=0 AND scene_id=? AND channel_id=? ORDER BY id',
                (chat_type, scene_id, channel_id)
            ).fetchall()]
            merged = {}
            for item in existing:
                signature = (
                    int(item.get("player_id", 0)),
                    int(item.get("send_time", 0)),
                    item.get("text", ""),
                    int(item.get("expression", 0)),
                )
                merged[signature] = item
            merged.update(messages)
            result = sorted(
                merged.values(), key=lambda item: int(item.get("send_time", 0))
            )[-Config.CHAT_HISTORY_MAX:]
            conn.execute('DELETE FROM chat_messages WHERE chat_type=? AND pair_low=0 AND pair_high=0 AND scene_id=? AND channel_id=?',
                         (chat_type, scene_id, channel_id))
            for message in result:
                db.append_chat_history(chat_type, message, scene_id=scene_id, channel_id=channel_id)


        for (owner, friend), (
            tag,
            intimacy,
            background,
            alias,
        ) in restore.friends.items():
            if (
                owner
                and friend
                and owner in restore.players
                and friend in restore.players
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO friend (player_id, friend_id, friend_status, alias, friend_tag, friend_intimacy, friend_background) VALUES (?, ?, 2, ?, ?, ?, ?)",
                    (owner, friend, alias, tag, intimacy, background),
                )

        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise ValueError(f"import produced foreign key violations: {violations[:10]}")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("imported database failed integrity_check")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        db.exit()
        Config.DB_PATH, Config.IN_MEMORY = old_path, old_memory


def _check_database_closed(db_path):
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(db_path) + suffix).exists():
            raise ValueError(f"database sidecar exists: {db_path}{suffix}; close the server before importing")


def _merge_db(restore, db_path, uid_map_path, *, clear_unused_defaults=False):
    """Merge a separate capture population atomically, recording remaps in JSON."""
    db_path, uid_map_path = Path(db_path), Path(uid_map_path)
    if not db_path.is_file():
        raise ValueError(f"merge database does not exist: {db_path}")
    _check_database_closed(db_path)
    previous = {}
    if uid_map_path.is_file():
        previous = json.loads(uid_map_path.read_text(encoding="utf-8"))
        if previous["database"] != str(db_path.resolve()):
            raise ValueError("UID map belongs to a different database")
    known = {int(source): int(target) for source, target in previous.get("uid_map", {}).items()}
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as existing:
        used = {uid for uid, in existing.execute("SELECT id FROM users")}
        used.update(uid for uid, in existing.execute("SELECT player_id FROM players"))
        schema_before = existing.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
        if any(uid not in used for uid in known.values()):
            raise ValueError("UID map references a missing account")
        reserved = used | set(restore.players) | set(known.values())
        next_uid = max(reserved, default=1000000) + 1
        mapping = {}
        for uid in sorted(restore.players):
            if uid in known:
                mapping[uid] = known[uid]
            elif uid in used:
                mapping[uid] = next_uid
                next_uid += 1
            else:
                mapping[uid] = uid
        restore.remap_player_ids(mapping)
        with tempfile.TemporaryDirectory(prefix="capture-merge-", dir=db_path.parent) as stage:
            target = Path(stage) / "player.db"
            with closing(sqlite3.connect(target)) as staged:
                existing.backup(staged)
            # Windows 替换目标文件前必须释放原库的只读句柄。
            existing.close()
            _write_db(restore, target)
            with closing(sqlite3.connect(target)) as staged:
                schema_after = staged.execute(
                    "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
                ).fetchall()
                if schema_after != schema_before:
                    raise ValueError("capture merge would change the existing database schema")
                cleared = 0
                if clear_unused_defaults:
                    cleared = staged.execute(
                        "UPDATE users SET password='' WHERE password='a' AND user_token='' "
                        "AND id IN (SELECT player_id FROM players)"
                    ).rowcount
                staged.commit()
                total_players = staged.execute("SELECT COUNT(*) FROM players").fetchone()[0]
            _check_database_closed(db_path)
            result = {
                "database": str(db_path.resolve()),
                "uid_map": {str(uid): target_uid for uid, target_uid in sorted((known | mapping).items())},
                "remapped_uids": {str(uid): target_uid for uid, target_uid in sorted(mapping.items()) if uid != target_uid},
                "total_players": total_players,
                "unused_default_passwords_cleared": cleared,
            }
            uid_map_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=uid_map_path.parent,
                                             prefix=uid_map_path.name + ".", delete=False) as report:
                json.dump(result, report, ensure_ascii=False, indent=2)
                report.write("\n")
                temporary_map = Path(report.name)
            target.replace(db_path)
            temporary_map.replace(uid_map_path)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-dir", "--cn-dir", dest="capture_dir", type=Path,
                        default=ROOT / "cap" / "cn", help="directory containing pcapng or raw ZIP captures")
    default_db = Path(Config.DB_PATH)
    if not default_db.is_absolute():
        default_db = ROOT / default_db
    parser.add_argument("--db", type=Path, default=default_db)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rebuild", action="store_true", help="build a fresh database and replace the old file after validation")
    mode.add_argument("--merge", action="store_true", help="merge a separate capture population, moving conflicting UIDs")
    parser.add_argument("--uid-map", type=Path, help="JSON mapping for repeated imports of the same capture population")
    parser.add_argument("--clear-unused-default-passwords", action="store_true",
                        help="on merge, clear unused legacy capture passwords ('a') for first-login claims")
    parser.add_argument("--include-collectors", action="store_true",
                        help="also restore the accounts used to collect the captures (excluded by default)")
    args = parser.parse_args()

    restore = CaptureRestore()
    zips = sorted(args.capture_dir.glob("*.zip"))
    pcaps = sorted(args.capture_dir.glob("*.pcapng"))
    if not zips and not pcaps:
        raise SystemExit(f"no capture artifacts found in {args.capture_dir}")

    # Collect every available label before converting scene/chat references.
    for archive in zips:
        for _, _, msg_id, body in _iter_zip(archive):
            if msg_id not in IDENTITY_IDS:
                continue
            name, message = _message(msg_id, body)
            if message is not None:
                restore.collect_identity(message)
    for pcap in pcaps:
        print(f"Reading identities: {pcap.name}", file=sys.stderr, flush=True)
        restore.collect_pcap_identities(pcap)

    print(f"Restoring {len(pcaps)} pcapng files in timestamp order", file=sys.stderr, flush=True)
    restore.import_pcaps(pcaps)
    for archive in zips:
        restore.import_stream(_iter_zip(archive), priority=1)

    if not restore.main_stamps:
        raise SystemExit("no successful PlayerMainDataRsp found; database was not changed")
    if not args.include_collectors:
        restore.exclude_collectors()
    if not restore.players:
        raise SystemExit("no players remain after filtering; database was not changed")
    merge_result = None
    if args.merge:
        uid_map_path = args.uid_map or args.db.with_name(args.db.stem + "." + args.capture_dir.name + ".uid-map.json")
        merge_result = _merge_db(restore, args.db, uid_map_path,
                                 clear_unused_defaults=args.clear_unused_default_passwords)
    elif args.rebuild:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        _check_database_closed(args.db)
        with tempfile.TemporaryDirectory(prefix="capture-import-", dir=args.db.parent) as stage:
            target = Path(stage) / "player.db"
            _write_db(restore, target)
            target.replace(args.db)
    else:
        _write_db(restore, args.db)
    print(
        json.dumps(
            {
                "database": str(args.db),
                "merge": merge_result,
                "players": len(restore.players),
                "full_accounts": len(restore.main_stamps.keys() & restore.players.keys()),
                "collectors_excluded": sorted(restore.main_stamps) if not args.include_collectors else [],
                "capture_files": len(pcaps) + len(zips),
                "characters": len(restore.characters),
                "equipment_instances": len(restore.scene_instances),
                "items": len(restore.items),
                "mail_accounts": len(restore.mails),
                "garden_channels": len(restore.scene_state),
                "garden_furniture": sum(
                    len(s["furniture"]) for (_, channel), s in restore.scene_state.items()
                    if channel in restore.players
                ),
                "chat_messages": sum(len(m) for m in restore.chat.values()),
                "aliases": len(restore.aliases),
                "messages_seen": sum(restore.stats.values()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
