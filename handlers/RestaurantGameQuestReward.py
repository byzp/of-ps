from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    RestaurantGameQuestRewardReq,
    RestaurantGameQuestRewardRsp,
    QuestStatus,
    StatusCode,
    PackNotice,
)

from utils import restaurant_game_store as store
from utils import item_mgr
from handlers.RestaurantGameInfo import notify_day_refresh


@packet_handler(MsgId.RestaurantGameQuestRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = RestaurantGameQuestRewardReq()
        req.ParseFromString(data)

        rsp = RestaurantGameQuestRewardRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.activity_id = req.activity_id

        cfg = store.get_quests(req.activity_id).get(req.quest_id)
        if not cfg:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(
                MsgId.RestaurantGameQuestRewardRsp, rsp, packet_id
            )  # 2739,2740
            return

        # 餐厅状态为玩家私有, handler 单线程执行, 不需要全局锁
        state = store.get_state(session.player_id, req.activity_id)
        status = store.quest_status(state, cfg)
        if status == QuestStatus.QuestStatus_Finish:
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
        elif status != QuestStatus.QuestStatus_Completed:
            rsp.status = StatusCode.StatusCode_FAIL
        else:
            store.mark_quest_rewarded(state, cfg)
        store.save_state(session.player_id, req.activity_id, state)

        notice = None
        if rsp.status == StatusCode.StatusCode_OK:
            # 任务奖励: restaurant_game_quest 的
            # game_coin_i_d x game_coin(1601 小游戏金币) +
            rewards = []
            if cfg.get("game_coin_i_d") and cfg.get("game_coin"):
                rewards.append((cfg["game_coin_i_d"], cfg["game_coin"]))
            if cfg.get("game_integral_item") and cfg.get("game_integral"):
                rewards.append((cfg["game_integral_item"], cfg["game_integral"]))
            notice = PackNotice()
            notice.status = StatusCode.StatusCode_OK
            item_mgr.grant_items(
                session.player_id,
                rewards,
                rsp_items=rsp.item_details,
                pack_notice=notice,
                session=session,
            )

        rsp.quest.quest_id = req.quest_id
        rsp.quest.status = store.quest_status(state, cfg)
        session.send(MsgId.RestaurantGameQuestRewardRsp, rsp, packet_id)  # 2739,2740
        if notice is not None:
            session.send(MsgId.PackNotice, notice, 0)  # 1400
        notify_day_refresh(session, state, req.activity_id)
