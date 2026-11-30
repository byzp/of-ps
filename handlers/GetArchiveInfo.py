import json
import re

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GetArchiveInfoReq, GetArchiveInfoRsp, StatusCode

from config import Config
import utils.db as db
from utils.res_loader import table_rows


@packet_handler(MsgId.GetArchiveInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetArchiveInfoReq()
        req.ParseFromString(data)

        rsp = GetArchiveInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        stored = db.get_archive_entry(session.player_id, req.key)
        if Config.SKIP_QUESTS and req.key.startswith("引导图片_"):
            # 客户端逐个查询遮罩引导；任务已跳过时目标按钮可能已不存在。
            rsp.value = "已显示"
        elif Config.SKIP_QUESTS and req.key == "BeginnerGuideKey":
            # BeginnerGuideSystem使用“已完成ID列表;进行中ID列表”，列表以逗号分隔。
            rsp.value = ",".join(
                str(row["i_d"]) for row in table_rows("Guide", "guide")
                if isinstance(row, dict) and row.get("i_d")
            ) + ";"
        elif Config.SKIP_QUESTS and req.key == "首次抽卡":
            rsp.value = "1"
        elif Config.SKIP_QUESTS and (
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
        elif stored is not None:
            rsp.value = str(stored)
        elif req.key == "BlessingTreeTutotal":
            rsp.value = "1"
        session.send(MsgId.GetArchiveInfoRsp, rsp, packet_id)  # 1213,1214
