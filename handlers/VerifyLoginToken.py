from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    VerifyLoginTokenReq,
    VerifyLoginTokenRsp,
    StatusCode,
    PlayerOfflineRsp,
    PlayerOfflineReason,
)
import utils.db as db
from server.scene_data import _session_list as session_list, lock_session
from config import Config
from server import furniture_state
from network.remote_link import reserve_local_player_id


@packet_handler(MsgId.VerifyLoginTokenReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = VerifyLoginTokenReq()
        req.ParseFromString(data)

        rsp = VerifyLoginTokenRsp()
        rsp.status = StatusCode.StatusCode_OK
        if not req.sdk_uid:
            req.sdk_uid = "9000000"
        _uid = db.get_user_id(req.sdk_uid)
        user_id = int(_uid)
        if (session.verified and session.player_id != user_id) or (
            Config.VERIFY_TOKEN and not db.verify_sdk_user_info(user_id, req.login_token)
        ):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        # 同账号重复验证只返回结果，不能重置场景或踢掉当前连接。
        if not session.verified:
            reserve_local_player_id(user_id)
            player_id = db.get_player_id(user_id)
            previous_sessions = []
            # 已验证但尚未加载主数据的连接也占用账号；清理在会话锁外执行。
            with lock_session:
                for previous in tuple(session_list):
                    if (previous is not session and not getattr(previous, "remote", False)
                            and previous.player_id == player_id and previous.running):
                        previous_sessions.append(previous)
                        session_list.remove(previous)

            for previous in previous_sessions:
                rsp1 = PlayerOfflineRsp()
                rsp1.status = StatusCode.StatusCode_OK
                rsp1.reason = PlayerOfflineReason.PlayerOfflineReason_ANOTHER_LOGIN
                previous.send(MsgId.PlayerOfflineRsp, rsp1, 0)
                previous.running = False
                furniture_state.reclaim(previous)

            session.player_id = player_id
            session.verified = True
        rsp.user_id = user_id
        rsp.account_type = req.account_type
        rsp.sdk_uid = req.sdk_uid
        rsp.is_server_open = True
        rsp.time_left = 4294967295
        rsp.device_uuid = req.device_uuid

        session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)  # 1001,1002
