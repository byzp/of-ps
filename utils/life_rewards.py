"""生活玩法成功结算的共同额外奖励。"""

import random

from config import Config
from utils import item_mgr


def grant_success_bonus(session, count=1, *, pack_notice, rsp_items=None):
    """每个成功产出的物品独立判定，合并发放命中的祈愿石碎片。"""
    chance = Config.LIFE_WISH_FRAGMENT_CHANCE
    if chance <= 0 or count <= 0:
        return
    gained = sum(random.random() < chance for _ in range(count))
    if gained:
        item_mgr.grant_items(
            session.player_id, [(Config.WISH_FRAGMENT_ITEM_ID, gained)],
            pack_notice=pack_notice, rsp_items=rsp_items, session=session,
        )
