from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import PlayerSceneRecordReq

from server.scene_data import up_recorder


@packet_handler(MsgId.PlayerSceneRecordReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayerSceneRecordReq()
        req.ParseFromString(data)

        if session.dungeon[0]:
            return

        up_recorder(
            session.scene_id,
            session.channel_id,
            session.player_id,
            req.data,
        )

        # 更新动作和角度
        rec = req.data.char_recorder_data_lst
        if rec:
            rec = rec[0]
            if rec.pos.x != 0:
                session.scene_player.team.char1.pos.CopyFrom(rec.pos)
                session.scene_player.team.char1.rot.CopyFrom(rec.rot)
                session.pos[session.scene_id] = rec.pos
