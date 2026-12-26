from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import Achieve, AreaLevelUpReq, AreaLevelUpRsp, AreaData, PackNotice, StatusCode
from utils import achieve_track, area_state, db, item_mgr


@packet_handler(MsgId.AreaLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = AreaLevelUpReq.FromString(data)
        rsp = AreaLevelUpRsp()
        group = area_state.level_group(session.scene_id, req.area_id)
        if not group:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
            return
        raw = db.get_area(session.player_id, session.scene_id, req.area_id)
        area = AreaData.FromString(raw) if raw else AreaData(area_id=req.area_id)
        rsp.area.CopyFrom(area)
        if area.area_state != AreaData.Unlock:
            rsp.status = StatusCode.StatusCode_AREA_NOT_UNLOCK
            session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
            return
        level = max(1, area.level)
        current = next((row for row in group if isinstance(row, dict) and row.get("level") == level), None)
        following = next((row for row in group if isinstance(row, dict) and row.get("level") == level + 1), None)
        if current is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
            return
        if following is None:
            rsp.status = StatusCode.StatusCode_AREA_LEVEL_LIMIT
            session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
            return
        missions = area_state.missions(current)
        player_level = db.get_players_info(session.player_id, "level")[0]
        rewards = area_state.rewards(req.area_id, level, player_level)
        if not missions or not rewards:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
            return
        achieve_track.sync_challenge_progress(session)
        for mission in missions:
            cid = mission.get("achieve_condition_i_d") if isinstance(mission, dict) else None
            target = achieve_track.target_of(cid) if cid else None
            if target is None or achieve_track.progress(session.player_id, cid) < target:
                rsp.status = StatusCode.StatusCode_AREA_LEVEL_QUEST_NOT_FINISH
                session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
                return

        area.level = level + 1
        area_state.fill_preview(area, session.scene_id)
        db.set_area(session.player_id, session.scene_id, req.area_id, area.SerializeToString())
        rsp.status = StatusCode.StatusCode_OK
        rsp.area.CopyFrom(area)
        for mission in area_state.missions(following):
            cid = mission.get("achieve_condition_i_d") if isinstance(mission, dict) else None
            if cid:
                raw = db.get_achieve(session.player_id, cid)
                rsp.achieves.add().CopyFrom(Achieve.FromString(raw) if raw else Achieve(achieve_id=cid))
        pack = PackNotice(status=StatusCode.StatusCode_OK)
        with achieve_track.batch(session):
            item_mgr.grant_items(
                session.player_id, rewards,
                rsp_items=rsp.items, pack_notice=pack, session=session,
            )
            achieve_track.report(session, "area_level_up")
            session.send(MsgId.AreaLevelUpRsp, rsp, packet_id)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
