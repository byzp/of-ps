from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    CharacterSkillLevelUpReq,
    CharacterSkillLevelUpRsp,
    Character,
    PackNotice,
    StatusCode,
)
import utils.db as db
from utils import item_mgr
from utils.res_loader import res, find_row
from utils import achieve_track


def _skill_levels(char_id, skill_id):
    character_cfg = next(
        (
            row
            for row in res.get("Character", {}).get("character", {}).get("datas", ())
            if isinstance(row, dict) and row.get("i_d") == char_id
        ),
        None,
    )
    if not character_cfg:
        return None
    available = []
    for key in ("spell_i_ds", "ex_spell_i_ds"):
        ids = character_cfg.get(key, ())
        if isinstance(ids, (list, tuple)):
            available.extend(ids)
    if skill_id not in available:
        return None
    spell = find_row("Spell", "spell_info", skill_id)
    levels = spell.get("spell_configure_items") if spell else None
    if not isinstance(levels, (list, tuple)) or not levels:
        return None
    return levels


@packet_handler(MsgId.CharacterSkillLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterSkillLevelUpReq()
        rsp = CharacterSkillLevelUpRsp()
        req.ParseFromString(data)

        rsp.status = StatusCode.StatusCode_OK
        rsp.char_id = req.char_id

        # 角色需已拥有
        characters = db.get_characters(session.player_id, req.char_id)
        if not characters:
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        levels = _skill_levels(req.char_id, req.skill_id)
        if levels is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        character = Character()
        character.ParseFromString(characters[0])
        saved_level = next(
            (
                skill.skill_level
                for skill in character.character_skill_list
                if skill.skill_id == req.skill_id
            ),
            1,
        )
        cur_level = max(1, saved_level)
        max_level = max(
            row.get("level", 0)
            for row in levels
            if isinstance(row, dict) and isinstance(row.get("level"), (int, str))
        )
        if cur_level >= max_level:
            rsp.status = StatusCode.StatusCode_CharacterSkillLvIsMax
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        current = next(
            (row for row in levels if row.get("level") == cur_level),
            None,
        )
        cost_id = current.get("cost_i_d") if current else None
        cost_cfg = (
            find_row("Spell", "spell_level_up_info", cost_id) if cost_id else None
        )
        groups = cost_cfg.get("spell_level_up_info_item") if cost_cfg else None
        if not isinstance(groups, (list, tuple)) or not groups:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return
        item_ids = groups[0].get("item_i_d")
        item_nums = groups[0].get("num")
        if (
            not isinstance(item_ids, (list, tuple))
            or not isinstance(item_nums, (list, tuple))
            or len(item_ids) != len(item_nums)
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return
        cost_list = [
            (int(item_id), int(num))
            for item_id, num in zip(item_ids, item_nums)
        ]

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        if cost_list and not item_mgr.consume_items(
            session.player_id, cost_list, pack_notice=rsp1, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        new_level = cur_level + 1
        skill_found = False
        for skill in character.character_skill_list:
            if skill.skill_id == req.skill_id:
                skill.skill_level = new_level
                skill_found = True
                break
        if not skill_found:
            character.character_skill_list.add(
                skill_id=req.skill_id, skill_level=new_level
            )
        db.set_character(
            session.player_id, req.char_id, character.SerializeToString()
        )
        rsp.skill.skill_id = req.skill_id
        rsp.skill.skill_level = new_level

        session.send(
            MsgId.CharacterSkillLevelUpRsp, rsp, packet_id
        )  # 角色技能升级 1035 1036
        # 成就: 升级角色技能(必杀技一并计入, 服务端无技能类别字段; 事件层归族)
        achieve_track.report(session, "skill_up")
        if rsp1.items:
            session.send(MsgId.PackNotice, rsp1, 0)
