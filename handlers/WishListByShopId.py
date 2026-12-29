from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import WishListByShopIdReq, WishListByShopIdRsp, StatusCode

import utils.db as db
from utils.pb_create import make_PlayerBriefInfo
from server import social_service


@packet_handler(MsgId.WishListByShopIdReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = WishListByShopIdReq()
        req.ParseFromString(data)

        rsp = WishListByShopIdRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 查询把该商品加入心愿单的好友
        wisher_ids = db.get_wishers(req.shop_id, req.grid_id)
        rsp.week_send_count = db.get_wish_weekly_count(session.player_id)

        for friend_info in db.get_friend_info(
            session.player_id,
            None,
            "friend_id,friend_status,alias,friend_tag,friend_intimacy,friend_background",
        ):
            if friend_info[1] != 2:  # 仅正式好友(1=申请中, 2=好友, 见 FriendHandle)
                continue
            if friend_info[0] not in wisher_ids:
                continue
            info = rsp.info.add()
            info.alias = friend_info[2]
            info.friend_tag = friend_info[3]
            info.friend_intimacy = friend_info[4]
            info.friend_background = friend_info[5]
            make_PlayerBriefInfo(friend_info[0], info.info)

        # 跨服好友：向各来源服批量查询其本地玩家的心愿单是否包含该商品。
        cross_rows = [
            row for row in db.get_cross_friends(session.player_id)
            if row["friend_status"] == 2
        ]
        if cross_rows:
            wanted = social_service.wanters_for_item(
                session.player_id, cross_rows, req.shop_id, req.grid_id
            )
            for row in cross_rows:
                key = (row["peer_server_uid"], row["peer_player_id"])
                if key not in wanted:
                    continue
                alias, brief = social_service.cross_friend_entry(
                    session.player_id, row
                )
                if not alias or brief is None:
                    continue
                info = rsp.info.add()
                info.alias = row["alias"] if row["alias"] is not None else ""
                info.friend_tag = row["friend_tag"] or 0
                info.friend_intimacy = row["friend_intimacy"] or 0
                info.friend_background = row["friend_background"] or 0
                info.info.CopyFrom(brief)

        session.send(MsgId.WishListByShopIdRsp, rsp, packet_id)  # 2683,2684
