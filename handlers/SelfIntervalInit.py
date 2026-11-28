from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import SelfIntervalInitReq, SelfIntervalInitRsp, StatusCode
import utils.garden_state as garden_state

"""
# 自身间隙初始化 1843 1844
间隙状态统一走 utils/garden_state 持久化,
与 IntervalStart/IntervalQuick/IntervalJoin 的读写口径保持一致
"""


@packet_handler(MsgId.SelfIntervalInitReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SelfIntervalInitReq()
        req.ParseFromString(data)

        rsp = SelfIntervalInitRsp()
        rsp.status = StatusCode.StatusCode_OK

        info = garden_state.get_interval(session.player_id)
        if info is not None:
            cfg = garden_state.interval_cfg(info["interval_id"])
            retention_ms = cfg.get("retention_time", 0) * 1000 if cfg else 0
            if retention_ms and garden_state.now_ms() >= info["create_time"] + retention_ms:
                session.send(MsgId.SelfIntervalInitRsp, rsp, packet_id)
                return
            rsp.interval_id = info["interval_id"]
            # 官服发现但未开始时只有interval_id和保留截止时间，不下发调查详情。
            rsp.end_time = info["create_time"] + retention_ms
            if not info["finish_time"]:
                session.send(MsgId.SelfIntervalInitRsp, rsp, packet_id)
                return
            rsp.is_start = True

            interval = rsp.interval
            interval.interval_id = info["interval_id"]
            interval.finish_time = info["finish_time"]
            interval.player_id = session.player_id
            interval.create_time = info["create_time"]
            for m in info["member"]:
                member = interval.member.add()
                member.player_id = m["player_id"]
                member.nick_name = m["nick_name"]
                member.head = m["head"]
                member.join_time = m["join_time"]
                member.is_reward = m["is_reward"]
        else:
            # 尚未在调查领奖时发现间隙。
            rsp.is_start = False

        session.send(MsgId.SelfIntervalInitRsp, rsp, packet_id)  # 1843,1844
