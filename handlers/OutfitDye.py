import random

from handlers.OutfitColorantSelect import ensure_swirl
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import OutfitDyeReq, OutfitDyeRsp, PackNotice, StatusCode
from utils import achieve_track, db, item_mgr
from utils.res_loader import find_row


def _fixed_color_of(colorant):
    row = find_row("DyeStuff", "dye_data", colorant)
    if row and row.get("new_dye_type") == 1:
        return tuple(int(row.get("color_" + axis, 0)) for axis in ("r", "g", "b"))
    return None


@packet_handler(MsgId.OutfitDyeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutfitDyeReq()
        req.ParseFromString(data)
        rsp = OutfitDyeRsp(status=StatusCode.StatusCode_OK, outfit_id=req.outfit_id)

        value = db.get_kv(session.player_id, "outfit_dye", "selected_colorant", 0)
        if not isinstance(value, (int, str)):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
            return
        colorant = int(value)
        dye = find_row("DyeStuff", "dye_data", colorant) if colorant else None
        if colorant and dye is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
            return
        if dye and dye.get("new_dye_type") == 1 and any(
            not isinstance(dye.get("color_" + axis, 0), (int, str)) for axis in ("r", "g", "b")
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
            return

        custom = req.HasField("specify_color")
        fixed = _fixed_color_of(colorant)
        if custom:
            rsp.pos_color.CopyFrom(req.specify_color)
        elif fixed is not None:
            rsp.pos_color.red, rsp.pos_color.green, rsp.pos_color.blue = fixed
        else:
            ensure_swirl(session)
            colors = session.color_data[0].get_color_array(req.uvy, 5)
            if not isinstance(colors, (list, tuple)) or len(colors) != 5:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
                return
            if req.add_rate_color_index > 5:
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
                return
            if req.add_rate_color_index:
                weights = [15, 15, 15, 15, 15]
                weights[req.add_rate_color_index - 1] = 40
                color = random.choices(colors, weights=weights, k=1)[0]
            else:
                color = random.choice(colors)
            rsp.pos_color.red, rsp.pos_color.green, rsp.pos_color.blue = map(int, color[:3])
        # specify_color 通常不带 pos，拷贝后必须使用实际请求部位。
        rsp.pos_color.pos = req.pos
        guarantee = db.get_kv(session.player_id, "outfit_dye", "guarantee", 0)
        if not isinstance(guarantee, (int, str)):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
            return
        guarantee = int(guarantee)
        consumed = bool(colorant) and not custom
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        with achieve_track.batch(session):
            # 每次染一个部位消耗一份染剂，五个候选颜色不是五次消耗。
            if consumed and not item_mgr.consume_items(
                session.player_id, [(colorant, 1)], pack_notice=pack, session=session
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
                return
            if consumed:
                guarantee = 0 if guarantee >= 10 else guarantee + 1
                db.set_kv(session.player_id, "outfit_dye", "guarantee", guarantee)
                achieve_track.report(session, "outfit_dye")
            rsp.total_guarantee_dye_num = guarantee
            # 仅在成功后保存颜色与已付费来源；失败不影响下一次保存。
            session.color_data[2].CopyFrom(rsp.pos_color)
            for key, value in (
                # 是否属于自定义染色只影响保存时的菱石费用；染色剂已在本请求结算。
                ("pending_paid", int(consumed)),
                ("pending_color", rsp.pos_color.SerializeToString()),
                ("pending_outfit", req.outfit_id),
                ("pending_scheme", req.scheme_index),
            ):
                db.set_kv(session.player_id, "outfit_dye", key, value)
            session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
