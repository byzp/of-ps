"""好友申请确认后的共同通知与成就计数。"""

from network.msg_id import MsgId
from proto.net_pb2 import FriendHandleNotice, FriendHandleType, StatusCode
from server.scene_data import get_session
from utils import achieve_track


def notify_accepted(session, friend_id):
    """好友关系落库后，按正常同意流程计数并通知双方。"""
    achieve_track.report(session, "new_friend")
    notice = FriendHandleNotice(
        status=StatusCode.StatusCode_OK,
        type=FriendHandleType.FriendHandleType_ADD,
        target_player_id=friend_id,
    )
    session.send(MsgId.FriendHandleNotice, notice, 0)
    for other in get_session():
        if other.player_id == friend_id:
            target_notice = FriendHandleNotice(
                status=StatusCode.StatusCode_OK,
                type=FriendHandleType.FriendHandleType_ADD,
                target_player_id=session.player_id,
            )
            other.send(MsgId.FriendHandleNotice, target_notice, 0)
            break
