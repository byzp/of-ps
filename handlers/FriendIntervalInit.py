from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import FriendIntervalInitReq, FriendIntervalInitRsp, StatusCode
from utils import db, garden_state

"""
# 好友间隙初始化 1841 1842
"""


@packet_handler(MsgId.FriendIntervalInitReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendIntervalInitReq()
        req.ParseFromString(data)

        rsp = FriendIntervalInitRsp()
        rsp.status = StatusCode.StatusCode_OK
        now = garden_state.now_ms()
        for owner_id in db.get_friend_interval_owners(session.player_id):
            info = garden_state.get_interval(owner_id)
            if info is None or not info["finish_time"]:
                continue
            member = next((m for m in info["member"] if m["player_id"] == session.player_id), None)
            if member is not None:
                if not member["is_reward"]:
                    garden_state.fill_interval_info(rsp.join_infos.add(), owner_id, info)
            elif info["finish_time"] > now:
                cfg = garden_state.interval_cfg(info["interval_id"])
                retention = cfg.get("retention_time", 0) * 1000 if cfg else 0
                if retention and now >= info["create_time"] + retention:
                    continue
                garden_state.fill_interval_info(rsp.friend_infos.add(), owner_id, info)
        session.send(MsgId.FriendIntervalInitRsp, rsp, packet_id)
