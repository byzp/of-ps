from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import IntervalQuickReq, IntervalQuickRsp, PackNotice, StatusCode
import utils.garden_state as garden_state
import utils.db as db

"""
# 快速完成自己的间隙 1837 1838
剩余时间每分钟10星石，不足一分钟向上取整。
"""


@packet_handler(MsgId.IntervalQuickReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with garden_state.interval_lock(session.player_id):
            self._quick(session, data, packet_id)

    def _quick(self, session, data, packet_id):
        req = IntervalQuickReq()
        req.ParseFromString(data)

        rsp = IntervalQuickRsp()

        info = garden_state.get_interval(session.player_id)
        if info is None or not info["finish_time"]:
            rsp.status = StatusCode.StatusCode_INTERVAL_NOT_EXISTS
            session.send(MsgId.IntervalQuickRsp, rsp, packet_id)  # 1837,1838
            return

        rsp.explore_id = info["interval_id"]
        rsp.finish_time = info["finish_time"]

        now = garden_state.now_ms()
        if info["finish_time"] <= now:
            # 已经完成, 无需(也不能)再快速完成
            rsp.status = StatusCode.StatusCode_INTERVAL_FINISH
            session.send(MsgId.IntervalQuickRsp, rsp, packet_id)  # 1837,1838
            return

        # 时间戳为毫秒，每个未满分钟按一分钟收费。
        pack = None
        cfg = garden_state.interval_cfg(info["interval_id"])
        cost_item = cfg.get("quick_need_item", 0) if cfg else 0
        cost_num = ((info["finish_time"] - now + 59999) // 60000
                    * Config.INTERVAL_SPEEDUP_ITEMS_PER_MINUTE)
        if not cost_item:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.IntervalQuickRsp, rsp, packet_id)
            return
        if cost_item and cost_num:
            total = garden_state.consume_stack_item(
                session.player_id, cost_item, cost_num
            )
            if total is None:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.IntervalQuickRsp, rsp, packet_id)  # 1837,1838
                return
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            pack.items.add().CopyFrom(total)

        rsp.status = StatusCode.StatusCode_OK
        info["finish_time"] = now
        rsp.finish_time = info["finish_time"]
        garden_state.set_interval(session.player_id, info)

        session.send(MsgId.IntervalQuickRsp, rsp, packet_id)  # 1837,1838
        if pack is not None:
            session.send(MsgId.PackNotice, pack, 0)  # 背包变化通知
        garden_state.notify_interval_change(session.player_id, info)
