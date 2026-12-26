from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    AcceptQuestReq,
    AcceptQuestRsp,
    StatusCode,
    EQuestType,
)

from utils.res_loader import res
import utils.db as db
from utils import quest_track, event_quests, part_time_quests


@packet_handler(MsgId.AcceptQuestReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = AcceptQuestReq()
        req.ParseFromString(data)

        # NPC委托按Quest ID接取；允许省略quest_type，类型以资源配置为准。
        quest_cfg = next(
            (row for row in res["Quest"]["quest"]["datas"] if row["i_d"] == req.quest_id),
            None,
        )
        if quest_cfg is not None and (
            req.quest_type == EQuestType.EQuestType_None
            or quest_cfg.get("new_type") == EQuestType.EQuestType_DelegateQuest
        ):
            req.quest_type = quest_cfg.get("new_type", 0)

        task_service = (event_quests if event_quests.is_event(req.quest_id) else
                        part_time_quests if part_time_quests.is_part_time(req.quest_id) else None)
        if task_service is not None:
            task_service.refresh_tasks(session, force=True)
            rsp = AcceptQuestRsp()
            blob = db.get_quest(session.player_id, req.quest_id)
            expected_type = EQuestType.EQuestType_SideQuest if task_service is event_quests else EQuestType.EQuestType_DailyQuest
            if req.quest_type != expected_type or not blob or not task_service.is_active(session.player_id, req.quest_id):
                rsp.status = StatusCode.StatusCode_BAD_REQ
            else:
                rsp.status = StatusCode.StatusCode_OK
                rsp.quest.ParseFromString(blob)
            session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
            return

        if req.quest_type != EQuestType.EQuestType_MainQuest:
            rsp = AcceptQuestRsp()
            # 主线请求使用Story ID，其余类型直接使用Quest ID。
            cfg = next(
                (
                    row
                    for row in res["Quest"]["quest"]["datas"]
                    if row["i_d"] == req.quest_id
                    and row.get("new_type", 0) == req.quest_type
                ),
                None,
            )
            if cfg is None:
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                return
            gate = quest_track.extra_quest_gate(req.quest_id)
            if gate:
                level = db.get_players_info(session.player_id, "level")
                if not level or level[0] < int(gate.get("lv_unlock") or 1):
                    rsp.status = StatusCode.StatusCode_Lv_Not_Enough
                    session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                    return
                if gate.get("quest_unlock") and not db.is_quest_completed(
                    session.player_id, gate["quest_unlock"]
                ):
                    rsp.status = StatusCode.StatusCode_BAD_REQ
                    session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                    return
            existing = db.get_quest(session.player_id, req.quest_id)
            if existing:
                # 重复接取回传持久化状态，不重置条件、进度或领取次数。
                if req.quest_type == EQuestType.EQuestType_DelegateQuest:
                    rsp.status = StatusCode.StatusCode_OK
                    rsp.quest.ParseFromString(existing)
                    session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                    return
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                return
            self._accept(session, req.quest_id, rsp, packet_id)
            return

        story_cfg = next(
            (s for s in res["Story"]["story"]["datas"] if s["i_d"] == req.quest_id),
            None,
        )
        if not story_cfg:
            rsp = AcceptQuestRsp()
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
            return

        rsp = AcceptQuestRsp()

        quest_id = story_cfg.get("quest_i_d")
        # 已存在同任务(任意状态)时重复接受 → BAD_REQ
        if db.get_quest(session.player_id, quest_id):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
            return

        pre_story = story_cfg.get("pre_story_unlock")

        lv_need = story_cfg.get("lv_unlock") or 1
        row_lv = db.get_players_info(session.player_id, "level")
        if (row_lv[0] if row_lv else 1) < lv_need:
            rsp.status = StatusCode.StatusCode_Lv_Not_Enough
            session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
            return

        chapters = sorted(
            res["Story"]["story_chapter"]["datas"],
            key=lambda c: c.get("i_d") or 0,
        )
        cur_chapter_idx = None
        for idx, c in enumerate(chapters):
            if req.quest_id in c.get("story_list", ()):
                cur_chapter_idx = idx
                break
        if cur_chapter_idx and cur_chapter_idx > 0:
            prev_cfg = chapters[cur_chapter_idx - 1]
            prev_list = prev_cfg.get("story_list", ())
            rewarded_cnt = sum(
                1 for sid in prev_list if db.is_story_rewarded(session.player_id, sid)
            )
            blob_cnt = sum(
                1
                for sid in prev_list
                if db.get_quest(
                    session.player_id,
                    (
                        next(
                            (
                                x.get("quest_i_d")
                                for x in res["Story"]["story"]["datas"]
                                if isinstance(x, dict) and x.get("i_d") == sid
                            ),
                            None,
                        )
                        or 0
                    ),
                )
            )
            if rewarded_cnt < len(prev_list):
                if rewarded_cnt + blob_cnt > 0:
                    rsp.status = StatusCode.StatusCode_PreChapter_Not_Finish
                    session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                    return
                rsp.status = StatusCode.StatusCode_BAD_REQ
                session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
                return

        if pre_story and not db.is_story_rewarded(session.player_id, pre_story):
            rsp.status = StatusCode.StatusCode_PreStory_Not_Finish
            session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
            return

        self._accept(session, quest_id, rsp, packet_id)

    def _accept(self, session, quest_id, rsp, packet_id):
        notice, pack = quest_track.start_quest(session, quest_id, send=False)
        rsp.quest.CopyFrom(
            next(quest for quest in notice.quests if quest.quest_id == quest_id)
        )
        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.AcceptQuestRsp, rsp, packet_id)
        quest_track.send_updates(session, notice, pack)
