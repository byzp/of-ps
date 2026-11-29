from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import logging

from proto.net_pb2 import (
    Character,
    CharacterAppearance,
    CharacterAppearanceUpdateNotice,
    UpdateCharacterAppearanceReq,
    UpdateCharacterAppearanceRsp,
    ServerSceneSyncDataNotice,
    SceneActionType,
    StatusCode,
)
import utils.db as db
from utils import achieve_track
from utils.res_loader import res
from server.scene_data import up_scene_action

logger = logging.getLogger(__name__)


"""
# 角色外观更新 2619 2620(本人通知 2630)
# - umbrella/badge 等字段按请求非默认值覆盖
# - 校验: 角色已拥有 / 雨伞在 Umbrella.umbrella 配置内
# - 场景外观通过携带 player_id 的 ServerSceneSyncDataNotice 同步
"""


@packet_handler(MsgId.UpdateCharacterAppearanceReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UpdateCharacterAppearanceReq()
        req.ParseFromString(data)

        rsp = UpdateCharacterAppearanceRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.char_id = req.char_id

        char_id = req.char_id
        chars = db.get_characters(session.player_id, char_id)

        # 雨伞须在 Umbrella.umbrella 配置内(0=无)
        _umbrellas = {
            u.get("item_i_d")
            for u in res.get("Umbrella", {}).get("umbrella", {}).get("datas", [])
            if isinstance(u, dict)
        }
        if (
            req.HasField("appearance")
            and req.appearance.umbrella_id
            and _umbrellas
            and req.appearance.umbrella_id not in _umbrellas
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)
            return

        if not chars:
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)
            return

        character = Character()
        character.ParseFromString(chars[0])

        # 请求和通知均为槽位增量；完整外观只保存在角色及场景状态中。
        changed = CharacterAppearance()
        if req.HasField("appearance"):
            appearance = req.appearance
            default_appearance = CharacterAppearance()
            for field_name in Config.UPDATE_CHARACTER_APPEARANCE_FIELDS:
                value = getattr(appearance, field_name)
                if (value != getattr(default_appearance, field_name)
                        and value != getattr(character.character_appearance, field_name)):
                    setattr(
                        character.character_appearance,
                        field_name,
                        value,
                    )
                    setattr(changed, field_name, value)

        if not changed.ListFields():
            session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)
            return

        db.set_character(session.player_id, char_id, character.SerializeToString())

        # 成就: 前往时装-更换雨伞(param=2 雨伞位)
        if changed.umbrella_id:
            achieve_track.report(session, "change_umbrella", match=2)
        # 成就: 修改队长外观1次(壁纸/勋章等, 仅队长)
        if achieve_track.captain_id(session.player_id) == char_id:
            achieve_track.report(session, "appearance_change")

        # 如果更换的是badge且是队伍1号位, 同步队长徽章列
        if (
            changed.badge
            and achieve_track.captain_id(session.player_id) == char_id
        ):
            db.set_players_info(
                session.player_id, "team_leader_badge", req.appearance.badge
            )
            session.badge_id = req.appearance.badge

        rsp.appearance.CopyFrom(changed)
        session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)

        # 此通知没有玩家 ID，只能发给本人，不能用于场景广播。
        notice = CharacterAppearanceUpdateNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.appearance.CopyFrom(changed)
        session.send(MsgId.CharacterAppearanceUpdateNotice, notice, 0)

        # 只更新当前场景队伍中对应角色的外观，保留位置和副本队伍状态。
        team = session.scene_player.team
        scene_characters = [
            member for member in (team.char1, team.char2, team.char3)
            if member.char_id == char_id
        ]
        if not scene_characters:
            return
        for member in scene_characters:
            member.character_appearance.CopyFrom(character.character_appearance)
        notice = ServerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
        entry = notice.data.add(player_id=session.player_id)
        change = entry.server_data.add(
            action_type=SceneActionType.SceneActionType_UPDATE_APPEARANCE
        )
        change.player.player_id = session.player_id
        for slot in ("char1", "char2", "char3"):
            if getattr(team, slot).char_id == char_id:
                member = getattr(change.player.team, slot)
                member.char_id = char_id
                member.character_appearance.CopyFrom(changed)
        up_scene_action(session.scene_id, session.channel_id, notice)
