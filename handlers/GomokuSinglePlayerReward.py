from config import Config
from network.msg_id import MsgId
from network.packet_handler import PacketHandler, packet_handler
from proto.net_pb2 import GomokuSinglePlayerRewardReq, GomokuSinglePlayerRewardRsp, PackNotice, StatusCode
from utils import game_coin, gomoku_single, item_mgr


@packet_handler(MsgId.GomokuSinglePlayerRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GomokuSinglePlayerRewardReq()
        req.ParseFromString(data)
        with gomoku_single.player_lock(session.player_id):
            self._settle(session, req, packet_id)

    def _settle(self, session, req, packet_id):
        payload = req.SerializeToString()
        cached = session.gomoku_single_result
        if cached is not None and cached[:2] == (packet_id, payload):
            rsp = GomokuSinglePlayerRewardRsp.FromString(cached[2])
            session.send(MsgId.GomokuSinglePlayerRewardRsp, rsp, packet_id)
            return
        rsp = GomokuSinglePlayerRewardRsp(status=StatusCode.StatusCode_OK)
        won = gomoku_single.outcome(req)
        if won is None:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.GomokuSinglePlayerRewardRsp, rsp, packet_id)
            return
        rsp.is_self_win = won
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        if req.is_use_game_coin:
            spent, coins = game_coin.spend_up_to(session.player_id, Config.GOMOKU_MAX_GAME_COINS)
            if not spent:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.GomokuSinglePlayerRewardRsp, rsp, packet_id)
                return
            pack.items.add().CopyFrom(coins)
            points = Config.GOMOKU_WIN_POINTS_PER_COIN if won else Config.GOMOKU_LOSE_POINTS_PER_COIN
            item_mgr.grant_items(
                session.player_id, [(Config.GOMOKU_POINT_ITEM_ID, points * spent)],
                rsp_items=rsp.items, pack_notice=pack, session=session,
            )
        session.gomoku_single_result = (packet_id, payload, rsp.SerializeToString())
        session.send(MsgId.GomokuSinglePlayerRewardRsp, rsp, packet_id)
        if pack.items:
            session.send(MsgId.PackNotice, pack, 0)
