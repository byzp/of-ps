import random

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GachaReq,
    GachaRsp,
    StatusCode,
    PackNotice,
    ItemDetail,
    EBagItemTag,
    Character,
)
from config import Config
import utils.db as db
from utils import achieve_track, character_shards, gacha_state, item_mgr, world_level
from utils.pb_create import _box_equipment_level


@packet_handler(MsgId.GachaReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GachaReq()
        req.ParseFromString(data)
        with gacha_state.player_lock(session.player_id), achieve_track.batch(session):
            self._draw(session, req, packet_id)

    def _draw(self, session, req, packet_id):
        rsp = GachaRsp(status=StatusCode.StatusCode_OK)
        current = gacha_state.banner(session.player_id, req.gacha_id)
        if current is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return
        info = current["info"]
        numeric_fields = (
            "method1_count", "consume_item1_i_d", "consume_item1_num",
            "method2_count", "consume_item2_i_d", "consume_item2_num",
        )
        if any(not isinstance(info.get(key, 0), (int, str)) for key in numeric_fields):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return
        draw_count = 1 if req.is_single else int(info.get("method2_count", 10))
        rsp.info.gacha_id = req.gacha_id
        rsp.info.gacha_times = draw_count
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        if req.is_single:
            cost_id = int(info.get("consume_item1_i_d", 0))
            cost_num = int(info.get("method1_count", 0)) * int(
                info.get("consume_item1_num", 0)
            )
            if current["fashion"] and not cost_id:
                # 4000 只有十连消耗配置，按配置中的每抽单价收取。
                batch_count = int(info.get("method2_count", 0))
                batch_cost = int(info.get("consume_item2_num", 0))
                if batch_count > 0 and batch_cost > 0 and batch_cost % batch_count == 0:
                    cost_id = int(info.get("consume_item2_i_d", 0))
                    cost_num = batch_cost // batch_count
        else:
            cost_id = int(info.get("consume_item2_i_d", 0))
            cost_num = int(info.get("consume_item2_num", 0))
        if not cost_id or cost_num <= 0 or draw_count <= 0:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return
        if not item_mgr.consume_items(
            session.player_id, [(cost_id, cost_num)], pack_notice=pack, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return

        for _ in range(draw_count):
            fixed_item = 0
            if (
                not Config.SKIP_QUESTS
                and req.gacha_id == 2000
                and req.is_single
                and db.get_total_gacha_num(session.player_id, 2000) == 0
            ):
                fixed_item = 102001
            reward = gacha_state.draw_item(
                session.player_id, req.gacha_id, current, fixed_item
            )
            meta = gacha_state.item_rows()[reward]
            duplicate = False
            if meta.get("new_bag_item_tag") == EBagItemTag.EBagItemTag_Card:
                item = rsp.items.add()
                owned = db.get_characters(session.player_id, reward)
                character = Character.FromString(owned[0]) if owned else None
                full_star = character is not None and character_shards.is_full_star(character)
                if full_star:
                    character_shards.convert_fragments(session.player_id, character, pack_notice=pack)
                    duplicate = True
                    item.main_item.item_id = reward
                    item.main_item.item_tag = EBagItemTag.EBagItemTag_Card
                    item.main_item.character.CopyFrom(character)
                else:
                    duplicate = item_mgr.grant_character(
                        session.player_id, reward, item, pack_notice=pack, repeat_num=3
                    )
                if duplicate and not full_star:
                    # 重复角色同步实际碎片；展示消息随后还原角色本体。
                    pack.items.add().CopyFrom(item)
                    fragment = item_mgr.display_item(item, 3)
                    item.Clear()
                    item.main_item.item_id = reward
                    item.main_item.item_tag = EBagItemTag.EBagItemTag_Card
                    item.main_item.character.ParseFromString(
                        db.get_characters(session.player_id, reward)[0]
                    )
                    # 碎片走“转化道具”；单抽界面只有两个副产物槽位，
                    # extras留给外观券和星尘，第三项会使Show_Item取到空组件。
                    item.transformed_item.add().CopyFrom(fragment.main_item)
            else:
                equipment_level = None
                if current["fashion"] and meta.get("new_bag_item_tag") == EBagItemTag.EBagItemTag_Weapon:
                    player_level, current_world = db.get_players_info(session.player_id, "level,world_level")
                    maximum = world_level.equipment_level_cap(current_world, player_level)
                    equipment_level = _box_equipment_level(reward, maximum)
                item_mgr.grant_single_item(
                    session.player_id, reward, rsp_items=rsp.items, pack_notice=pack,
                    equipment_level=equipment_level,
                )
                item = rsp.items[-1]
                duplicate = not item.main_item.is_new
            item.extra_quality = meta.get("quality", 0)
            bonuses = gacha_state.extra_rewards(
                reward, duplicate, item.main_item.character.star
            )
            bonus_gains = PackNotice()
            item_mgr.grant_items(
                session.player_id, bonuses, pack_notice=pack, session=session,
                rsp_items=bonus_gains.items,
            )
            for gain in bonus_gains.items:
                item.extras.add().CopyFrom(gain.main_item)
            if (
                meta.get("new_bag_item_tag") == EBagItemTag.EBagItemTag_Card
                and not duplicate
            ):
                # 沿用教程首抽原有回包：品质及附赠填完后再同步完整角色。
                pack.items.add().CopyFrom(item)
            db.add_gacha_record(session.player_id, req.gacha_id, reward)

        chance = Config.GACHA_WISH_FRAGMENT_CHANCE
        if chance > 0:
            fragments = sum(random.random() < chance for _ in range(draw_count))
            if fragments:
                # 单抽的副产物槽位仅有两个；慰劳品通过背包通知同步。
                item_mgr.grant_items(
                    session.player_id, [(Config.WISH_FRAGMENT_ITEM_ID, fragments)],
                    pack_notice=pack, session=session,
                )

        # 客户端的标记列表会按类型、品质排序，逐个揭晓却读取回包原序。
        # 在记录实际抽取顺序后统一展示顺序，避免金色标记对应到普通物品。
        first_tag = (
            EBagItemTag.EBagItemTag_Fashion
            if current["fashion"] else EBagItemTag.EBagItemTag_Card
        )
        rsp.items.sort(
            key=lambda item: (item.main_item.item_tag == first_tag, item.extra_quality),
            reverse=True,
        )
        gacha_state.fill_info(session.player_id, req.gacha_id, info, rsp.info)
        rsp.info.gacha_times = draw_count
        session.send(MsgId.GachaRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, pack, 0)
        achieve_track.report(session, "gacha", amount=draw_count)
