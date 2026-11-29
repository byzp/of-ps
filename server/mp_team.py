"""多人组队(MP)内存态管理 — mp 组共享模块

模块级 dict + threading.RLock 维护 team_id → 队伍状态。
仅本服组队; 跨服组队依赖互联路由, 暂不开放。
handler 内对状态的读写请统一 `with mp_team.lock:` 包裹。
"""

import base64
import itertools
import json
import logging
import math
import threading
import time

import utils.db as db
from utils.pb_create import make_PlayerBriefInfo
from server.scene_data import get_session
from proto.net_pb2 import (
    MPTeamMemberNotice,
    MPBeaconStatus,
    StatusCode,
    Vector3,
)
from network.msg_id import MsgId

# 可重入锁: handler 内嵌套调用本模块函数不会死锁
lock = threading.RLock()
logger = logging.getLogger(__name__)

# team_id → 队伍状态 dict
_teams = {}
# player_id → team_id
_player_team = {}
# 队伍 id 自增器
_id_iter = itertools.count(1)
_SNAPSHOT_VERSION = 1
_MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
_MAX_TEAMS = 4096
_MAX_FG_BYTES = 1024 * 1024


def _encode_vector(vector):
    values = [int(vector.x), int(vector.y), int(vector.z)]
    if any(not math.isfinite(value) for value in values):
        raise ValueError("team vector is invalid")
    return values


def _decode_vector(value):
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError("team vector is invalid")
    if any(
        isinstance(component, bool)
        or not isinstance(component, (int, float))
        or not math.isfinite(component)
        for component in value
    ):
        raise ValueError("team vector is invalid")
    return Vector3(x=int(value[0]), y=int(value[1]), z=int(value[2]))


def _encode_beacon(beacon):
    if beacon is None:
        return None
    return {
        "status": int(beacon["status"]),
        "position": _encode_vector(beacon["position"]),
        "rotation": _encode_vector(beacon["rotation"]),
        "scene_id": int(beacon["scene_id"]),
        "channel_id": int(beacon["channel_id"]),
        "owner_id": int(beacon["owner_id"]),
    }


def _decode_beacon(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("team beacon is invalid")
    return {
        "status": int(value["status"]),
        "position": _decode_vector(value["position"]),
        "rotation": _decode_vector(value["rotation"]),
        "scene_id": int(value["scene_id"]),
        "channel_id": int(value["channel_id"]),
        "owner_id": int(value["owner_id"]),
    }


def _encode_room(room):
    if room is None:
        return None
    fg_bytes = {}
    for player_id, blob in room.get("fg_bytes", {}).items():
        if not isinstance(blob, bytes) or len(blob) > _MAX_FG_BYTES:
            raise ValueError("team FG bytes are invalid")
        fg_bytes[str(int(player_id))] = base64.b64encode(blob).decode("ascii")
    return {
        "game_start_time": int(room.get("game_start_time", 0)),
        "ready": sorted(int(player_id) for player_id in room.get("ready", ())),
        "exited": sorted(int(player_id) for player_id in room.get("exited", ())),
        "fg_bytes": fg_bytes,
        "started": bool(room.get("started", False)),
        "ended": bool(room.get("ended", False)),
        "run_id": str(room.get("run_id", "") or ""),
    }


def _decode_room(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("team room is invalid")
    fg_bytes = {}
    for player_id, encoded in value.get("fg_bytes", {}).items():
        blob = base64.b64decode(encoded, validate=True)
        if len(blob) > _MAX_FG_BYTES:
            raise ValueError("team FG bytes are invalid")
        fg_bytes[int(player_id)] = blob
    return {
        "game_start_time": int(value.get("game_start_time", 0)),
        "ready": {int(player_id) for player_id in value.get("ready", ())},
        "exited": {int(player_id) for player_id in value.get("exited", ())},
        "fg_bytes": fg_bytes,
        "started": bool(value.get("started", False)),
        "ended": bool(value.get("ended", False)),
        "run_id": str(value.get("run_id", "") or ""),
    }


def _encode_team(team):
    return {
        "team_id": int(team["team_id"]),
        "team_name": str(team["team_name"]),
        "leader": int(team["leader"]),
        "mode_id": int(team["mode_id"]),
        "sub_mode_id": int(team["sub_mode_id"]),
        "game_mode": int(team["game_mode"]),
        "gameplay_id": int(team["gameplay_id"]),
        "max_members": int(team["max_members"]),
        "members": {
            str(int(player_id)): {
                "player_id": int(member["player_id"]),
                "character_id": int(member.get("character_id", 0)),
                "is_ready": bool(member.get("is_ready", False)),
            }
            for player_id, member in team["members"].items()
        },
        "beacon": _encode_beacon(team.get("beacon")),
        "room": _encode_room(team.get("room")),
    }


def _decode_team(value):
    if not isinstance(value, dict):
        raise ValueError("stored team is invalid")
    team_id = int(value["team_id"])
    members = {}
    for player_id, member in value["members"].items():
        player_id = int(player_id)
        if player_id <= 0 or not isinstance(member, dict):
            raise ValueError("stored team member is invalid")
        members[player_id] = {
            "player_id": player_id,
            "character_id": int(member.get("character_id", 0)),
            "is_ready": bool(member.get("is_ready", False)),
        }
    leader = int(value["leader"])
    if team_id <= 0 or not members or leader not in members:
        raise ValueError("stored team membership is invalid")
    return {
        "team_id": team_id,
        "team_name": str(value["team_name"]),
        "leader": leader,
        "mode_id": int(value["mode_id"]),
        "sub_mode_id": int(value["sub_mode_id"]),
        "game_mode": int(value["game_mode"]),
        "gameplay_id": int(value["gameplay_id"]),
        "max_members": int(value["max_members"]),
        "members": members,
        "beacon": _decode_beacon(value.get("beacon")),
        "room": _decode_room(value.get("room")),
    }


def _persist():
    """队伍状态快照落库(kv player_id=0), 创建/加入/退出等变更后调用"""
    try:
        with db.transaction():
            snapshot = {
                "version": _SNAPSHOT_VERSION,
                "id": next(_id_iter),
                "teams": [_encode_team(team) for team in _teams.values()],
            }
            payload = json.dumps(
                snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            if len(payload) > _MAX_SNAPSHOT_BYTES:
                raise ValueError("team snapshot is too large")
            db.set_kv(0, "mp_teams", "snapshot", payload)
    except Exception:
        logger.exception("Unable to persist MP team snapshot")


def _restore():
    global _id_iter
    try:
        raw = db.get_kv(0, "mp_teams", "snapshot", b"")
        if not raw:
            return
        if not isinstance(raw, bytes) or len(raw) > _MAX_SNAPSHOT_BYTES:
            raise ValueError("stored team snapshot size is invalid")
        snapshot = json.loads(raw.decode("utf-8"))
        if not isinstance(snapshot, dict) or snapshot.get("version") != _SNAPSHOT_VERSION:
            raise ValueError("stored team snapshot version is invalid")
        teams = snapshot.get("teams")
        if not isinstance(teams, list) or len(teams) > _MAX_TEAMS:
            raise ValueError("stored team snapshot teams are invalid")
        restored = {}
        player_team = {}
        next_id = 1
        for encoded in teams:
            team = _decode_team(encoded)
            team_id = team["team_id"]
            if team_id in restored or len(team["members"]) > team["max_members"]:
                raise ValueError("stored team snapshot membership is invalid")
            restored[team_id] = team
            next_id = max(next_id, team_id + 1)
            for player_id in team["members"]:
                if player_id in player_team:
                    raise ValueError("stored player belongs to multiple teams")
                player_team[player_id] = team_id
        start_id = max(next_id, int(snapshot.get("id", next_id)))
        _teams.clear()
        _player_team.clear()
        _teams.update(restored)
        _player_team.update(player_team)
        _id_iter = itertools.count(start_id)
    except Exception:
        logger.exception("Unable to restore MP team snapshot")


_restore()

MAX_MEMBERS = 4  # 默认队伍上限


# 状态操作(调用方需持有 lock)
def create_team(player_id, team_name, mode_id, sub_mode_id, character_id):
    """创建队伍, 调用方需保证 player_id 不在其他队伍中"""
    with lock:
        team_id = next(_id_iter)
        team = {
            "team_id": team_id,
            "team_name": team_name,
            "leader": player_id,
            "mode_id": mode_id,
            "sub_mode_id": sub_mode_id,
            "game_mode": 0,  # EMultiplayerPlayMode 默认模式
            "gameplay_id": 0,
            "max_members": MAX_MEMBERS,
            # player_id → {player_id, character_id, is_ready}
            "members": {},
            # 信标: None 或 {status, position(Vector3), rotation(Vector3),
            # scene_id, channel_id, owner_id}
            "beacon": None,
            # 游戏房间: None 或 {game_start_time(ms), ready(set), exited(set), fg_bytes(dict)}
            "room": None,
        }
        _add_member(team, player_id, character_id)
        _teams[team_id] = team
        _persist()
        return team


def _add_member(team, player_id, character_id):
    team["members"][player_id] = {
        "player_id": player_id,
        "character_id": character_id,
        "is_ready": False,
    }
    _player_team[player_id] = team["team_id"]
    _persist()


def get_team(team_id):
    with lock:
        return _teams.get(team_id)


def get_team_by_player(player_id):
    with lock:
        team_id = _player_team.get(player_id)
        if team_id is None:
            return None
        return _teams.get(team_id)


def join_team(team_id, player_id, character_id):
    """加入队伍, 返回 (team, status)"""
    with lock:
        if _player_team.get(player_id) is not None:
            return None, StatusCode.StatusCode_MP_ALREADY_IN_TEAM
        team = _teams.get(team_id)
        if team is None:
            return None, StatusCode.StatusCode_MP_TEAM_NOT_EXIST
        if len(team["members"]) >= team["max_members"]:
            return None, StatusCode.StatusCode_MP_TEAM_FULL
        if team["room"] is not None:
            return None, StatusCode.StatusCode_MP_TEAM_GAME_STARTED
        _add_member(team, player_id, character_id)
        return team, StatusCode.StatusCode_OK


def remove_member(player_id):
    """把玩家移出所在队伍。
    返回 (team_or_None, team_id): 队伍解散(空了)时 team 为 None。
    队长退出时自动转移队长给最早入队的成员。
    """
    with lock:
        team_id = _player_team.pop(player_id, None)
        if team_id is None:
            return None, 0
        team = _teams.get(team_id)
        if team is None:
            return None, team_id
        team["members"].pop(player_id, None)
        if team["room"] is not None:
            team["room"]["ready"].discard(player_id)
            team["room"]["exited"].discard(player_id)
        if not team["members"]:
            # 队伍空了, 直接销毁
            _teams.pop(team_id, None)
            _persist()
            return None, team_id
        if team["leader"] == player_id:
            # 队长转移(dict 保持插入序, 取最早入队成员)
            team["leader"] = next(iter(team["members"]))
        _persist()
        return team, team_id


def dismiss_team(team_id):
    """解散队伍, 返回原成员 player_id 列表"""
    with lock:
        team = _teams.pop(team_id, None)
        if team is None:
            return []
        member_ids = list(team["members"].keys())
        for pid in member_ids:
            if _player_team.get(pid) == team_id:
                _player_team.pop(pid, None)
        _persist()
        return member_ids


def can_start(team):
    """信标能否开始: 队长默认视为已准备, 其余成员全部准备"""
    for pid, m in team["members"].items():
        if pid == team["leader"]:
            continue
        if not m["is_ready"]:
            return False
    return True


# protobuf 填充辅助(只读 team 状态, 调用方需持有 lock)
def fill_mode_info(team, mode_pb):
    mode_pb.mode_id = team["mode_id"]
    mode_pb.sub_mode_id = team["sub_mode_id"]
    mode_pb.game_mode = team["game_mode"]
    mode_pb.gameplay_id = team["gameplay_id"]


def fill_team_base(team, base_pb):
    fill_mode_info(team, base_pb.mode_info)
    base_pb.team_id = team["team_id"]
    base_pb.team_name = team["team_name"]
    base_pb.current_members = len(team["members"])
    base_pb.max_members = team["max_members"]


def fill_team_members(team, members_pb):
    members_pb.leader = team["leader"]
    for pid, m in team["members"].items():
        p = members_pb.members[pid]
        p.player_id = pid
        try:
            make_PlayerBriefInfo(pid, p.player_brief)
        except Exception:
            pass  # 玩家数据缺失时容错
        char_id = m["character_id"]
        try:
            if not char_id:
                char_id = db.get_players_info(pid, "character_id")[0]
            blobs = db.get_characters(pid, char_id) if char_id else []
            if blobs:
                p.player_info.character.ParseFromString(blobs[0])
        except Exception:
            pass


def fill_team_detail(team, detail_pb):
    fill_team_base(team, detail_pb.base)
    fill_team_members(team, detail_pb.members)


def fill_beacon(team, beacon_pb):
    """把队伍信标状态填进 MPBeacon(无信标时填 UNPLACED)"""
    beacon = team["beacon"]
    beacon_pb.owner_id = team["leader"]
    beacon_pb.name = team["team_name"]
    fill_mode_info(team, beacon_pb.mode_info)
    for pid, m in team["members"].items():
        beacon_pb.members[pid] = m["is_ready"] or pid == team["leader"]
    beacon_pb.can_start = can_start(team)
    if beacon is None:
        beacon_pb.status = MPBeaconStatus.MPBeaconStatus_UNPLACED
        return
    beacon_pb.status = beacon["status"]
    beacon_pb.position.CopyFrom(beacon["position"])
    beacon_pb.rotation.CopyFrom(beacon["rotation"])
    beacon_pb.scene_id = beacon["scene_id"]
    beacon_pb.channel_label = beacon["channel_id"]


# 通知推送
def send_to_players(player_ids, msg_id, notice):
    """向指定玩家集合推送 Notice(packet_id=0), 仅本服在线玩家"""
    targets = set(player_ids)
    for s in get_session():
        if s.player_id in targets:
            s.send(msg_id, notice, 0)


def broadcast(team, msg_id, notice, exclude=None):
    """向队内所有(本服在线)成员推送 Notice"""
    member_ids = set(team["members"].keys())
    if exclude is not None:
        member_ids.discard(exclude)
    send_to_players(member_ids, msg_id, notice)


def notify_members(team, exclude=None):
    """成员变化推 MPTeamMemberNotice"""
    notice = MPTeamMemberNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.team_id = team["team_id"]
    fill_team_members(team, notice.members)
    broadcast(team, MsgId.MPTeamMemberNotice, notice, exclude)  # 2458
