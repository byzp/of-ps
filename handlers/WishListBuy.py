from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    WishListBuyReq,
    WishListBuyRsp,
    WishListBuyNotice,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from server.scene_data import get_session
from network.remote_link import is_remote_player_id
from server import social_service


@packet_handler(MsgId.WishListBuyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = WishListBuyReq()
        req.ParseFromString(data)

        rsp = WishListBuyRsp()
        rsp.player_id = req.player_id
        rsp.info.CopyFrom(req.info)

        target_player_id = req.player_id
        shop_id = req.info.shop_id
        grid_id = req.info.grid_id

        # ShopBuy 的简化版: 扣自己的货币, 把商品发给心愿单好友
        buyer_notice = PackNotice()  # 通知买家货币变化
        buyer_notice.status = StatusCode.StatusCode_OK
        target_notice = PackNotice()  # 通知受赠好友背包变化
        target_notice.status = StatusCode.StatusCode_OK

        found = False
        pool_id = 0
        costs = []
        rewards = []
        for grid in res["Shop"]["grid"]["datas"]:
            if grid.get("i_d") != shop_id:
                continue
            for grid_item in grid.get("items", []):
                if grid_item.get("grid_i_d") != grid_id:
                    continue
                for pool in res["Shop"]["pool"]["datas"]:
                    if pool.get("i_d") != grid_item.get("shop_pool_i_d"):
                        continue
                    found = True
                    pool_id = pool["i_d"]
                    for item_pool in pool.get("items", []):
                        for currency in item_pool.get("shop_currency_item", []):
                            costs.append((currency.get("currency_i_d", 101), currency["price"]))
                        rewards.append((item_pool["item_i_d"], item_pool.get("item_num", 1)))

        if not found:
            rsp.status = StatusCode.StatusCode_WISH_LIST_SHOP_ERR
            session.send(MsgId.WishListBuyRsp, rsp, packet_id)
            return

        if is_remote_player_id(target_player_id):
            # 跨服好友：先向对方服确认心愿单仍包含该商品，再扣买家货币并远程发奖。
            status, remote_wish = social_service.fetch_remote_wish_list(
                session.player_id, target_player_id
            )
            if status != StatusCode.StatusCode_OK or remote_wish is None:
                rsp.status = status
                session.send(MsgId.WishListBuyRsp, rsp, packet_id)
                return
            if not any(
                entry.shop_id == shop_id and entry.grid_id == grid_id
                for entry in remote_wish.wish_list
            ):
                rsp.status = StatusCode.StatusCode_WISH_LIST_NOT_EXIST
                session.send(MsgId.WishListBuyRsp, rsp, packet_id)
                return
            if not item_mgr.consume_items(
                session.player_id, costs, pack_notice=buyer_notice, session=session
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.WishListBuyRsp, rsp, packet_id)
                return
            gift_status = social_service.gift_wish_remote(
                session, target_player_id, shop_id, grid_id, pool_id, rewards
            )
            if gift_status != StatusCode.StatusCode_OK:
                # 对方服在扣款后不可达/心愿已变化：尽力原路退还买家消耗。
                try:
                    refund = PackNotice(status=StatusCode.StatusCode_OK)
                    item_mgr.grant_items(session.player_id, costs, pack_notice=refund)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception(
                        "refund wishlist buyer failed: %s", session.player_id
                    )
                rsp.status = gift_status
                session.send(MsgId.WishListBuyRsp, rsp, packet_id)
                return
            rsp.week_send_count = db.complete_wish_purchase(
                session.player_id, target_player_id, shop_id, grid_id
            )
            rsp.status = StatusCode.StatusCode_OK
            session.send(MsgId.WishListBuyRsp, rsp, packet_id)
            session.send(MsgId.PackNotice, buyer_notice, 0)
            return

        if not item_mgr.consume_items(
            session.player_id, costs, pack_notice=buyer_notice, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.WishListBuyRsp, rsp, packet_id)
            return
        item_mgr.grant_items(target_player_id, rewards, pack_notice=target_notice)

        # 从好友心愿单移除该项, 并累计本周赠送次数
        rsp.week_send_count = db.complete_wish_purchase(
            session.player_id, target_player_id, shop_id, grid_id
        )

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.WishListBuyRsp, rsp, packet_id)  # 2689,2690
        session.send(MsgId.PackNotice, buyer_notice, 0)

        # 受赠好友在线则推送通知
        for s in get_session():
            if s.player_id == target_player_id:
                notice = WishListBuyNotice()
                notice.status = StatusCode.StatusCode_OK
                notice.shop_id = shop_id
                notice.grids.id = shop_id
                notice.grids.grid_id = grid_id
                notice.grids.pool_id = pool_id
                s.send(MsgId.WishListBuyNotice, notice, 0)  # 2688
                s.send(MsgId.PackNotice, target_notice, 0)
                break
