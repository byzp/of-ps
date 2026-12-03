import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import PlayerPingReq, PlayerPingRsp, StatusCode
from utils import activity_state, drop_rates, event_quests, part_time_quests


@packet_handler(MsgId.PlayerPingReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayerPingReq()
        req.ParseFromString(data)

        rsp = PlayerPingRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.client_time_ms = req.client_time_ms
        rsp.server_time_ms = int(time.time() * 1000)

        session.send(MsgId.PlayerPingRsp, rsp, packet_id)
        if getattr(session, "logged_in", False):
            event_quests.refresh_tasks(session)
            part_time_quests.refresh_tasks(session)
            activity_state.sync_quest_day(session)
            drop_rates.sync(session)
