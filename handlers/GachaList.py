from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GachaListReq, GachaListRsp, StatusCode
from utils.res_loader import res
from config import Config
from utils import gacha_state


@packet_handler(MsgId.GachaListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = GachaListRsp()
        rsp.status = StatusCode.StatusCode_OK
        rows = {row["i_d"]: row for row in res["Gacha"]["info"]["datas"]}
        for gacha_id in Config.GACHA_VISIBLE_IDS:
            data = rows.get(gacha_id)
            if not data:
                continue
            tmp = rsp.gachas.add()
            gacha_state.fill_info(session.player_id, gacha_id, data, tmp)
        session.send(MsgId.GachaListRsp, rsp, packet_id)  # 1443,1444
