from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    PlaceFurnitureReq,
    PlaceFurnitureRsp,
    EBagItemTag,
    ItemDetail,
    PackNotice,
    SceneGardenFurnitureUpdateNotice,
    StatusCode,
)
from server import scene_data as _sd
from server import furniture_state
import utils.db as db
from utils import item_mgr
from utils import achieve_track
from utils.res_loader import res

"""
# 放置家具 1681 1682
"""


@packet_handler(MsgId.PlaceFurnitureReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlaceFurnitureReq()
        req.ParseFromString(data)
        with furniture_state.furniture_lock(session):
            self._place(session, req, packet_id)

    def _place(self, session, req, packet_id):
        rsp = PlaceFurnitureRsp()
        rsp.status = StatusCode.StatusCode_OK
        pending = getattr(session, "pending_furniture", None)
        if not req.furniture_id:
            if (pending and pending[:3]
                    == (session.scene_id, session.channel_id, req.furniture_item_id)
                    and pending[3]):
                req.furniture_id = pending[3]
            else:
                holding = session.scene_player.status
                req.furniture_id = (
                    holding.value1 if holding.id == 7001
                    and holding.value2 == req.furniture_item_id and holding.value1 > 0
                    else db.get_instance_id(session.player_id)
                )

        # 家具道具必须已拥有并消耗一件(tag=Furniture)
        item_blob = db.get_item_detail(session.player_id, req.furniture_item_id)
        if not item_blob or not isinstance(item_blob, (bytes, bytearray)):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
            return
        _fd = ItemDetail()
        _fd.ParseFromString(item_blob)
        _home_items = {
            h.get("item_i_d")
            for h in res.get("HomeItem", {}).get("home_item", {}).get("datas", [])
        }
        if _home_items and req.furniture_item_id not in _home_items:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
            return
        if _fd.main_item.item_tag != EBagItemTag.EBagItemTag_Furniture:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
            return
        current = furniture_state.get_details(session, req.furniture_id)
        if current is not None and current.furniture_item_id != req.furniture_item_id:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
            return
        moving = current is not None
        if not moving and _fd.main_item.base_item.num < 1:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
            return
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        if not moving:
            _fd = item_mgr.take(session.player_id, req.furniture_item_id, 1)
            if _fd is None:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
                return
            rsp1.items.add().CopyFrom(_fd)

        # 成就: 摆放家具
        achieve_track.report(session, "place_furniture")

        # 设置家具详情信息
        furniture_details = rsp.furniture_details_info
        furniture_details.furniture_id = req.furniture_id
        furniture_details.furniture_item_id = req.furniture_item_id

        # 设置位置信息
        furniture_details.pos.x = req.pos.x
        furniture_details.pos.y = req.pos.y
        furniture_details.pos.z = req.pos.z
        furniture_details.pos.decimal_places = req.pos.decimal_places

        # 设置旋转信息
        furniture_details.rotation.x = req.rot.x
        furniture_details.rotation.y = req.rot.y
        furniture_details.rotation.z = req.rot.z
        furniture_details.rotation.decimal_places = req.rot.decimal_places

        # 设置层级
        furniture_details.layer_num = req.layer_num

        # 持久化家具到 furnitures 表
        db.set_furniture(
            session.scene_id,
            session.channel_id,
            session.player_id,
            req.furniture_id,
            furniture_details.SerializeToString(),
        )
        if furniture_state.is_temporary_location(session):
            furniture_state.track(
                session,
                session.scene_id,
                session.channel_id,
                req.furniture_id,
                req.furniture_item_id,
            )
        else:
            furniture_state.untrack(
                session, session.scene_id, session.channel_id, req.furniture_id
            )
        session.pending_furniture = (
            session.scene_id, session.channel_id, req.furniture_item_id, 0,
        )
        holding = session.scene_player.status
        if holding.id == 7001 and holding.value1 == req.furniture_id:
            session.scene_player.ClearField("status")

        session.send(MsgId.PlaceFurnitureRsp, rsp, packet_id)
        if rsp1.items:
            session.send(MsgId.PackNotice, rsp1, 0)

        # 场景广播: 家具更新(同场景频道玩家)

        _notice = SceneGardenFurnitureUpdateNotice()
        _notice.status = StatusCode.StatusCode_OK
        _notice.furniture_info.CopyFrom(rsp.furniture_details_info)
        _sd.broadcast_scene(
            session.scene_id, session.channel_id, MsgId.SceneGardenFurnitureUpdateNotice, _notice, source=session
        )
