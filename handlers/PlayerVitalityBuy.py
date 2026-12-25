from config import Config
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PlayerVitalityBuyReq,
    PlayerVitalityBuyRsp,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from utils import refresh
from utils import achieve_track


@packet_handler(MsgId.PlayerVitalityBuyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayerVitalityBuyReq()
        req.ParseFromString(data)

        rsp = PlayerVitalityBuyRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 当日购买次数持久化(purchase_counts 按游戏日区分)
        day = str(refresh.day_index())
        times = int(db.get_purchase_count(session.player_id, 'vitality', int(day)) or 0)

        # 先读体力, 已满时不扣星石直接失败
        if item_mgr.resource_full(session.player_id, Config.VITALITY_ITEM_ID):
            rsp.status = StatusCode.StatusCode_VITALITY_FULL
            rsp.vitality_buy_num = times
            session.send(MsgId.PlayerVitalityBuyRsp, rsp, packet_id)  # 1623,1624
            return

        tiers = Config.PLAYER_VITALITY_BUY_TIERS
        currency_id, cost, add = tiers[min(times, len(tiers) - 1)]

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK

        if not item_mgr.consume_items(
            session.player_id,
            [(currency_id, cost)],
            pack_notice=rsp1,
            session=session,
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            rsp.vitality_buy_num = times
            session.send(MsgId.PlayerVitalityBuyRsp, rsp, packet_id)  # 1623,1624
            return

        # 增加体力(按等级上限封顶, 封顶发放走 player_lock 后直读 db)
        item = item_mgr.grant_resource(
            session.player_id, Config.VITALITY_ITEM_ID, add,
            session=session,
        )
        rsp.items.add().CopyFrom(item)
        rsp1.items.add().CopyFrom(item)

        rsp.vitality_buy_num = db.add_purchase_count(session.player_id, 'vitality', int(day), 1)

        achieve_track.report(session, "vitality_restore")

        session.send(MsgId.PlayerVitalityBuyRsp, rsp, packet_id)  # 购买体力 1623 1624
        session.send(MsgId.PackNotice, rsp1, 0)
