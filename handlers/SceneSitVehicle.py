from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from network.remote_link import sync_chair


from proto.net_pb2 import SceneSitVehicleReq, SceneSitVehicleRsp, StatusCode
from server import scene_data


@packet_handler(MsgId.SceneSitVehicleReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SceneSitVehicleReq()
        req.ParseFromString(data)

        with scene_data.lock_chair:
            self._sit(session, req, packet_id)

    def _sit(self, session, req, packet_id):
        rsp = SceneSitVehicleRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = session.player_id
        rsp.chair_id = req.chair_id
        rsp.seat_id = req.seat_id
        rsp.is_sit = req.is_sit
        seat = (session.scene_id, session.channel_id, req.chair_id, req.seat_id)
        if req.is_sit:
            sessions = scene_data.get_scene_sessions(session.scene_id, session.channel_id)
            owner = next((other for other in sessions if other.player_id == req.chair_id), None)
            if owner is None or not owner.scene_player.vehicle_item_id:
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.SceneSitVehicleRsp, rsp, packet_id)
                return
            if any(
                other.player_id != session.player_id and getattr(other, "seated_vehicle", None) == seat
                for other in sessions
            ):
                rsp.status = StatusCode.StatusCode_ChairSeatTaken
                session.send(MsgId.SceneSitVehicleRsp, rsp, packet_id)
                return
            session.seated_vehicle = seat
            session.seated_chair = None
        elif getattr(session, "seated_vehicle", None) == seat:
            session.seated_vehicle = None
        session.send(MsgId.SceneSitVehicleRsp, rsp, packet_id)  # 2765,2766
        scene_data.broadcast_scene(
            session.scene_id, session.channel_id, MsgId.SceneSitVehicleRsp, rsp,
            source=session, exclude=session.player_id,
        )
        sync_chair(session)
