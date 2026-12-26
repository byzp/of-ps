import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import PlayerLoginReq, PlayerLoginRsp, StatusCode
import utils.db as db
import server.scene_data as scene_data
from server import furniture_state
from utils import achieve_track, tutorial_state


@packet_handler(MsgId.PlayerLoginReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayerLoginReq()
        req.ParseFromString(data)

        rsp = PlayerLoginRsp()

        player_id = session.player_id
        if req.is_reconnect == True:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.PlayerLoginRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK
        rsp.server_time_ms = int(time.time() * 1000)
        tutorial_state.complete_all(player_id)
        # 成就: 每日登录82(每游戏日一次) + 队长等级36族同步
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
        if rsp.player_name == "":
            rsp.player_name = "p" + str(player_id)
            db.set_players_info(player_id, "player_name", rsp.player_name)

        # 昵称在网页注册或首次登录时就已设置，不能作为教程完成标记。
        # TutorialReq(9) 完成初始空间并解锁功能；此前每次重登都继续教学。
        furniture_state.reclaim(session)
        if not Config.SKIP_QUESTS and db.get_tutorial_count(player_id, 9) == 0:
            session.scene_id = Config.TUTORIAL_SCENE_ID
            session.channel_id = player_id
        else:
            session.scene_id = scene_data.get_scene_id(player_id)
            session.channel_id = player_id
            if db.get_hot_channel_skip(player_id) == 0:
                session.channel_id = scene_data.hottest_channel(session, session.scene_id)
        rsp.scene_id = session.scene_id
        rsp.channel_id = session.channel_id
        session.send(MsgId.PlayerLoginRsp, rsp, packet_id)  # 1003,1004
