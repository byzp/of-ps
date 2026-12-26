from server import scene_data
import utils.db as db

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from network.remote_link import sync_chair


from proto.net_pb2 import SceneSitChairReq, SceneSitChairRsp, StatusCode


@packet_handler(MsgId.SceneSitChairReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SceneSitChairReq()
        req.ParseFromString(data)
        with scene_data.lock_chair:
            self._sit(session, req, packet_id)

    def _sit(self, session, req, packet_id):

        rsp = SceneSitChairRsp()

        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = session.player_id
        rsp.chair_id = req.chair_id
        rsp.seat_id = req.seat_id
        rsp.is_sit = req.is_sit

        seat = (session.scene_id, session.channel_id, req.chair_id, req.seat_id)
        if req.is_sit:
            owner_id = scene_data.fashion_chair_owner(req.chair_id)
            occupied = False
            if owner_id is not None:
                dungeon = getattr(session, "dungeon", None)
                owner = None
                if not (dungeon and dungeon[0]):
                    owner = next((other for other in scene_data.get_scene_sessions(
                        session.scene_id, session.channel_id,
                    ) if other.player_id == owner_id), None)
                if owner is None or not scene_data.has_fashion_chair(owner):
                    rsp.status = StatusCode.StatusCode_BAD_REQ
                    session.send(MsgId.SceneSitChairRsp, rsp, packet_id)
                    return
                # 可坐腰饰允许多人和任意层级叠坐；每条乘坐关系独立同步。
            else:
                occupied = scene_data.chair_occupied(
                    *seat, exclude=session.player_id,
                )
                if not occupied and session.scene_id == 9999:
                    occupied = f"{req.chair_id}:{req.seat_id}" in db.get_placements(session.channel_id)
            if occupied:
                rsp.status = StatusCode.StatusCode_ChairSeatTaken
                session.send(MsgId.SceneSitChairRsp, rsp, packet_id)
                return
            session.seated_chair = seat
            session.seated_vehicle = None
        elif getattr(session, "seated_chair", None) == seat:
            session.seated_chair = None

        session.send(MsgId.SceneSitChairRsp, rsp, packet_id)

        scene_data.broadcast_scene(session.scene_id, session.channel_id, MsgId.SceneSitChairRsp, rsp,
                                   source=session, exclude=session.player_id)
        sync_chair(session)
