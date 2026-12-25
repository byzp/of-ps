from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    BlessTreeUnlockReq,
    BlessTreeUnlockRsp,
    StatusCode,
    PackNotice,
)

from utils.res_loader import res

import utils.db as db
from utils import item_mgr


@packet_handler(MsgId.BlessTreeUnlockReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = BlessTreeUnlockReq()
        req.ParseFromString(data)

        rsp = BlessTreeUnlockRsp()
        rsp.status = StatusCode.StatusCode_OK

        tree_ids = db.get_bless_tree(session.player_id, req.def_id)
        if req.tree_id in tree_ids:
            rsp.status = StatusCode.StatusCode_PLAYER_BLESS_TREE_EXIST
            session.send(MsgId.BlessTreeUnlockRsp, rsp, packet_id)
            return
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        rsp.def_id = req.def_id
        rsp.tree_id = req.tree_id
        for tree in res["BlessingTree"]["blessing_tree_info"]["datas"]:
            if tree["i_d"] == req.def_id:
                for i in tree["blessing_tree_info_group_info"]:
                    if i["box_i_d"] == req.tree_id:
                        if i.get("relate_box_i_d", 0) and i["relate_box_i_d"] not in tree_ids:
                            rsp.status = StatusCode.StatusCode_PLAYER_BLESS_NEED_NODE
                            session.send(MsgId.BlessTreeUnlockRsp, rsp, packet_id)
                            return
                        if not item_mgr.consume_items(
                            session.player_id, [(i["item_i_d"], i["item_count"])],
                            pack_notice=rsp1, session=session,
                        ):
                            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                            session.send(MsgId.BlessTreeUnlockRsp, rsp, packet_id)
                            return
                        item_mgr.grant_items(
                            session.player_id, [(i["reward_item_i_d"], i["reward_item_count"])],
                            rsp_items=rsp.rewards, pack_notice=rsp1, session=session,
                        )

        tree_ids.append(req.tree_id)
        db.set_bless_tree(session.player_id, req.def_id, tree_ids)
        session.send(MsgId.BlessTreeUnlockRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, rsp1, 0)
