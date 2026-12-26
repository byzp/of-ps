from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    CollectingReq,
    CollectingRsp,
    PackNotice,
    StatusCode,
    RewardStatus,
    PBCollectionRewardData,
)

import utils.db as db
from utils.res_loader import res
from utils import achieve_track
from utils import collection_state, item_mgr
from utils.reward_resolver import resolve_reward

"""
# 图鉴收集 1741 1742(官方抓包 pack0/pack1 实锤)
回包 collections 仅在 OK 时输出一条: {type, item_map{本次条目}, level};
level/exp 按当前场景的 Level 收藏等级表折算，不能直接使用收藏总数。
item_map.status: 仅 type 8/9 收集时即置 Reward(953/16 样本全 Reward),
其余类型(1,2,3,6...)不填状态(NotReward), 由 CollectionReward 领奖链路置位。
重复拾取回传已保存的收藏状态，不重复发奖或推进成就。
"""


@packet_handler(MsgId.CollectingReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with db.player_scope(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = CollectingReq()
        req.ParseFromString(data)

        rsp = CollectingRsp()

        collection_type = 0
        for collection_t in res["CollectionItem"]["collection_item"]["datas"]:
            if collection_t["i_d"] == req.item_id:
                collection_type = collection_t["new_collection_type"]
                break
        if not collection_type:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.CollectingRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK

        existing = db.get_collection(session.player_id, req.item_id)
        if existing:
            collection = rsp.collections.add(type=existing[0])
            item = PBCollectionRewardData.FromString(existing[1])
            collection.item_map[req.item_id].CopyFrom(item)
            collected = collection_state.scene_items(session.player_id, session.scene_id)
            collection_state.fill_progress(
                collection, session.scene_id, len(collected.get(collection.type, ()))
            )
            session.send(MsgId.CollectingRsp, rsp, packet_id)
            return

        collection = rsp.collections.add()
        collection.type = collection_type
        collection.item_map[req.item_id].item_id = req.item_id
        if collection_type in Config.COLLECTING_AUTO_REWARD_TYPES:
            collection.item_map[req.item_id].status = RewardStatus.Reward
        db.set_collection(
            session.player_id,
            req.item_id,
            collection_type,
            collection.item_map[req.item_id].SerializeToString(),
        )
        collected = collection_state.scene_items(session.player_id, session.scene_id)
        collection_state.fill_progress(
            collection, session.scene_id, len(collected.get(collection_type, ()))
        )

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK

        # 成就计数: 按 collection 子类归因到当前世界(见 utils/achieve_track)
        # 水晶为type 8；其他未具名类型仍推进场景探索度。
        with achieve_track.batch(session):
            # 点位 ID 只写收藏状态，不能作为获得物品发回客户端。
            rewards = ()
            if collection_type == 8:
                rewards = Config.COLLECTING_CRYSTAL_REWARDS
            elif collection_type == 9:
                source = next(
                    (row for row in res["CollectionItem"]["collect_item_photo_item"]["datas"]
                     if row["i_d"] == req.item_id), None,
                )
                if source is not None:
                    level = db.get_players_info(session.player_id, "level")
                    rewards = resolve_reward(source.get("reward_i_d"), level[0] if level else 0)
            item_mgr.grant_items(
                session.player_id, rewards, rsp_items=rsp.items,
                pack_notice=rsp1, session=session,
            )
            sub = Config.COLL_TYPE_TO_SUB.get(collection_type)
            if sub:
                achieve_track.collection(session, sub, coll_type=collection_type)
            else:
                achieve_track.explore_collect(session, collection_type)
            # 成就: 找回[指定收藏品]
            achieve_track.report(session, "collect", match=req.item_id)
            session.send(MsgId.CollectingRsp, rsp, packet_id)
            if len(rsp1.items):
                session.send(MsgId.PackNotice, rsp1, 0)
