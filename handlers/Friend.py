from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import FriendReq, FriendRsp, StatusCode

import utils.db as db
from utils.pb_create import make_PlayerBriefInfo
from server import social_service


@packet_handler(MsgId.FriendReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendReq()
        req.ParseFromString(data)

        rsp = FriendRsp()
        rsp.status = StatusCode.StatusCode_OK

        for friend_info in db.get_friend_info(
            session.player_id,
            None,
            "friend_id,friend_status,alias,friend_tag,friend_intimacy,friend_background",
        ):
            if req.type == friend_info[1] or req.type == 0:
                info = rsp.info.add()
                info.alias = friend_info[2] if friend_info[2] is not None else ""
                info.friend_tag = friend_info[3] if friend_info[3] is not None else 0
                info.friend_intimacy = friend_info[4] if friend_info[4] is not None else 0
                info.friend_background = friend_info[5] if friend_info[5] is not None else 0
                make_PlayerBriefInfo(friend_info[0], info.info)

        # 跨服好友：稳定身份保存在 cross_friend，这里转成本服远程别名和
        # 带 [来源服务器名] 前缀的玩家名片返回给客户端。
        for row in db.get_cross_friends(session.player_id):
            if req.type != 0 and req.type != row["friend_status"]:
                continue
            alias, brief = social_service.cross_friend_entry(session.player_id, row)
            if not alias or brief is None:
                continue
            info = rsp.info.add()
            info.alias = row["alias"] if row["alias"] is not None else ""
            info.friend_tag = row["friend_tag"] if row["friend_tag"] is not None else 0
            info.friend_intimacy = (
                row["friend_intimacy"] if row["friend_intimacy"] is not None else 0
            )
            info.friend_background = (
                row["friend_background"] if row["friend_background"] is not None else 0
            )
            info.info.CopyFrom(brief)

        session.send(MsgId.FriendRsp, rsp, packet_id)  # 1739,1740
