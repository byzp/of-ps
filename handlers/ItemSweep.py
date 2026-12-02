from config import Config
from utils import achieve_track

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import ItemSweepReq, ItemSweepRsp, StatusCode, PackNotice

import utils.db as db
from utils.res_loader import res
from utils import item_mgr


def _quick_cfg(item_id, player_level):
    """QuickObtaining.json quick_obtaining: 按物品 id 查速刷条目,
    quick_obtaining_item 按 player_level 分档, 取 <= 玩家等级的最高档。
    返回包含单次产量、体力消耗和星石消耗的配置，或 None。"""
    entries = None
    for e in (
        res.get("QuickObtaining", {})
        .get("quick_obtaining", {})
        .get("datas", ())
    ):
        if e.get("i_d") != item_id:
            continue
        entries = e.get("quick_obtaining_item")
        break
    if entries is None:
        entries = Config.QUICK_OBTAINING_SKILL_UPGRADE.get(item_id)
    if not isinstance(entries, (list, tuple)) or not entries:
        return None
    picked = None
    for entry in entries:
        lv = entry.get("player_level", 1)
        if lv <= player_level and (
            picked is None or lv > picked.get("player_level", 1)
        ):
            picked = entry
    if picked is None:
        picked = entries[0]  # 低于最低档时按最低档
    return picked


@packet_handler(MsgId.ItemSweepReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ItemSweepReq()
        req.ParseFromString(data)

        rsp = ItemSweepRsp()
        rsp.status = StatusCode.StatusCode_OK

        count = req.count
        if not req.item_id or count <= 0:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return

        player_level = db.get_players_info(session.player_id, "level")[0]
        cfg = _quick_cfg(req.item_id, player_level)
        if not cfg:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return

        per_round = cfg.get("num", 0)
        if not per_round or count % per_round:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return
        rounds = count // per_round
        gain = count
        # 客户端确认支付后才发请求；is_sweep 区分体力与星石，不表示预览。
        cost_id = (
            Config.VITALITY_ITEM_ID
            if req.is_sweep
            else Config.QUICK_OBTAINING_CURRENCY_ITEM_ID
        )
        cost_field = "need_vitality" if req.is_sweep else "need_specialcurrency"
        per_cost = cfg.get(cost_field, 0)
        if per_cost <= 0:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)
            return
        cost = per_cost * rounds
        gain_exp = cost * Config.EXP_PER_VITALITY if req.is_sweep else 0
        costs = [(cost_id, cost)]

        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK
        if not item_mgr.consume_items(
            session.player_id,
            costs,
            pack_notice=notice,
            session=session,
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return
        reward_list = [(req.item_id, gain)]
        if gain_exp > 0:
            reward_list.append((1, gain_exp))

        with achieve_track.batch(session):
            item_mgr.grant_items(
                session.player_id,
                reward_list,
                rsp_items=rsp.rewards,
                pack_notice=notice,
                session=session,
            )
            # 获取界面在响应回调中读取背包，必须先同步库存总量。
            if len(notice.items):
                session.send(MsgId.PackNotice, notice, 0)  # 1400
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
