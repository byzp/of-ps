from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import GatherReq, GatherRsp, StatusCode, ItemDetail, PackNotice
import utils.db as db
from utils import dungeon_state, gather_state
from utils.res_loader import res
from utils.pb_create import make_item
from utils import achieve_track, item_mgr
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
                            item_t = next(
                                (row for row in rewards
                                 if bool(row.get("lucky")) == req.gather_item.is_lucky),
                                None,
                            )
                            if item_t is None:
                                item_t = next((row for row in rewards if not row.get("lucky")), None)
                            if item_t is None:
                                break
                            cnt += 1
                            lucky_cnt += int(bool(item_t.get("lucky")))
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
                            item = db.get_item_detail(
                                session.player_id, item_t["item_i_d"]
                            )
                            tmp1 = ItemDetail()
                            if not item:
                                make_item(
                                    item_t["item_i_d"], 0, session.player_id, tmp1
                                )
                            else:
                                tmp1.ParseFromString(item)
                            num_t = tmp1.main_item.base_item.num
                            item_mgr.mark_new_item(session.player_id, tmp1)
                            tmp1.main_item.base_item.num = item_t["count"]
                            rsp.items.add().CopyFrom(tmp1)
                            tmp1.main_item.base_item.num = num_t + item_t["count"]
                            rsp1.items.add().CopyFrom(tmp1)
                            db.set_item_detail(
                                session.player_id,
                                tmp1.SerializeToString(),
                                item_t["item_i_d"],
                                None,
                            )
                            db.add_life_craft_count(session.player_id, 6, item_t["item_i_d"], item_t["count"])
                            session.send(MsgId.GatherRsp, rsp, packet_id)
                            make_Achieve(session, item_t["item_i_d"])
                            achieve_track.report(
                                session,
                                "gather",
                                match=item_t["item_i_d"],
                                amount=item_t.get("count", 1),
                                wt=int(info.get("new_weapon_type", 0)),
                            )
                            session.send(MsgId.PackNotice, rsp1, 0)
                            return
        # 未命中任何采集点位配置: 回失败响应
        rsp.status = StatusCode.StatusCode_FAIL
        session.send(MsgId.GatherRsp, rsp, packet_id)
