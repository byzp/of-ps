from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    RestaurantGameInfoReq,
    RestaurantGameInfoRsp,
    RestaurantGameDayNotice,
    StatusCode,
)

from utils import restaurant_game_store as store


def fill_dungeon_info(info, state, activity_id):
    """填充 RestaurantGameDungeonInfo 的关卡与顾客"""
    info.dungeon_id = state["dungeon_id"]
    for customer_index, c in state["customers"].items():
        cu = info.customer_list.add()
        cu.customer_index = customer_index
        cu.food = c["food"]
        cu.status = c["status"]
    for quest_id, cfg in sorted(store.get_quests(activity_id).items()):
        q = info.question_info.add()
        q.quest_id = quest_id
        q.status = store.quest_status(state, cfg)


def notify_day_refresh(session, state, activity_id):
    """购买/合成及领奖回包不含关卡，跨日时另发原生刷新通知。"""
    if state.get("day_refreshed"):
        notice = RestaurantGameDayNotice(status=StatusCode.StatusCode_OK, activity_id=activity_id)
        fill_dungeon_info(notice.dungeon_info, state, activity_id)
        session.send(MsgId.RestaurantGameDayNotice, notice, 0)


@packet_handler(MsgId.RestaurantGameInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = RestaurantGameInfoReq()
        req.ParseFromString(data)

        rsp = RestaurantGameInfoRsp()
        rsp.activity_id = req.activity_id
        if not store.get_desk_bags(req.activity_id) and not store.get_quests(
            req.activity_id
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.RestaurantGameInfoRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK
        # 配置来自 RestaurantGame.json，状态和每日刷新记录持久化到数据库。
        state = store.get_state(session.player_id, req.activity_id)
        bags = store.get_desk_bags(req.activity_id)
        bag_cfgs = {b.get("bag_i_d"): b for b in bags}
        for index, food in state["grids"].items():
            grid = rsp.grid_list.add()
            grid.index = index
            grid.food = food
            # 格子解锁: restaurant_desk_bag.unlock_dungon_i_d(需通关对应关卡)
            grid.is_un_lock = store.grid_unlocked(state, bag_cfgs.get(index, {}))
        fill_dungeon_info(rsp.dungeon_info, state, req.activity_id)
        store.save_state(session.player_id, req.activity_id, state)
        session.send(MsgId.RestaurantGameInfoRsp, rsp, packet_id)  # 2731,2732
