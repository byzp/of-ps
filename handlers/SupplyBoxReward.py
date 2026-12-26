from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import random
import time

from proto.net_pb2 import (
    SupplyBoxRewardReq,
    SupplyBoxRewardRsp,
    StatusCode,
    PackNotice,
)
from utils import item_mgr
import utils.db as db
from utils import achieve_track
from utils import supply_box

"""
# 补给箱领奖 1893 1894
每10-30分钟生成一轮50-100金币，未领取轮次累计；每次领取10%概率给1-3星石。
下次生成时间持久化于players.supply_box_next，从上一轮时间继续推进。
"""


@packet_handler(MsgId.SupplyBoxRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with item_mgr.player_lock(session.player_id):
            self._reward(session, data, packet_id)

    def _reward(self, session, data, packet_id):
        req = SupplyBoxRewardReq()
        req.ParseFromString(data)

        rsp = SupplyBoxRewardRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 冷却校验: 未到 next_reward_time 不重复发放
        now = int(time.time())
        next_ts = supply_box.next_reward_time(session.player_id)
        if now < next_ts:
            rsp.status = StatusCode.StatusCode_FAIL
            rsp.next_reward_time = next_ts
            session.send(MsgId.SupplyBoxRewardRsp, rsp, packet_id)  # 1893,1894
            return

        pack = PackNotice(status=StatusCode.StatusCode_OK)
        coins = 0
        while next_ts <= now:
            coins += random.randint(*Config.SUPPLY_BOX_COIN_COUNT)
            next_ts += supply_box.interval_seconds()
        rewards = [(Config.SUPPLY_BOX_COIN_ITEM_ID, coins)]
        if random.random() < Config.SUPPLY_BOX_STAR_CHANCE:
            rewards.append((Config.STAR_STONE_ITEM_ID, random.randint(*Config.SUPPLY_BOX_STAR_COUNT)))
        with achieve_track.batch(session):
            item_mgr.grant_items(
                session.player_id,
                rewards,
                rsp_items=rsp.items,
                pack_notice=pack,
                session=session,
            )
            rsp.next_reward_time = next_ts
            db.set_supply_box_next(session.player_id, rsp.next_reward_time)
            achieve_track.report(session, "supply_box")
            session.send(MsgId.SupplyBoxRewardRsp, rsp, packet_id)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
