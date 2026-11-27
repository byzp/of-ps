#!/usr/bin/env python3
"""Restore persistent account data from the CN capture artifacts.

The capture format uses a USER0 pcapng interface. Each enhanced packet block
contains one game packet, with the direction encoded by the interface id.
"""

from __future__ import annotations

import argparse
import json
import os
import pickle
import re
import struct
import sys
import zipfile
from collections import defaultdict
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
        "SceneGardenFurnitureUpdateNotice",
        "SceneGardenFurnitureRemoveNotice",
        "ChatMsgRecordInitNotice",
        "ChangeSceneChannelRsp",
        "GardenPlaceCharacterNotice",
    )
)
IDENTITY_IDS = frozenset(
    mid for mid, name in id_to_name.items() if name in IDENTITY_MESSAGES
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
        return None
    header_len = struct.unpack(">H", payload[:2])[0]
    end_header = 2 + header_len
    if end_header > len(payload):
        return None
    head = net_pb2.PacketHead()
    try:
        head.ParseFromString(payload[2:end_header])
    except Exception:
        return None
    if message_ids is not None and head.msg_id not in message_ids:
        return None
    end_body = end_header + head.body_len
    if end_body > len(payload):
        return None
    body = payload[end_header:end_body]
    if head.flag:
        try:
            body = snappy.decompress_raw(body)
        except Exception:
            return None
    return head, body


def _iter_pcap(path, message_ids=None):
    data = Path(path).read_bytes()
    offset = 0
    while offset + 12 <= len(data):
        block_type, block_len = struct.unpack_from("<II", data, offset)
        if block_len < 12 or offset + block_len > len(data):
            break
        if block_type == 6 and block_len >= 32:
            interface_id, ts_high, ts_low, cap_len, _ = struct.unpack_from(
                "<IIIII", data, offset + 8
            )
            start = offset + 28
            payload = data[start : start + cap_len]
            parsed = _packet_body(payload, message_ids)
            if parsed is not None:
                head, body = parsed
                stamp = (ts_high << 32) | ts_low
                yield interface_id, stamp, head.msg_id, body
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
    try:
        return name, cls.FromString(body)
    except Exception:
        return name, None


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
    for name in (
        "hat",
        "hair",
        "clothes",
        "ornament",
        "pend_top",
        "pend_chest",
        "pend_pelvis",
        "pend_up_face",
        "pend_down_face",
        "pend_left_hand",
        "pend_right_hand",
        "pend_left_foot",
        "pend_right_foot",
    ):
        if hasattr(scene_preset, name):
            setattr(preset, name, getattr(scene_preset, name))
    return preset


class CaptureRestore:
    def __init__(self):
        self.aliases = {}
        self.players = {}
        self.main_stamps = {}
        self.characters = {}
        self.items = {}
        self.mails = {}
        self.quests = defaultdict(dict)
        self.chapters = defaultdict(dict)
        self.achieves = {}
        self.life_base = defaultdict(dict)
        self.life_skills = defaultdict(dict)
        self.furnitures = {}
        self.garden_info = {}
        self.placements = {}
        self.chat = defaultdict(dict)
        self.friends = {}
        self.scene_state = {}
        self.current_scene = None
        self.active_uid = None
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

    def collect_identity(self, message):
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
            for player in data.players:
                if player.player_id == 0:
                    continue
                uid = self.uid(player.player_id)
                if uid not in self.players:
                    self.players[uid] = {
                        "player_name": player.player_name,
                        "level": 1,
                        "head": 41101,
                        "character_id": int(player.team.char1.char_id),
                        "create_time": 0,
                        "birthday": "1992-02-25",
                    }

    def _merge_player_main(self, message, stamp):
        uid = self.uid(message.player_id)
        if not uid:
            return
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
            "last_login_time": int(stamp),
        }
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
            if quest.quest_id:
                self.quests[uid][int(quest.quest_id)] = (stamp, _copy_message(quest))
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
        self.items[(uid, key[0], key[1])] = (stamp, detail)

    def _add_scene_item(self, uid, item_id, stamp, count=1):
        """Construct a stack item observed only in another player's scene."""
        item_id = int(item_id or 0)
        uid = int(uid or 0)
        tag = _item_tag(item_id)
        if not uid or not item_id or not tag:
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

    def _merge_scene_character(self, uid, scene_character):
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
            character = net_pb2.Character()
            character.character_id = cid
            character.level = int(scene_character.char_lv) or 1
            character.max_level = int(scene_character.char_break_lv) or 20
            character.star = int(scene_character.char_star)
            character.gather_weapon = int(scene_character.gather_weapon)
            character.character_appearance.CopyFrom(
                scene_character.character_appearance
            )
            for index in range(3):
                character.equipment_presets.add(preset_index=index)
            preset = _scene_preset_to_outfit(scene_character.outfit_preset)
            preset.preset_index = 0
            character.outfit_presets.add().CopyFrom(preset)
            _normalise_outfits(character)
            self.characters[key] = (0, character)
        for preset in character.outfit_presets:
            for field in net_pb2.SceneCharacterOutfitPreset.DESCRIPTOR.fields:
                if field.message_type is None and hasattr(preset, field.name):
                    self._add_scene_item(uid, getattr(preset, field.name), 0)

    def _merge_scene_player(self, owner_uid, player):
        uid = self.uid(player.player_id)
        if not uid:
            return
        brief = self.players.setdefault(uid, {"player_name": player.player_name})
        if player.player_name:
            brief["player_name"] = player.player_name
        if uid not in self.main_stamps and player.team.char1.char_id:
            brief["character_id"] = int(player.team.char1.char_id)
            brief["team"] = tuple(
                int(getattr(player.team, name).char_id)
                for name in ("char1", "char2", "char3")
            )
        for field_name in ("char1", "char2", "char3"):
            scene_char = getattr(player.team, field_name)
            if scene_char.char_id:
                self._merge_scene_character(uid, scene_char)

    def _scene_key(self, data):
        source_channel = int(data.channel_id)
        channel_label = int(data.channel_label)
        channel_uid = channel_label or self.uid(source_channel)
        if not channel_uid:
            channel_uid = source_channel
        return int(data.scene_id), int(channel_uid), channel_label

    def _merge_placed_character(self, uid, placed):
        self.players.setdefault(uid, {})
        scene_character = net_pb2.SceneCharacter(char_id=placed.character_id)
        scene_character.outfit_preset.CopyFrom(placed.outfit_preset)
        self._merge_scene_character(uid, scene_character)

    def _merge_scene(self, message, stamp):
        data = message.data
        scene_id, channel_uid, channel_label = self._scene_key(data)
        key = (scene_id, channel_uid)
        old = self.scene_state.get(key)
        if old is not None and (
            self.import_priority < old.get("priority", 0)
            or (self.import_priority == old.get("priority", 0) and stamp < old["stamp"])
        ):
            return
        self.current_scene = key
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
                self._merge_scene_player(channel_uid, player)
        for placed in data.placed_characters:
            self._merge_placed_character(channel_uid, placed)
            state["placements"][f"{int(placed.furniture_id)}:{int(placed.seat_id)}"] = (
                int(placed.character_id)
            )
        self.scene_state[key] = state
        if scene_id == 9999:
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
            self._add_scene_item(
                self.current_scene[1], message.furniture_info.furniture_item_id, stamp
            )
        state["stamp"] = stamp
        if self.current_scene[0] == 9999:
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
        for item in message.msg:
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
            self.chat[chat_type][signature] = value

    def apply(self, name, message, stamp):
        if message is None:
            return
        if name == "PlayerMainDataRsp":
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
        elif name == "SceneDataNotice":
            self._merge_scene(message, stamp)
        elif name == "SceneGardenFurnitureUpdateNotice":
            self._scene_update(message, stamp)
        elif name == "SceneGardenFurnitureRemoveNotice":
            self._scene_update(message, stamp, remove=True)
        elif name == "ChatMsgRecordInitNotice":
            self._merge_chat(message)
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
                self._merge_placed_character(self.current_scene[1], placed)
                state["placements"][
                    f"{int(placed.furniture_id)}:{int(placed.seat_id)}"
                ] = int(placed.character_id)
            self.placements[self.current_scene[1]] = dict(state["placements"])

    def collect_pcap_identities(self, path):
        for _, _, msg_id, body in _iter_pcap(path, IDENTITY_IDS):
            name, message = _message(msg_id, body)
            if message is not None:
                self.collect_identity(message)

    def import_stream(self, stream, priority=0):
        self.import_priority = priority
        self.active_uid = None
        self.current_scene = None
        for _, stamp, msg_id, body in stream:
            name = id_to_name.get(msg_id)
            self.stats[name] += 1
            if name not in RESTORE_MESSAGES:
                continue
            name, message = _message(msg_id, body)
            if message is None:
                continue
            self.apply(name, message, stamp)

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
            for cid in team:
                if not cid or (uid, cid) in self.characters:
                    continue
                if uid in self.main_stamps:
                    raise ValueError(
                        f"player {uid}: team character {cid} missing from snapshot"
                    )
                cfg = characters[cid]
                scene_character = net_pb2.SceneCharacter(
                    char_id=cid, char_lv=1, char_break_lv=20
                )
                preset = scene_character.outfit_preset
                preset.hat = cfg.get("hat_i_d") or 0
                preset.hair = cfg.get("hair_i_d") or 0
                preset.clothes = cfg.get("cloth_i_d") or 0
                ornaments = cfg.get("orn_i_d") or ()
                preset.ornament = ornaments[0] if ornaments else 0
                self._merge_scene_character(uid, scene_character)
        for (uid, _), (_, character) in self.characters.items():
            if uid in self.main_stamps:
                continue
            appearance = character.character_appearance
            # Other-player scene data exposes foreign instance IDs, not the
            # corresponding inventory. Those IDs cannot equip local items.
            for field, value in list(appearance.ListFields()):
                if (
                    field.name.endswith("_instance_id")
                    and (uid, "instance", int(value)) not in self.items
                ):
                    appearance.ClearField(field.name)


def _ensure_player_defaults(data):
    result = {
        "player_name": "",
        "level": 1,
        "exp": 0,
        "sex": 0,
        "world_level": 1,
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
        "character_id, garden_like_num, register_time, create_time, region_name, server_time_zone,"
        "phone_background, birthday, is_hide_birthday, hide_value, account_type, unlock_functions,"
        "team, avatar_frame, pendant, pet_instance_id, last_login_time"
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
        data["garden_like_num"],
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


def _repair_achieve_schema(conn):
    """Fix the legacy achievement foreign key inside the imported database."""
    fks = conn.execute("PRAGMA foreign_key_list(achieve)").fetchall()
    if not any(row[3] == "achieve_id" for row in fks):
        return
    conn.execute("ALTER TABLE achieve RENAME TO achieve_legacy")
    conn.execute("""
        CREATE TABLE achieve (
            player_id INTEGER NOT NULL,
            achieve_id INTEGER NOT NULL,
            achieve_blob BLOB NOT NULL,
            PRIMARY KEY (player_id, achieve_id),
            FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
        )
    """)
    conn.execute(
        "INSERT INTO achieve (player_id, achieve_id, achieve_blob) "
        "SELECT player_id, achieve_id, achieve_blob FROM achieve_legacy"
    )
    conn.execute("DROP TABLE achieve_legacy")


def _write_db(restore, db_path):
    restore.prepare_players()
    Config.DB_PATH = str(db_path)
    Config.IN_MEMORY = False

    db.init()
    conn = db.conn
    # The legacy achieve table has an incorrect foreign key on achieve_id.
    # The running server also leaves SQLite foreign-key enforcement disabled,
    # so keep the import consistent with the existing database contract.
    conn.execute("PRAGMA foreign_keys=OFF")
    _repair_achieve_schema(conn)
    conn.commit()
    conn.execute("BEGIN")
    try:
        # Write all known player labels first so foreign-key rows can refer to
        # both full accounts and players discovered only in a scene snapshot.
        imported_uids = []
        for uid, data in restore.players.items():
            if uid:
                _upsert_player(conn, uid, data)
                conn.execute(
                    "INSERT OR IGNORE INTO users (id, username, password, user_token) VALUES (?, ?, 'a', '')",
                    (uid, data.get("player_name", "")),
                )
                imported_uids.append(uid)

        # Imported accounts use the local default login password.  Normal
        # registrations keep the password supplied by the caller.
        if imported_uids:
            placeholders = ",".join("?" for _ in imported_uids)
            conn.execute(
                f"UPDATE users SET password='a' WHERE id IN ({placeholders}) OR id=1000000",
                tuple(imported_uids),
            )

        for (uid, cid), (_, character) in restore.characters.items():
            conn.execute(
                "INSERT OR REPLACE INTO characters (player_id, character_id, character_blob) VALUES (?, ?, ?)",
                (uid, cid, character.SerializeToString()),
            )

        for (uid, kind, key), (_, detail) in restore.items.items():
            table = "items_s" if kind == "instance" else "items"
            column = "instance_id" if kind == "instance" else "item_id"
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (player_id, {column}, item_detail_blob) VALUES (?, ?, ?)",
                (uid, key, detail.SerializeToString()),
            )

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
            current = {}
            for life_type, (_, value) in life_map.items():
                current[life_type] = value.SerializeToString()
            if current:
                conn.execute(
                    "INSERT OR REPLACE INTO life_info (player_id, life_blob) VALUES (?, ?)",
                    (uid, pickle.dumps(current)),
                )
        for uid, life_map in restore.life_skills.items():
            for life_type, (_, skills) in life_map.items():
                conn.execute(
                    "INSERT OR REPLACE INTO player_kv (player_id, ns, k, v) VALUES (?, 'life_skill', ?, ?)",
                    (uid, str(life_type), pickle.dumps(skills)),
                )

        for uid, (likes, access, furniture_num) in restore.garden_info.items():
            conn.execute(
                "INSERT OR REPLACE INTO garden_info (player_id, like_num, access_num, furniture_num, furniture_limit_num, is_open) VALUES (?, ?, ?, ?, 50000, 1)",
                (uid, likes, access, furniture_num),
            )
            if uid in restore.placements:
                conn.execute(
                    "INSERT OR REPLACE INTO player_kv (player_id, ns, k, v) VALUES (?, 'garden', 'placements', ?)",
                    (
                        uid,
                        json.dumps(
                            restore.placements[uid], separators=(",", ":")
                        ).encode(),
                    ),
                )

        for (scene_id, channel_uid), state in restore.scene_state.items():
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

        for chat_type, messages in restore.chat.items():
            raw = conn.execute(
                "SELECT v FROM player_kv WHERE player_id=0 AND ns='chat_history' AND k=?",
                (str(chat_type),),
            ).fetchone()
            existing = pickle.loads(raw[0]) if raw and raw[0] else []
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
            )[-MAX_CHAT:]
            conn.execute(
                "INSERT OR REPLACE INTO player_kv (player_id, ns, k, v) VALUES (0, 'chat_history', ?, ?)",
                (str(chat_type), pickle.dumps(result)),
            )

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

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        db.exit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cn-dir", type=Path, default=ROOT / "cap" / "cn")
    parser.add_argument("--db", type=Path, default=ROOT / "player.db")
    args = parser.parse_args()

    restore = CaptureRestore()
    zips = sorted(args.cn_dir.glob("*.zip"))
    pcaps = sorted(args.cn_dir.glob("*.pcapng"))
    if not zips and not pcaps:
        raise SystemExit(f"no capture artifacts found in {args.cn_dir}")

    # Collect every available label before converting scene/chat references.
    for archive in zips:
        for _, _, msg_id, body in _iter_zip(archive):
            if msg_id not in IDENTITY_IDS:
                continue
            name, message = _message(msg_id, body)
            if message is not None:
                restore.collect_identity(message)
    for pcap in pcaps:
        restore.collect_pcap_identities(pcap)

    for pcap in pcaps:
        restore.import_stream(_iter_pcap(pcap), priority=0)
    for archive in zips:
        restore.import_stream(_iter_zip(archive), priority=1)

    _write_db(restore, args.db)
    print(
        json.dumps(
            {
                "database": str(args.db),
                "players": len(restore.players),
                "characters": len(restore.characters),
                "items": len(restore.items),
                "mail_accounts": len(restore.mails),
                "garden_channels": len(restore.scene_state),
                "garden_furniture": sum(
                    len(s["furniture"]) for s in restore.scene_state.values()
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
