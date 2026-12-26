
from proto.net_pb2 import Character as PbChar

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    GardenPlaceCharacterReq,
    GardenPlaceCharacterRsp,
    GardenPlaceCharacterNotice,
    ScenePlacedCharacter,
    StatusCode,
)
import utils.db as db
from utils.pb_create import (
    make_SceneCharacterOutfitPreset,
    make_scene_placed_characters,
    _effective_outfit_preset,
)
from server import scene_data

"""
# 放置角色到花园家具 2625 2626(广播 2628)
# 校验: 自带座位直接使用场景ID，玩家家具座位查询摆放记录；角色已拥有且座位可用
# 持久化: garden_placements 表  {"furniture_id:seat_id": character_id}
# 进花园/查花园信息时由 replay_placements 重放通知
"""


def load_placements(player_id):

    return db.get_placements(player_id)


def save_placements(player_id, placements):
    db.set_placements(player_id, placements)


def _placed_notice(player_id, character_id, furniture_id, seat_id, remove=False):
    """构造单条放置/移除通知(含角色当前外观预设)"""
    notice = GardenPlaceCharacterNotice()
    notice.status = StatusCode.StatusCode_OK
    if remove:
        notice.remove_character_id = character_id
        return notice
    ch = ScenePlacedCharacter()
    ch.character_id = character_id
    ch.furniture_id = furniture_id
    ch.seat_id = seat_id
    chars = db.get_characters(player_id, character_id)
    if chars:

        c = PbChar()
        c.ParseFromString(chars[0])
        preset = _effective_outfit_preset(c)
        if preset is not None:
            make_SceneCharacterOutfitPreset(player_id, preset, ch.outfit_preset)
    notice.character.CopyFrom(ch)
    return notice


def replay_placements(session):
    """进入花园/打开花园面板时重放全部已放置角色(客户端恢复椅子上的角色)"""
    if session.scene_id != 9999:
        return
    for character in make_scene_placed_characters(session.channel_id):
        notice = GardenPlaceCharacterNotice(status=StatusCode.StatusCode_OK)
        notice.character.CopyFrom(character)
        session.send(MsgId.GardenPlaceCharacterNotice, notice, 0)


@packet_handler(MsgId.GardenPlaceCharacterReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GardenPlaceCharacterReq()
        req.ParseFromString(data)
        with scene_data.lock_chair:
            self._place(session, req, packet_id)

    def _place(self, session, req, packet_id):

        rsp = GardenPlaceCharacterRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.character_id = req.character_id
        rsp.furniture_id = req.furniture_id
        rsp.seat_id = req.seat_id
        rsp.is_remove = req.is_remove

        placements = load_placements(session.player_id)
        seat_key = f"{req.furniture_id}:{req.seat_id}"

        if req.is_remove:
            # 客户端收回角色只提交character_id，不带家具和座位编号。
            if req.character_id:
                seat_key = next((key for key, cid in placements.items() if cid == req.character_id), None)
            removed = placements.get(seat_key)
            if removed is None:
                rsp.status = StatusCode.StatusCode_FURNITURE_NOT_EXIST
                session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                return
            furniture_id, seat_id = map(int, seat_key.split(":"))
            rsp.character_id = removed
            rsp.furniture_id = furniture_id
            rsp.seat_id = seat_id
            db.remove_placement(session.player_id, furniture_id, seat_id)
        elif req.character_id:
            # 自带座位使用非负场景ID，不在furnitures表中；摆放家具使用负实例ID。
            if req.furniture_id < 0:
                furniture_row = db.get_furniture(
                    session.scene_id,
                    session.channel_id,
                    session.player_id,
                    -req.furniture_id,
                )
                holding = session.scene_player.status
                if not furniture_row or (holding.id == 7001 and holding.value1 == -req.furniture_id):
                    rsp.status = StatusCode.StatusCode_FURNITURE_NOT_EXIST
                    session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                    return
            # 角色必须已拥有
            chars = db.get_characters(session.player_id, req.character_id)
            if not chars:
                rsp.status = (
                    StatusCode.StatusCode_GARDEN_PLACE_CHARACTER_CONDITION_NOT_MET
                )
                session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                return
            # 不能与当前队伍角色重复(角色正在队伍中)
            team_info = db.get_players_info(session.player_id, "team")
            if team_info:
                team_ids = set(team_info[0])
            else:
                team_ids = set()
            if req.character_id in team_ids:
                rsp.status = StatusCode.StatusCode_CHARACTER_IN_TEAM
                session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                return
            # 角色已被放置在其他座位
            for other_key, other_cid in placements.items():
                if other_cid == req.character_id and other_key != seat_key:
                    rsp.status = StatusCode.StatusCode_CHARACTER_PLACED
                    session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                    return
            if scene_data.chair_occupied(
                session.scene_id, session.channel_id, req.furniture_id, req.seat_id,
            ):
                rsp.status = StatusCode.StatusCode_FURNITURE_OCCUPY
                session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                return
            # 座位已被其他角色占用
            occupant = placements.get(seat_key)
            if occupant and int(occupant) != req.character_id:
                rsp.status = StatusCode.StatusCode_FURNITURE_OCCUPY
                session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
                return
            placements[seat_key] = req.character_id
            db.set_placement(
                session.player_id, req.furniture_id, req.seat_id, req.character_id
            )
        else:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)
            return

        session.send(MsgId.GardenPlaceCharacterRsp, rsp, packet_id)

        # 广播放置/移除通知(同花园场景频道所有玩家, 含自己)
        notice = _placed_notice(
            session.player_id,
            rsp.character_id,
            rsp.furniture_id,
            rsp.seat_id,
            remove=req.is_remove,
        )
        scene_data.broadcast_scene(
            session.scene_id, session.channel_id, MsgId.GardenPlaceCharacterNotice, notice, source=session
        )
