from config import Config
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    BuyGameCoinReq,
    BuyGameCoinRsp,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils import item_mgr, game_coin


@packet_handler(MsgId.BuyGameCoinReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = BuyGameCoinReq()
        req.ParseFromString(data)

        rsp = BuyGameCoinRsp()
        rsp.status = StatusCode.StatusCode_OK

        currency_id, cost_per, coin_per = Config.GAME_COIN_BUY
        buy_count = req.buy_count if req.buy_count > 0 else 1
        now = int(time.time())
        player_id = session.player_id

        coin_item = game_coin.recover(player_id, now=now)

        # 超过 GameCoinMax 的部分不允许购买(恢复与购买都以持有上限为界)
        if item_mgr.resource_full(player_id, Config.GAME_COIN_ITEM_ID, coin_item):
            rsp.status = StatusCode.StatusCode_FAIL  # 已达 GameCoinMax 持有上限
            rsp.item_details.add().CopyFrom(coin_item)
            session.send(MsgId.BuyGameCoinRsp, rsp, packet_id)  # 2531,2532
            return
        # 购买份数按剩余空间截断
        buy_count = item_mgr.fitting_count(player_id, Config.GAME_COIN_ITEM_ID, buy_count, coin_per)

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK

        # 扣星石(GameCoinBuy 档位, 不足回 ITEM_NOT_ENOUGH)
        cost = cost_per * buy_count
        if not item_mgr.consume_items(
            player_id, [(currency_id, cost)], pack_notice=rsp1, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.BuyGameCoinRsp, rsp, packet_id)  # 2531,2532
            return
        for detail in rsp1.items:
            rsp.item_details.add().CopyFrom(detail)

        coin_item = item_mgr.grant_resource(
            player_id, Config.GAME_COIN_ITEM_ID, coin_per * buy_count,
            session=session,
        )
        if item_mgr.resource_full(player_id, Config.GAME_COIN_ITEM_ID, coin_item):
            db.set_game_coin_recover_time(player_id, now)
        rsp.item_details.add().CopyFrom(coin_item)
        rsp1.items.add().CopyFrom(coin_item)

        session.send(MsgId.BuyGameCoinRsp, rsp, packet_id)  # 购买游戏币 2531 2532
        session.send(MsgId.PackNotice, rsp1, 0)
