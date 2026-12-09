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
        if Config.VERIFY_TOKEN and not db.verify_sdk_user_info(
            user_id, req.login_token
        ):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        reserve_local_player_id(user_id)
        player_id = db.get_player_id(user_id)
        previous_session = None
        # 只在维护列表时持锁；家具回收会广播并再次读取会话列表。
        with lock_session:
            for i in session_list:
                if (not getattr(i, "remote", False) and i.player_id == player_id
                        and i.running and i.logged_in):
                    previous_session = i
                    session_list.remove(i)
                    break

        if previous_session is not None:
            rsp1 = PlayerOfflineRsp()
            rsp1.status = StatusCode.StatusCode_OK
            rsp1.reason = PlayerOfflineReason.PlayerOfflineReason_ANOTHER_LOGIN
            previous_session.send(MsgId.PlayerOfflineRsp, rsp1, 0)
            furniture_state.reclaim(previous_session)
            previous_session.running = False

        session.verified = True
        session.player_id = player_id
        rsp.user_id = user_id
        rsp.account_type = req.account_type
        rsp.sdk_uid = req.sdk_uid
        rsp.is_server_open = True
        rsp.time_left = 4294967295
        rsp.device_uuid = req.device_uuid

        session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)  # 1001,1002
