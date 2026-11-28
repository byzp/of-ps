from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import PopEmojiReq, PopEmojiRsp, PopEmojiNotice, StatusCode
from server.scene_data import broadcast_scene
from utils import achieve_track


@packet_handler(MsgId.PopEmojiReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PopEmojiReq()
        req.ParseFromString(data)

        rsp = PopEmojiRsp()

        # 向同场景频道玩家广播冒表情
        notice = PopEmojiNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.emoji_id = req.emoji_id
        notice.from_player_id = session.player_id
        broadcast_scene(
            session.scene_id, session.channel_id, MsgId.PopEmojiNotice, notice, source=session
        )

        rsp.status = StatusCode.StatusCode_OK
        # 成就: 发送任意表情
        achieve_track.report(session, "send_emoji")
        session.send(MsgId.PopEmojiRsp, rsp, packet_id)  # 1911,1912
