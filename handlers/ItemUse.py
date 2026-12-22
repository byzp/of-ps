import random
import time

from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    EBagItemTag,
    ItemUseReq,
    ItemUseRsp,
    ItemDetail,
    LifeBaseInfo,
    LifeProficiencyNotice,
    LifeType,
    PackNotice,
    PlayerBuffNotice as _PBN,
    SceneActionType,
    ServerSceneSyncDataNotice,
    StatusCode,
)
import utils.db as db
from utils import achieve_track, action_unlock, boss_rush_state, global_buff
from utils import item_mgr, life_achieve, life_skill_store
from utils.dungeon_reward import dungeon_config
from utils.res_loader import res
from server import scene_data


@packet_handler(MsgId.ItemUseReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        # 一次使用动作只构造一份成就帧(eat/stamina/gain 多路计数合并)
        with db.player_scope(session.player_id), achieve_track.batch(session):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = ItemUseReq()
        req.ParseFromString(data)

        rsp = ItemUseRsp()
        rsp.status = StatusCode.StatusCode_OK

        if req.num <= 0:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ItemUseRsp, rsp, packet_id)
            return

        if req.item_id in Config.BOSS_RUSH_SUPPLY_BOX_POOLS:
            self._open_boss_rush_box(session, req, rsp, packet_id)
            return

        # 客户端以此ID请求DungeonView；当前所在副本不是钥匙的目标空间。
        if req.item_id in Config.TELEPORT_KEY_DUNGEONS:
            destinations = [
                dungeon_id for dungeon_id in Config.TELEPORT_KEY_DUNGEONS[req.item_id]
                if dungeon_config(dungeon_id)
            ]
            if not destinations:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.ItemUseRsp, rsp, packet_id)
                return
            rsp.dungeon_id = random.choice(destinations)

        item = db.get_item_detail(session.player_id, req.item_id)
        if not item:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.ItemUseRsp, rsp, packet_id)
            return
        else:
            item_use = ItemDetail()
            item_use.ParseFromString(item)
            if item_use.main_item.base_item.num >= req.num:
                item_use.main_item.base_item.num -= req.num
                rsp1 = PackNotice()
                rsp1.status = StatusCode.StatusCode_OK
                rsp1.items.add().CopyFrom(item_use)
                db.set_item_detail(
                    session.player_id, item_use.SerializeToString(), req.item_id, None
                )
            else:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.ItemUseRsp, rsp, packet_id)
                return

        # 成就: 吃任意食物75(Item.new_bag_item_tag==EBagItemTag_Food);
        # 使用体力/精力药剂计入消耗(80/81)
        _tag = next(
            (
                e.get("new_bag_item_tag")
                for e in res["Item"]["item"]["datas"]
                if isinstance(e, dict) and e.get("i_d") == req.item_id
            ),
            None,
        )
        if _tag == EBagItemTag.EBagItemTag_Food:
            self._taste_food(session, req.num)
            # 料理效果(Cooking.cook_affect): 推送 LIFE 类 Buff 并持久化到期时间

            _affect = next(
                (
                    a
                    for a in res["Cooking"]["cook_affect"]["datas"]
                    if isinstance(a, dict) and a.get("i_d") == req.item_id
                ),
                None,
            )
            if _affect and _affect.get("buff_i_d"):
                _buff_id = int(_affect["buff_i_d"])
                _dur = int(_affect.get("food_effect_type_param", 0) or 0)
                effects = life_skill_store.active_effects(session.player_id, LifeType.LIFE_TYPE_Cooking)
                _dur = int(_dur * (1 + max(0, effects.get(2, (0, 0))[0])))
                _end = int(time.time()) + _dur
                db.extend_buff(session.player_id, "life", _buff_id, _end)

                _n = _PBN()
                _n.status = StatusCode.StatusCode_OK
                _pb = _n.player_buffs.add()
                _pb.system_type = 2  # BuffSystemType_LIFE
                _b = _pb.buff_lst.add()
                _b.buff_id = _buff_id
                _b.end_time = _end
                session.send(MsgId.PlayerBuffNotice, _n, 0)
        elif req.item_id == 10:
            achieve_track.report(session, "stamina_drink", amount=req.num)
        elif req.item_id == 11:
            achieve_track.report(session, "energy_drink", amount=req.num)

        global_buff_data = global_buff.apply_item(
            session.player_id, req.item_id, req.num
        )
        if global_buff_data is not None:
            buff_id, end_time = global_buff_data
            if buff_id not in session.scene_player.global_buff_ids:
                session.scene_player.global_buff_ids.append(buff_id)
            notice = _PBN(status=StatusCode.StatusCode_OK)
            player_buff = notice.player_buffs.add()
            player_buff.system_type = 1
            buff = player_buff.buff_lst.add()
            buff.buff_id = buff_id
            buff.end_time = end_time
            session.send(MsgId.PlayerBuffNotice, notice, 0)

            scene_notice = ServerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
            data_notice = scene_notice.data.add()
            data_notice.player_id = session.player_id
            server_data = data_notice.server_data.add()
            server_data.action_type = SceneActionType.SceneActionType_ADD_GOLBAL_BUFF
            server_data.player.CopyFrom(session.scene_player)
            scene_data.up_scene_action(session.scene_id, session.channel_id, scene_notice)

        if _tag == 32:
            _relate = next(
                (
                    e.get("relate_i_d", 0)
                    for e in res["Item"]["item"]["datas"]
                    if isinstance(e, dict) and e.get("i_d") == req.item_id
                ),
                0,
            )
            if _relate and req.num > 0:
                item_mgr.grant_items(
                    session.player_id,
                    [(10, int(_relate) * req.num)],
                    pack_notice=rsp1,
                    rsp_items=rsp.items,
                    session=session,
                )
                achieve_track.report(session, "vitality_restore", amount=req.num)
        elif _tag == 35:
            _relate = next(
                (
                    e.get("relate_i_d", 0)
                    for e in res["Item"]["item"]["datas"]
                    if isinstance(e, dict) and e.get("i_d") == req.item_id
                ),
                0,
            )
            if _relate and req.num > 0:
                item_mgr.grant_items(
                    session.player_id,
                    [(11, int(_relate) * req.num)],
                    pack_notice=rsp1,
                    rsp_items=rsp.items,
                    session=session,
                )
                achieve_track.report(session, "energy_restore", amount=req.num)

        # 互动道具(Expression.catcher: need_item_i_d -> action_i_d,
        # new_bag_item_tag=55): 使用后学习动作，与 ActionStudy 同存储。
        catcher = next(
            (
                e
                for e in res["Expression"]["catcher"]["datas"]
                if isinstance(e, dict) and e.get("need_item_i_d") == req.item_id
            ),
            None,
        )
        if catcher:

            action_unlock.learn_action(session, catcher["action_i_d"])
            achieve_track.report(session, "use_interact_item")

        for data in res.get("Reward", {}).get("reward_pool", {}).get("datas", []):
            if data["i_d"] == req.item_id:
                # 奖励发放走实例安全入口(武器/映像等实例类单独落库)
                rp = []
                for reward_pool in data["reward_pool_group"]:
                    rp.append(reward_pool["reward_pool_group_i_d"])
                for item_pool in (
                    res.get("Reward", {}).get("reward_item_pool", {}).get("datas", [])
                ):
                    if item_pool["i_d"] in rp:
                        for item in item_pool["reward_item_pool_group"]:
                            r_num = random.randint(
                                item["item_min_count"], item["item_max_count"]
                            )
                            item_mgr.grant_single_item(
                                session.player_id,
                                item["item_i_d"],
                                num=r_num,
                                pack_notice=rsp1,
                                rsp_items=rsp.items,
                            )
        session.send(
            MsgId.ItemUseRsp, rsp, packet_id
        )  # 一些测试物品可能没有奖励池,不能放到循环内
        session.send(MsgId.PackNotice, rsp1, 0)

    def _taste_food(self, session, amount):
        """品尝料理与烹饪共用本级任务进度、完成上限和熟练度结算。"""
        life_type = LifeType.LIFE_TYPE_Cooking
        info = LifeBaseInfo(life_type=life_type, level=1)
        blob = db.get_life(session.player_id, life_type)
        if blob:
            info.ParseFromString(blob)
        conditions = life_achieve.proficiency_conditions(life_type, max(1, info.level))
        previous = life_achieve.proficiency_snapshot(session.player_id, conditions)
        achieve_track.report(session, "eat_food", amount=amount)
        gain = life_achieve.proficiency_gain(session.player_id, conditions, previous)
        if gain:
            info.proficiency_value += gain
            db.set_life(session.player_id, life_type, info.SerializeToString())
            notice = LifeProficiencyNotice(status=StatusCode.StatusCode_OK)
            notice.life_proficiency.life_type = life_type
            notice.life_proficiency.proficiency_value = info.proficiency_value
            session.send(MsgId.LifeProficiencyNotice, notice, 0)
        life_achieve.notify(session, life_type, previous)

    def _open_boss_rush_box(self, session, req, rsp, packet_id):
        if req.num <= 0:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ItemUseRsp, rsp, packet_id)
            return
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        with item_mgr.player_lock(session.player_id):
            if item_mgr.get_num(session.player_id, req.item_id) < req.num:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.ItemUseRsp, rsp, packet_id)
                return
            rewards = boss_rush_state.make_supply_box_rewards(
                session.player_id, req.item_id, req.num,
            )
            if not rewards:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.ItemUseRsp, rsp, packet_id)
                return
            if not item_mgr.consume_items(
                session.player_id, [(req.item_id, req.num)], pack_notice=pack,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.ItemUseRsp, rsp, packet_id)
                return
            item_mgr.pickup_rewards(session, rewards, rsp.items, pack, to_inventory=True)
        session.send(MsgId.ItemUseRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, pack, 0)
