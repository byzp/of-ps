from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import GatherReq, GatherRsp, StatusCode, PackNotice
import utils.db as db
from utils import dungeon_state, gather_state
from utils.res_loader import res
from utils import achieve_track, item_mgr, life_rewards
from utils.pb_create import make_Achieve


@packet_handler(MsgId.GatherReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = GatherReq()
        req.ParseFromString(data)

        rsp = GatherRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.index = req.gather_item.index
        rsp.item_level = 1

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        for data in res.get("Gather", {}).get("gather", {}).get("datas", []):
            for info in data["gather_group_info"]:
                if info["reward"] == req.gather_item.reward:
                    gather_type, col, lucky_col = Config.GATHER_LIMIT_FIELDS[
                        info["new_weapon_type"]
                    ]
                    rule = gather_state.rule(session)
                    limit = int(rule.get(col, 0) or 0)
                    cnt, lucky_cnt = gather_state.counts(
                        session, gather_type, col, lucky_col
                    )
                    if limit and cnt >= limit:
                        rsp.status = StatusCode.StatusCode_GATHER_LIMIT
                        session.send(MsgId.GatherRsp, rsp, packet_id)
                        return
                    for gather_reward in (
                        res.get("Gather", {}).get("gather_reward", {}).get("datas", [])
                    ):
                        if gather_reward["i_d"] == info["reward"]:
                            rewards = gather_reward["gather_reward_group_info"]
                            if not isinstance(rewards, (list, tuple)):
                                break
                            products = [row for row in rewards if isinstance(row, dict)
                                        and bool(row.get("lucky")) == req.gather_item.is_lucky]
                            if not products:
                                products = [row for row in rewards if isinstance(row, dict)
                                            and not row.get("lucky")]
                            if not products:
                                break
                            cnt += 1
                            lucky_cnt += int(any(row.get("lucky") for row in products))
                            gather_state.save_counts(
                                session, gather_type, col, lucky_col, cnt, lucky_cnt
                            )
                            resource = gather_state.resource_config(session)
                            rsp.group_gather_limit.gather_group_id = (
                                session.dungeon_gather_group if resource else 0
                            )
                            gather_limit = gather_state.limit(gather_type, cnt, lucky_cnt)
                            rsp.group_gather_limit.gather_limit.CopyFrom(gather_limit)
                            rsp.scene_gather_limit.scene_id = (
                                resource["scene_i_d"] if resource else session.scene_id
                            )
                            rsp.scene_gather_limit.gather_limits.add().CopyFrom(gather_limit)
                            for item_t in products:
                                item_mgr.grant_single_item(
                                    session.player_id, item_t["item_i_d"], item_t["count"],
                                    rsp_items=rsp.items, pack_notice=rsp1, session=session,
                                )
                                db.add_life_craft_count(session.player_id, 6, item_t["item_i_d"], item_t["count"])
                            life_rewards.grant_success_bonus(
                                session, sum(row["count"] for row in products),
                                pack_notice=rsp1, rsp_items=rsp.items,
                            )
                            session.send(MsgId.GatherRsp, rsp, packet_id)
                            for item_t in products:
                                make_Achieve(session, item_t["item_i_d"])
                            achieve_track.report(
                                session,
                                "gather",
                                match=products[0]["item_i_d"],
                                amount=products[0]["count"],
                                wt=int(info.get("new_weapon_type", 0)),
                                products=[(row["item_i_d"], row["count"]) for row in products],
                            )
                            session.send(MsgId.PackNotice, rsp1, 0)
                            return
        # 未命中任何采集点位配置: 回失败响应
        rsp.status = StatusCode.StatusCode_FAIL
        session.send(MsgId.GatherRsp, rsp, packet_id)
