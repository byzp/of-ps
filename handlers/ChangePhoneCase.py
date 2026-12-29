from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ChangePhoneCaseReq,
    ChangePhoneCaseRsp,
    SceneActionType,
    ServerSceneSyncDataNotice,
    StatusCode,
)
from server.scene_data import up_scene_action
from network.remote_link import sync_player

import utils.db as db
from utils.res_loader import res


@packet_handler(MsgId.ChangePhoneCaseReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangePhoneCaseReq()
        req.ParseFromString(data)

        rsp = ChangePhoneCaseRsp()

        phone_resource = res.get("Phone")
        phone_table = phone_resource.get("phone") if isinstance(phone_resource, dict) else None
        phone_rows = phone_table.get("datas") if isinstance(phone_table, dict) else None
        _cases = set()
        if isinstance(phone_rows, (list, tuple)):
            for phone in phone_rows:
                if isinstance(phone, dict) and "i_d" in phone:
                    _cases.add(int(phone["i_d"]))
        if _cases and req.phone_case not in _cases:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ChangePhoneCaseRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK
        rsp.phone_case = req.phone_case

        db.set_phone_case(session.player_id, req.phone_case)
        session.scene_player.phone_case = req.phone_case

        session.send(MsgId.ChangePhoneCaseRsp, rsp, packet_id)  # 更换手机壳 1539 1540

        notice = ServerSceneSyncDataNotice(status=StatusCode.StatusCode_OK)
        entry = notice.data.add(player_id=session.player_id)
        server_data = entry.server_data.add()
        server_data.action_type = SceneActionType.SceneActionType_UPDATE_PHONE_CASE
        server_data.player.CopyFrom(session.scene_player)
        up_scene_action(session.scene_id, session.channel_id, notice)
        sync_player(session)
