import json
import re

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GetArchiveInfoReq, GetArchiveInfoRsp, StatusCode

from config import Config
import utils.db as db
from utils import tutorial_state
from utils.res_loader import table_rows


@packet_handler(MsgId.GetArchiveInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetArchiveInfoReq()
        req.ParseFromString(data)

        rsp = GetArchiveInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        stored = db.get_archive_entry(session.player_id, req.key)
        value = tutorial_state.archive_value(req.key, stored)
        if value != stored:
            db.set_archive_entry(session.player_id, req.key, value)
        if Config.SKIP_QUESTS and (
            match := re.fullmatch(r"Scene\d+(Challenge|Riddle)Type", req.key)
        ):
            kind = match.group(1)
            sheet = kind.lower()
            types = sorted({
                row.get("new_" + sheet + "_type", 0)
                for row in table_rows(kind, sheet) if isinstance(row, dict)
            })
            rsp.value = json.dumps({
                "Datas": [{kind + "Type": value, "Value": 1} for value in types]
            }, separators=(",", ":"))
        elif value is not None:
            rsp.value = str(value)
        elif req.key == "BlessingTreeTutotal":
            rsp.value = "1"
        session.send(MsgId.GetArchiveInfoRsp, rsp, packet_id)  # 1213,1214
