from abc import ABC, abstractmethod
from functools import wraps

from network.msg_id import MsgId
from proto import net_pb2


_PLAYER_FIELDS = frozenset((
    "player_id", "friend_id", "target_player_id", "from_player_id", "target_id",
))
_REQUEST_TYPES = {
    value: getattr(net_pb2, name) for name, value in vars(MsgId).items()
    if name.endswith("Req") and isinstance(value, int) and hasattr(net_pb2, name)
}


def _player_ids(msg_id, request_type, peer_fields, session, data):
    from utils import db

    player_ids = [session.player_id]
    if peer_fields or msg_id == MsgId.VerifyLoginTokenReq:
        request = request_type.FromString(data)
        player_ids.extend(getattr(request, field) for field in peer_fields)
        if msg_id == MsgId.VerifyLoginTokenReq:
            player_ids.append(int(db.get_user_id(request.sdk_uid or "9000000")))
    if msg_id == MsgId.DoLikesReq:
        # 点赞同时更新花园主人的累计值；频道归属与实际 handler 共用解析。
        from utils import garden_state
        player_ids.append(garden_state.channel_owner_id(session))
    return player_ids


class PacketHandler(ABC):
    __slots__ = ()

    @abstractmethod
    def handle(self, session, data: bytes, packet_id: int = 0):
        pass


def packet_handler(msg_id: int):
    """注册并锁住处理器的完整业务过程，包含通知入队和直接调用路径。"""

    def decorator(cls):
        cls.msg_id = msg_id
        request_type = _REQUEST_TYPES.get(msg_id)
        peer_fields = tuple(
            field.name for field in request_type.DESCRIPTOR.fields
            if field.name in _PLAYER_FIELDS and not field.is_repeated
        ) if request_type is not None else ()
        handle = cls.handle

        @wraps(handle)
        def locked_handle(self, session, data: bytes, packet_id: int = 0):
            from utils import db

            ids = _player_ids(msg_id, request_type, peer_fields, session, data)
            with db.player_scope(*ids):
                if not getattr(session, "running", True):
                    return None
                return handle(self, session, data, packet_id)

        cls.handle = locked_handle
        return cls

    return decorator
