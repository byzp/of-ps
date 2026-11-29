from proto.net_pb2 import ChangeSceneChannelRsp

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    DungeonExitReq,
    DungeonExitRsp,
    SceneDataNotice,
    PackNotice,
    StatusCode,
    SceneActionType,
    ServerSceneSyncDataNotice,
    DungeonData,
)

import server.scene_data as scene_data
from server import session_state
from utils.pb_create import make_SceneDataNotice
import utils.db as db
from utils import dungeon_state, item_mgr


@packet_handler(MsgId.DungeonExitReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with item_mgr.player_lock(session.player_id), dungeon_state.player_lock(
            session.player_id
        ):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = DungeonExitReq()
        req.ParseFromString(data)

        if not session.dungeon[0]:
            rsp = DungeonExitRsp()
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.DungeonExitRsp, rsp, packet_id)
            return

        rsp = DungeonExitRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.scene_id = session.scene_id

        clear_temp_pack = session.scene_id == 9999
        with db.transaction():
            dg_b = db.get_dungeon(session.player_id, session.dungeon[0])
            if dg_b and not isinstance(dg_b, dict):
                dg = DungeonData()
                dg.ParseFromString(dg_b)
                dg.exit_times += 1
                db.set_dungeon(session.player_id, dg.dungeon_id, dg.SerializeToString())
            session_state.save(
                session,
                dungeon=[0, 0, 0, -1],
                dungeon_token="",
                temp_pack=[] if clear_temp_pack else None,
            )
        session.dungeon = [0, 0, 0, -1]
        session.dungeon_token = ""
        if clear_temp_pack:
            session.temp_pack.clear()
        session.send(MsgId.DungeonExitRsp, rsp, packet_id)

        cs = ChangeSceneChannelRsp()
        cs.status = StatusCode.StatusCode_OK
        cs.scene_id = session.scene_id
        cs.channel_id = session.channel_id
        session.send(MsgId.ChangeSceneChannelRsp, cs, 0)

        # 更新场景
        rsp = SceneDataNotice()
        rsp.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, rsp, 0)

        # 回花园时将临时背包物品更新到仓库
        if clear_temp_pack:
            rsp = PackNotice()
            rsp.status = StatusCode.StatusCode_OK
            rsp.is_clear_temp_pack = True
            session.send(MsgId.PackNotice, rsp, 0)

        # 广播加入消息
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_ENTER
        sd.player.CopyFrom(session.scene_player)
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)
