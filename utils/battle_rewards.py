"""战斗结算角色经验；曲线取资源，奖励量由可证实的战斗配置提供。"""

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import Character, PackNotice, TeamCharExpUpdateNotice, StatusCode
import utils.db as db
from utils import achieve_track, character_progression


def grant_character_exp(session, kind, battle_id):
    amount = Config.BATTLE_CHARACTER_EXP.get((kind, battle_id), 0)
    if not amount:
        return
    team = db.get_players_info(session.player_id, "team")[0]
    notice = TeamCharExpUpdateNotice(status=StatusCode.StatusCode_OK)
    pack = PackNotice(status=StatusCode.StatusCode_OK)
    with achieve_track.batch(session):
        for character_id in dict.fromkeys(team):
            if not character_id:
                continue
            blob = db.get_characters(session.player_id, character_id)
            if not blob:
                continue
            character = Character()
            character.ParseFromString(blob[0])
            previous_level = character.level
            curve = character_progression.level_curve(character_id)
            if not character_progression.add_exp(character, amount, curve):
                continue
            db.set_character(
                session.player_id, character_id, character.SerializeToString()
            )
            notice.char_levels.add(
                character_id=character_id, level=character.level, exp=character.exp
            )
            if character.level != previous_level:
                character_progression.unlock_level_heads(session, character, pack)
                achieve_track.report(
                    session,
                    "character_level",
                    match=character_id,
                    level=character.level,
                )
                achieve_track.character_level_count(session)
                if achieve_track.captain_id(session.player_id) == character_id:
                    achieve_track.captain_level(session, character.level)
                character_progression.update_scene_level(session, character)
        if notice.char_levels:
            session.send(MsgId.TeamCharExpUpdateNotice, notice, 0)
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)
