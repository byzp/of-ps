from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    MultipleActionAcceptReq,
    MultipleActionAcceptRsp,
    SendMultipleActionCompleteNotice,
    StatusCode,
)
# import utils.db as db
# from utils.res_loader import res
# from network.remote_link import is_remote_player_id
from server.scene_data import broadcast_scene, in_scene
from network.remote_link import rsend


@packet_handler(MsgId.MultipleActionAcceptReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = MultipleActionAcceptReq()
        req.ParseFromString(data)

        rsp = MultipleActionAcceptRsp()

        # 所有动作均不限制亲密度，保留原检查供参考。
        # row = next(
        #     (
        #         e
        #         for e in res["Expression"]["multiplayer_expression"]["datas"]
        #         if isinstance(e, dict)
        #         and e.get("starter_play_action_i_d") == req.action_id
        #     ),
        #     None,
        # )
        # limit = int(row.get("intimacy_limit", -1)) if row else -1
        # if limit >= 0 and not is_remote_player_id(req.from_player_id):
        #     _friend = db.get_friend_info(
        #         session.player_id, req.from_player_id, "friend_intimacy"
        #     )
        #     intimacy = _friend[0] if _friend and _friend[0] is not None else 0
        #     if intimacy < limit:
        #         rsp.status = StatusCode.StatusCode_FRIEND_INTIMACY_NOT_ENOUGH
        #         session.send(MsgId.MultipleActionAcceptRsp, rsp, packet_id)
        #         return

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.MultipleActionAcceptRsp, rsp, packet_id)

        # 接受多人动作邀请后, 向同场景频道广播动作达成。Req.status
        # 不是接受结果；收到此请求本身就是客户端的接受动作。
        notice = SendMultipleActionCompleteNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.action_id = req.action_id
        notice.from_player_id = req.from_player_id
        notice.action_player_ids.append(req.from_player_id)
        notice.action_player_ids.append(session.player_id)
        broadcast_scene(
            session.scene_id, session.channel_id, MsgId.SendMultipleActionCompleteNotice, notice, source=session
        )
        if in_scene(session, session.scene_id, session.channel_id) and not getattr(session, "remote", False):
            rsend(
                MsgId.SendMultipleActionCompleteNotice,
                notice,
                [session.scene_id, session.channel_id],
            )
