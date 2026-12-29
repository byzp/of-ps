from config import Config
from server.scene_data import get_session as _gs

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import time

from proto.net_pb2 import (
    ChatChannelType,
    ChatMsgNotice,
    SendChatMsgReq,
    SendChatMsgRsp,
    StatusCode,
)
from server.scene_data import up_chat_msg, in_scene
from network.remote_link import is_remote_player_id
from server import social_service

import utils.db as db
from utils import achieve_track, cmd_exec
from utils.res_loader import res


def append_chat_history(msg_type: int, msg: dict, pair_key: str = "", *, scene_id=0, channel_id=0):
    if not pair_key and msg_type not in Config.PUBLIC_CHANNELS:
        return
    db.append_chat_history(msg_type, msg, pair_key, scene_id=scene_id, channel_id=channel_id)


@packet_handler(MsgId.SendChatMsgReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SendChatMsgReq()
        req.ParseFromString(data)

        rsp = SendChatMsgRsp()
        if req.text.startswith("/"):
            rsp.status, message = cmd_exec.chat_command(session, req.text)
            notice = ChatMsgNotice(
                status=StatusCode.StatusCode_OK,
                type=ChatChannelType.ChatChannel_System,
            )
            notice.msg.player_id = 0
            notice.msg.name = "system"
            notice.msg.text = message
            notice.msg.send_time = int(time.time() * 1000)
            session.send(MsgId.ChatMsgNotice, notice, 0)
            session.send(MsgId.SendChatMsgRsp, rsp, packet_id)
            return
        if (req.type == ChatChannelType.ChatChannel_Default
                and not in_scene(session, session.scene_id, session.channel_id)):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.SendChatMsgRsp, rsp, packet_id)
            return

        # 聊天表情须在 Chat.chat_emotion 配置内(0=无); 校验须先于广播
        _emo = {
            c["i_d"]
            for c in res.get("Chat", {}).get("chat_emotion", {}).get("datas", [])
            if isinstance(c, dict)
        }
        if req.expression and _emo and req.expression not in _emo:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.SendChatMsgRsp, rsp, packet_id)
            return

        tmp = ChatMsgNotice()
        tmp.status = StatusCode.StatusCode_OK
        tmp.type = req.type
        head, badge, name, avatar_frame = db.get_players_info(
            session.player_id, "head,team_leader_badge,player_name,avatar_frame"
        )
        tmp.msg.player_id = session.player_id
        tmp.msg.head = head
        tmp.msg.badge = badge or Config.DEFAULT_BADGE_ID
        tmp.msg.name = name
        tmp.msg.text = req.text
        tmp.msg.expression = req.expression
        tmp.msg.send_time = int(time.time() * 1000)
        tmp.msg.avatar_frame = avatar_frame or 0
        if (
            req.type == ChatChannelType.ChatChannel_Private
            and req.player_id
            and is_remote_player_id(req.player_id)
        ):
            # 跨服私聊：发给对方服投递并落对方历史，本地同时落一份发送方历史。
            status = social_service.send_private_chat(
                session, req.player_id, tmp.msg
            )
            if status != StatusCode.StatusCode_OK:
                rsp.status = status
                session.send(MsgId.SendChatMsgRsp, rsp, packet_id)
                return
            a, b = sorted((session.player_id, req.player_id))
            append_chat_history(
                req.type,
                {
                    "player_id": tmp.msg.player_id,
                    "head": tmp.msg.head,
                    "badge": tmp.msg.badge,
                    "name": tmp.msg.name,
                    "text": tmp.msg.text,
                    "expression": tmp.msg.expression,
                    "send_time": tmp.msg.send_time,
                    "avatar_frame": tmp.msg.avatar_frame,
                },
                f"{a}:{b}",
            )
            rsp.status = StatusCode.StatusCode_OK
            rsp.text = req.text
            session.send(MsgId.SendChatMsgRsp, rsp, packet_id)
            if req.expression:
                achieve_track.report(session, "send_emoji")
            return
        if req.type == ChatChannelType.ChatChannel_Private and req.player_id:
            for other in _gs():
                if other.player_id == req.player_id:
                    other.send(MsgId.ChatMsgNotice, tmp, 0)
                    break
        else:
            up_chat_msg(
                session.chat_channel_id, session.scene_id, session.channel_id, tmp
            )  # expression->res.chat.chat_emotion
        pair_key = ""
        if req.type == ChatChannelType.ChatChannel_Private and req.player_id:
            a, b = sorted((session.player_id, req.player_id))
            pair_key = f"{a}:{b}"
        if not (req.type == ChatChannelType.ChatChannel_Private and is_remote_player_id(req.player_id)):
            append_chat_history(
                req.type,
                {
                    "player_id": tmp.msg.player_id,
                    "head": tmp.msg.head,
                    "badge": tmp.msg.badge,
                    "name": tmp.msg.name,
                    "text": tmp.msg.text,
                    "expression": tmp.msg.expression,
                    "send_time": tmp.msg.send_time,
                    "avatar_frame": tmp.msg.avatar_frame,
                },
                pair_key,
                scene_id=session.scene_id,
                channel_id=(session.chat_channel_id if req.type == ChatChannelType.ChatChannel_ChatRoom
                            else session.channel_id),
            )

        rsp = SendChatMsgRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.text = req.text
        session.send(MsgId.SendChatMsgRsp, rsp, packet_id)  # 1933,1934 -> 1936
        if req.expression:
            achieve_track.report(session, "send_emoji")
