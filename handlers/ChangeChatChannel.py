from server import scene_data as _sd

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from network.remote_link import sync_player

from proto.net_pb2 import ChangeChatChannelReq, ChangeChatChannelRsp, ChatMsgRecordInitNotice, StatusCode
import utils.db as db


@packet_handler(MsgId.ChangeChatChannelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeChatChannelReq()
        req.ParseFromString(data)

        rsp = ChangeChatChannelRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.channel_id = req.channel_id

        with _sd.scene_lock(session):
            session.chat_channel_id = req.channel_id
            session.send(MsgId.ChangeChatChannelRsp, rsp, packet_id)
        sync_player(session)
        # 该协议只含频道编号，向周围玩家广播会改变他人的聊天室状态。
        history = db.get_chat_history(session.scene_id, session.channel_id, req.channel_id)
        notice = ChatMsgRecordInitNotice(status=StatusCode.StatusCode_OK, type=1)
        for message in history[1]["msg"]:
            notice.msg.add(**message)
        session.send(MsgId.ChatMsgRecordInitNotice, notice, 0)
