from server import scene_data as _sd

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    ServerSceneSyncDataNotice,
    SceneActionType,
    UpdatePlayerAppearanceReq,
    UpdatePlayerAppearanceRsp,
    StatusCode,
)
import utils.db as db
from utils.res_loader import res
from network.remote_link import sync_player


@packet_handler(MsgId.UpdatePlayerAppearanceReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UpdatePlayerAppearanceReq()
        req.ParseFromString(data)

        rsp = UpdatePlayerAppearanceRsp()

        # 挂件须在 Pendant.pendant 配置内(0=无)
        _pends = {
            p["i_d"] for p in res.get("Pendant", {}).get("pendant", {}).get("datas", [])
        }
        if (
            req.HasField("appearance")
            and req.appearance.pendant
            and _pends
            and (req.appearance.pendant not in _pends)
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.UpdatePlayerAppearanceRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK

        current = db.get_players_info(session.player_id, "avatar_frame,pendant")
        frame_changed = False
        for field, old_value in zip(("avatar_frame", "pendant"), current):
            value = getattr(req.appearance, field)
            if value and value != old_value:
                db.set_players_info(session.player_id, field, value)
                if field == "avatar_frame":
                    frame_changed = True
            else:
                value = old_value
            # 客户端替换整份PlayerAppearance，回包必须保留另一项已佩戴装扮。
            setattr(rsp.appearance, field, value or 0)

        session.send(
            MsgId.UpdatePlayerAppearanceRsp, rsp, packet_id
        )  # 更换头像框 挂件 2631 2632

        if not frame_changed:
            return

        session.scene_player.avatar_frame = rsp.appearance.avatar_frame
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        entry = notice.data.add()
        entry.player_id = session.player_id
        sd = entry.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_UPDATE_APPEARANCE
        sd.player.player_id = session.player_id
        sd.player.avatar_frame = rsp.appearance.avatar_frame

        _sd.broadcast_scene(
            session.scene_id, session.channel_id, MsgId.ServerSceneSyncDataNotice, notice, source=session
        )
        # 头像框属于玩家名片资料，刷新各服在线目录缓存。
        sync_player(session)
