import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import PlayerLoginReq, PlayerLoginRsp, StatusCode
import utils.db as db
import server.scene_data as scene_data
from server import gateway_state, replicated_roster, session_state
from utils import achieve_track, event_trace


@packet_handler(MsgId.PlayerLoginReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayerLoginReq()
        req.ParseFromString(data)

        rsp = PlayerLoginRsp()
        if req.is_reconnect and session.logged_in:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.PlayerLoginRsp, rsp, packet_id)
            return

        player_id = session.player_id
        if not getattr(session, "session_generation", 0):
            session.session_generation = event_trace.new_trace().trace_id
        with db.transaction():
            saved_generation = db.get_kv(
                player_id, "lobby_session", "generation", 0
            )
            if req.is_reconnect and saved_generation:
                session.session_generation = int(saved_generation)
            else:
                db.set_kv(
                    player_id,
                    "lobby_session",
                    "generation",
                    session.session_generation,
                )
                db.set_kv(player_id, "lobby_session", "last_chat_packet_id", 0)
        rsp.status = StatusCode.StatusCode_OK
        rsp.server_time_ms = int(time.time() * 1000)
        rsp.is_reconnect = req.is_reconnect
        restored_location = False
        # 成就: 每日登录82(每自然日一次) + 队长等级36族同步
        # , 合并为一个动作帧
        with achieve_track.batch(session, notify=False):
            achieve_track.daily_login(session)
            achieve_track.captain_level(
                session, int(db.get_players_info(player_id, "level")[0] or 1)
            )
        (
            rsp.region_name,
            rsp.register_time,
            rsp.server_time_zone,
            rsp.player_name,
            rsp.client_log_server_token,
        ) = db.get_players_info(
            player_id,
            "region_name,register_time,server_time_zone,player_name,client_log_server_token",
        )
        rsp.analysis_account_id = db.get_analysis_account_id(player_id)
        # rsp.server_time_zone # int(datetime.now(timezone.utc).astimezone().utcoffset().total_seconds())。。
        if req.is_reconnect:
            restored_location = scene_data.restore_session_location(session)
        if not restored_location:
            if not Config.SKIP_QUESTS and (
                not rsp.player_name
                or db.get_kv(player_id, "profile", "tutorial_pending", 0)
            ):
                session.scene_id = Config.TUTORIAL_SCENE_ID
                session.channel_id = scene_data.get_channel_id(player_id)
            else:
                session.scene_id = scene_data.get_scene_id(player_id)
                session.channel_id = scene_data.get_channel_id(player_id)
        rsp.reconnect_success = bool(req.is_reconnect and restored_location)
        rsp.client_seq_id = req.client_seq_id
        rsp.server_seq_id = req.server_seq_id
        rsp.scene_id = session.scene_id
        rsp.channel_id = session.channel_id
        session.player_name = rsp.player_name
        session.logged_in = True
        try:
            state = gateway_state.active()
            if state is not None:
                state.bind_session(
                    session.player_id,
                    session.session_generation,
                    session.channel_id,
                )
            session_state.restore(session)
        except Exception:
            session.logged_in = False
            raise
        replicator = replicated_roster.active()
        if replicator is not None:
            try:
                replicator.publish()
            except Exception:
                session.logged_in = False
                raise
        session.send(MsgId.PlayerLoginRsp, rsp, packet_id)  # 1003,1004
        if getattr(session, "fishing", False):
            from handlers.Fishing import Handler as FishingHandler

            FishingHandler.resume(session)
        from handlers.Gather import recover_pending

        recover_pending(session)
