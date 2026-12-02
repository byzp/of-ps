from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PosterStarUpReq,
    PosterStarUpRsp,
    StatusCode,
    ItemDetail,
    PackNotice,
    EBagItemTag,
    Character,
)

import utils.db as db
from utils import achieve_track, character_equipment
from utils.res_loader import res


@packet_handler(MsgId.PosterStarUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PosterStarUpReq()
        req.ParseFromString(data)

        rsp = PosterStarUpRsp()
        rsp.status = StatusCode.StatusCode_OK

        if not req.poster_instance_id:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.PosterStarUpRsp, rsp, packet_id)
            return
        poster_b = db.get_item_detail(session.player_id, None, req.poster_instance_id)
        if not poster_b:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PosterStarUpRsp, rsp, packet_id)
            return
        poster = ItemDetail()
        poster.ParseFromString(poster_b)
        if poster.main_item.item_tag != EBagItemTag.EBagItemTag_Poster:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.PosterStarUpRsp, rsp, packet_id)
            return

        # 消耗同名映像升星, 每消耗一张 +1 星
        # 材料校验: 必须是映像、与目标同名、且未被角色佩戴
        poster_cfg = next(
            (
                row
                for row in res["Poster"]["poster"]["datas"]
                if row.get("i_d") == poster.main_item.poster.poster_id
            ),
            None,
        )
        property_id = poster_cfg.get("property_i_d") if poster_cfg else None
        property_cfg = next(
            (
                row
                for row in res["Poster"]["poster_property"]["datas"]
                if row.get("i_d") == property_id
            ),
            None,
        )
        star_groups = (
            property_cfg.get("poster_property_group_info") if property_cfg else None
        )
        if not isinstance(star_groups, (list, tuple)) or not star_groups:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.PosterStarUpRsp, rsp, packet_id)
            return
        max_star = max(group.get("star", 0) for group in star_groups)
        cur_star = poster.main_item.poster.star
        if cur_star >= max_star:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.PosterStarUpRsp, rsp, packet_id)
            return

        remaining = max_star - cur_star
        characters = [Character.FromString(blob) for blob in db.get_characters(session.player_id)]
        equipped = {
            slot.poster_id
            for character in characters
            for preset in character.equipment_presets
            if preset.preset_index == character.in_use_equipment_preset_index
            for slot in preset.posters if slot.poster_id
        }
        valid_ids = []
        seen_ids = set()
        materials = db.get_instance_items(session.player_id, req.cost_poster_instance_id)
        for cost_id in req.cost_poster_instance_id:
            if cost_id == req.poster_instance_id or cost_id in seen_ids:
                continue
            seen_ids.add(cost_id)
            cost_b = materials.get(cost_id)
            if not cost_b:
                continue
            cost_item = ItemDetail()
            cost_item.ParseFromString(cost_b)
            if cost_item.main_item.item_tag != EBagItemTag.EBagItemTag_Poster:
                continue
            if (
                cost_item.main_item.poster.poster_id
                != poster.main_item.poster.poster_id
            ):
                continue
            if cost_item.main_item.poster.wearer_id or cost_id in equipped:
                continue
            valid_ids.append(cost_id)
            if len(valid_ids) == remaining:
                break
        if not valid_ids:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PosterStarUpRsp, rsp, packet_id)
            return

        db.delete_instance_items(session.player_id, valid_ids)
        cost_num = len(valid_ids)

        poster.main_item.poster.star = min(
            poster.main_item.poster.star + cost_num, max_star
        )
        db.set_item_detail(
            session.player_id, poster.SerializeToString(), None, req.poster_instance_id
        )

        rsp.poster_instance_id = req.poster_instance_id
        rsp.cost_poster_instance_id.extend(valid_ids)  # 只回填真正被消耗的材料
        rsp.star = poster.main_item.poster.star

        # 材料可能被未启用的方案引用；消耗后清空引用并保留三个栏位。
        for character in characters:
            changed = False
            for cost_id in valid_ids:
                changed = character_equipment.clear_reference(character, "poster", cost_id) or changed
            if changed:
                db.set_character(session.player_id, character.character_id, character.SerializeToString())
                rsp.character.add().CopyFrom(character)

        # 若映像已被角色佩戴, 一并返回该角色
        wearer_id = poster.main_item.poster.wearer_id
        if wearer_id:
            chr_b = db.get_characters(session.player_id, wearer_id)
            if chr_b and not any(c.character_id == wearer_id for c in rsp.character):
                rsp.character.add().ParseFromString(chr_b[0])

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        rsp1.items.add().CopyFrom(poster)

        # 成就: 映像升星
        achieve_track.report(session, "poster_starup")
        session.send(MsgId.PosterStarUpRsp, rsp, packet_id)  # 1421,1422
        session.send(MsgId.PackNotice, rsp1, 0)
