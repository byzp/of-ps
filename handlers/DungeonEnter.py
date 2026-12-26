import time

from config import Config

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from network.remote_link import sync_player

from proto.net_pb2 import (
    DungeonEnterReq,
    DungeonEnterRsp,
    StatusCode,
    ServerSceneSyncDataNotice,
    SceneActionType,
    DungeonData,
)

import server.scene_data as scene_data
from server import furniture_state
import utils.db as db
from utils import achieve_track as _at
from utils import treasure_box, dungeon_state, gather_state
from utils.dungeon_reward import dungeon_config, prerequisite_finished
from utils.pb_create import make_SceneTeam, make_scene_treasure_boxes


@packet_handler(MsgId.DungeonEnterReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with dungeon_state.player_lock(session.player_id):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = DungeonEnterReq()
        req.ParseFromString(data)

        rsp = DungeonEnterRsp()
        cfg = dungeon_config(req.dungeon_id)
        if not cfg:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.DungeonEnterRsp, rsp, packet_id)
            return
        if not prerequisite_finished(session.player_id, cfg):
            rsp.status = StatusCode.StatusCode_DungeonUnlock
            session.send(MsgId.DungeonEnterRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK
        char_ids = []
        char_ids.append(req.char1)
        char_ids.append(req.char2)
        char_ids.append(req.char3)
        # 读取玩家真实副本数据, 进入次数累加后回写
        # dungeon_id=0 时 get_dungeon 返回 dict 而非 bytes, 需跳过读写
        dg = DungeonData()
        if req.dungeon_id:
            dg_b = db.get_dungeon(session.player_id, req.dungeon_id)
            if dg_b:
                dg.ParseFromString(dg_b)
        dg.dungeon_id = req.dungeon_id
        dg.enter_times += 1
        char_ids = dungeon_state.set_enter_team(dg, char_ids)
        make_SceneTeam(session.player_id, char_ids, rsp.team, dungeon_id=req.dungeon_id)
        dg.last_enter_time = int(time.time())
        if cfg.get("new_mission_type") == 5:
            dg.ClearField("monsters")
        # 此处是离开大场景时的位置，出生点属于rsp.team，不要混用。
        dg.pos.CopyFrom(req.pos)
        dg.rot.CopyFrom(req.rot)
        if req.dungeon_id:
            db.set_dungeon(session.player_id, req.dungeon_id, dg.SerializeToString())
        rsp.dungeon_data.CopyFrom(dg)
        rsp.dungeon_data.pos.CopyFrom(req.pos)
        rsp.dungeon_data.rot.CopyFrom(req.rot)
        scene_data.release_chair(session)
        furniture_state.reclaim(session)
        with scene_data.scene_lock(session):
            if dungeon_state.abyss_stage(req.dungeon_id) is not None:
                dungeon_state.apply_abyss_team(session, rsp.team)
            else:
                dungeon_state.restore_abyss_team(session)
            session.dungeon = [
                req.dungeon_id, 0, 0, dungeon_state.starting_phase(req.dungeon_id)
            ]
            session.abyss_bonus_type = None
            session.abyss_start_ready_at = 0
            session.abyss_pending_start = None
            gather_state.fill_dungeon(session, cfg, rsp)
            if cfg.get("new_mission_type") in (5, Config.MATERIAL_DUNGEON_TYPE):
                treasure_box.reset_dungeon_boxes(session.player_id, req.dungeon_id)
            rsp.treasure_boxes.extend(
                make_scene_treasure_boxes(session, include_dynamic=False)
            )
            session.send(MsgId.DungeonEnterRsp, rsp, packet_id)
        sync_player(session)

        # 主线任务条件: 进入指定空间

        _at.report(session, "scene_enter", match=req.dungeon_id)

        # 向其他玩家广播离开事件
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_LEAVE
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice, source=session)
