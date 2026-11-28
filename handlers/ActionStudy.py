from config import Config
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    ActionStudyReq,
    ActionStudyRsp,
    ActionStudyNotice,
    AchieveActionUnLockNotice,
    StatusCode,
)
from server.scene_data import broadcast_scene

import utils.db as db


@packet_handler(MsgId.ActionStudyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActionStudyReq()
        req.ParseFromString(data)

        rsp = ActionStudyRsp()
        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.ActionStudyRsp, rsp, packet_id)  # 2209,2210

        # 向同场景频道玩家广播学习动作
        notice = ActionStudyNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.player_id = session.player_id
        notice.name = session.player_name
        notice.action_id = req.action_id
        broadcast_scene(
            session.scene_id, session.channel_id, MsgId.ActionStudyNotice, notice, source=session
        )

        # 学到的动作持久化(player_actions.expire_time，毫秒), 时限 24 小时
        expire_ms = int((time.time() + Config.ACTION_VALID_SECONDS) * 1000)
        db.learn_action(session.player_id, req.action_id, expire_ms)

        unlock = AchieveActionUnLockNotice()
        unlock.status = StatusCode.StatusCode_OK
        unlock.study_action[req.action_id] = expire_ms
        session.send(MsgId.AchieveActionUnLockNotice, unlock, 0)  # 2010
