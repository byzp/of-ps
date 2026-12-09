from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from network.remote_link import sync_player
from handlers.GardenPlaceCharacter import replay_placements

from proto.net_pb2 import (
    ChangeSceneChannelReq,
    ChangeSceneChannelRsp,
    SceneDataNotice,
    ServerSceneSyncDataNotice,
    StatusCode,
    SceneActionType,
    ChatMsgRecordInitNotice,
    Vector3,
)

import server.scene_data as scene_data
from server import furniture_state
import utils.db as db
from utils.res_loader import table_rows
from utils import dungeon_state, event_quests, mail_rewards, manual_state
from utils.pb_create import make_SceneDataNotice
from utils import achieve_track


@packet_handler(MsgId.ChangeSceneChannelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeSceneChannelReq()
        req.ParseFromString(data)

        if not self._change_channel(session, req, packet_id):
            return
        self._sync_scene(session, packet_id)

    def _change_channel(self, session, req, packet_id):
        # 定向加入他人频道: 先验目标可达性, 失败回 BAD_REQ + 场景/频道
        # 回显, 且不得产生离开广播
        target_sid = None
        if req.target_player_label:
            for other in scene_data.get_session():
                if (other.player_id == req.target_player_label
                        and scene_data.in_scene(other, other.scene_id, other.channel_id)):
                    target_sid = other
                    break
            if target_sid is None:
                rsp = ChangeSceneChannelRsp()
                rsp.status = StatusCode.StatusCode_BAD_REQ
                rsp.scene_id = req.scene_id
                rsp.channel_id = req.channel_label or session.channel_id
                rsp.channel_label = req.channel_label
                session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
                return

        # 好友传送可能不带场景或带旧场景，必须先查在线目标再校验目的地。
        scene_id = target_sid.scene_id if target_sid is not None else req.scene_id
        channel_id = (
            target_sid.channel_id if target_sid is not None
            else req.channel_label
        )
        scenes = {
            int(row["i_d"]) for row in table_rows("Scene", "scene")
            if isinstance(row, dict) and isinstance(row.get("i_d"), (int, str))
        }
        if scene_id not in scenes:
            rsp = ChangeSceneChannelRsp(status=StatusCode.StatusCode_CFG_NOT_FOUND)
            session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
            return
        if not channel_id:
            dungeon = getattr(session, "dungeon", None)
            if dungeon and dungeon[0]:
                rsp = ChangeSceneChannelRsp(status=StatusCode.StatusCode_BAD_REQ)
                session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
                return
            channel_id = scene_data.hottest_channel(session, scene_id)
            if channel_id is None:
                rsp = ChangeSceneChannelRsp(status=StatusCode.StatusCode_SCENE_CHANNEL_IS_FULL)
                session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
                return
        # 公共频道不对应玩家；仅UID范围内的私人花园需要确认主人存在。
        if scene_id == 9999 and channel_id > 1000000 and not db.get_players_info(channel_id, "player_id"):
            owner_online = any(
                other.player_id == channel_id for other in scene_data.get_session()
            )
            if not owner_online:
                rsp = ChangeSceneChannelRsp(
                    status=StatusCode.StatusCode_SCENE_CHANNEL_NOT_EXIST,
                    scene_id=scene_id, channel_id=channel_id, channel_label=channel_id,
                )
                session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
                return
        preserve_position = target_sid is not None or scene_id == session.scene_id
        if target_sid is not None:
            target_pos, target_rot = Vector3(), Vector3()
            target_pos.CopyFrom(target_sid.scene_player.team.char1.pos)
            target_rot.CopyFrom(target_sid.scene_player.team.char1.rot)
        elif scene_id == session.scene_id:
            target_pos, target_rot = Vector3(), Vector3()
            target_pos.CopyFrom(session.scene_player.team.char1.pos)
            target_rot.CopyFrom(session.scene_player.team.char1.rot)

        scene_data.release_chair(session)
        # 向其他玩家广播离开事件
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_LEAVE
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice, source=session)

        if scene_id == 9999:
            mail_rewards.settle_temp_pack(session)
        if (scene_id, channel_id) != (session.scene_id, session.channel_id):
            furniture_state.reclaim(session)
        if scene_id != session.scene_id:
            mail_rewards.recover_drops(session)
        rsp = ChangeSceneChannelRsp(status=StatusCode.StatusCode_OK)
        rsp.scene_id = scene_id
        rsp.channel_id = channel_id
        rsp.channel_label = channel_id
        if target_sid is not None:
            rsp.target_player_id = target_sid.player_id
        with scene_data.scene_lock(session):
            dungeon_state.restore_abyss_team(session)
            session.scene_id, session.channel_id = scene_id, channel_id
            session.dungeon = [0, 0, 0, -1]
            if preserve_position:
                session.pos[scene_id] = target_pos
                session.scene_player.team.char1.rot.CopyFrom(target_rot)
            session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
        return True

    def _sync_scene(self, session, packet_id):
        sync_player(session)
        event_quests.refresh_tasks(session, force=True)
        achieve_track.report(session, "scene_enter", match=session.scene_id)
        achieve_track.report(session, "channel_switch")

        # 更新场景
        rsp = SceneDataNotice()
        rsp.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, rsp, 0)
        manual_state.flush(session)

        for i in db.get_chat_history(session.scene_id, session.channel_id, session.chat_channel_id):
            if i["type"] != 0:
                continue
            rsp2 = ChatMsgRecordInitNotice()
            rsp2.status = StatusCode.StatusCode_OK
            rsp2.type = i["type"]
            for m in i["msg"]:
                t1 = rsp2.msg.add()
                for k, v in m.items():
                    setattr(t1, k, v)
            session.send(MsgId.ChatMsgRecordInitNotice, rsp2, packet_id)

        # 回花园时重放已放置角色，恢复座位上的角色显示。
        if session.scene_id == 9999:
            replay_placements(session)

        # 广播加入消息
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_ENTER
        sd.player.CopyFrom(session.scene_player)
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)
