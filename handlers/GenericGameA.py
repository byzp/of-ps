import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    GenericGameAReq,
    GenericGameARsp,
    ItemDetail,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils import item_mgr
from utils.dungeon_reward import sync_multiplier

logger = logging.getLogger(__name__)


@packet_handler(MsgId.GenericGameAReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GenericGameAReq()
        req.ParseFromString(data)

        rsp = GenericGameARsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.generic_msg_id = req.generic_msg_id
        rsp.params.extend(req.params)
        for _k, _v in req.param_map.items():
            rsp.param_map[_k] = _v

        match req.generic_msg_id:
            case 2:  # DUNGEON_MULTI，params=[副本ID, 倍率]
                if not sync_multiplier(session.player_id, req, rsp):
                    rsp.status = StatusCode.StatusCode_BAD_REQ
            case 5:  # 解锁染色方案
                rsp1 = PackNotice()
                rsp1.status = StatusCode.StatusCode_OK
                if not item_mgr.consume_items(
                    session.player_id, [(102, 100)], pack_notice=rsp1, session=session
                ):
                    rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                    session.send(MsgId.GenericGameARsp, rsp, packet_id)
                    return
                outfit = ItemDetail()
                outfit.ParseFromString(
                    db.get_item_detail(session.player_id, req.params[0].int_value)
                )
                ds = outfit.main_item.outfit.dye_schemes.add()
                ds.scheme_index = len(outfit.main_item.outfit.dye_schemes) - 1
                ds.is_un_lock = True
                db.set_item_detail(
                    session.player_id,
                    outfit.SerializeToString(),
                    req.params[0].int_value,
                )
                session.send(MsgId.PackNotice, rsp1, 0)
            case 7:  # 退出染色
                session.color_data[0] = None
            case 9:  # 登录时是否进入热门频道(0=进入,1=不进入), 存入玩家偏好
                if req.params:
                    db.set_hot_channel_skip(session.player_id, int(req.params[0].int_value))
            case _:
                logger.info("GenericGameA 未处理分支: %s", req.generic_msg_id)
        session.send(MsgId.GenericGameARsp, rsp, packet_id)
