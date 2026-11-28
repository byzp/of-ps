from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GetCharacterAchievementUnlockPaymentReq,
    GetCharacterAchievementUnlockPaymentRsp,
    StatusCode,
    PackNotice,
)

from utils import character_achievement, shop_state

"""
# 付费解锁角色成就 1483 1484
解锁状态持久化在 Character.is_unlock_payment(characters 表 blob, 重启不丢,
GetCharacterAchievementAward 领付费档时校验该位)。
费用由 Character.shop_i_d 对应的 Shop 商品配置提供，每个角色独立购买一次。
这里只解锁进阶奖励组，达成各档条件后再由领奖请求领取。
"""


@packet_handler(MsgId.GetCharacterAchievementUnlockPaymentReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetCharacterAchievementUnlockPaymentReq()
        req.ParseFromString(data)

        rsp = GetCharacterAchievementUnlockPaymentRsp()
        rsp.character_id = req.character_id

        notice = PackNotice(status=StatusCode.StatusCode_OK)
        with shop_state.purchase_lock(session.player_id):
            rsp.status, updated, _ = character_achievement.unlock_payment(
                session.player_id, req.character_id, notice
            )
        if updated is not None:
            rsp.is_unlock = True
            notice.items.add().CopyFrom(updated)
            rsp.update_item.extend(notice.items)
        session.send(
            MsgId.GetCharacterAchievementUnlockPaymentRsp, rsp, packet_id
        )  # 1483,1484
        if notice.items:
            session.send(MsgId.PackNotice, notice, 0)
