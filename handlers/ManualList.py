from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import ManualListRsp, StatusCode, RewardStatus

from utils.manual_res import iter_flags
import utils.db as db
from config import Config
from utils import flag_state
from utils import manual_state

"""
# 手册旗帜列表 1861 1862
旗帜来源 utils/manual_res.iter_flags(与 ManualFlagReward 相同遍历):
仅下发玩家实际发现的地标，领取状态从manual_flag记录恢复。
秘境旗标经 Flag.relation_i_d -> Dungeon.dengeon_quest_i_d 关联任务完成数量。
"""


@packet_handler(MsgId.ManualListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = manual_state.listing(session)
        session.send(MsgId.ManualListRsp, rsp, packet_id)  # 1861,1862
