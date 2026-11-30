from config import Config
from proto.net_pb2 import LifeSkillLevelUpNotice

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import time

from proto.net_pb2 import (
    LifeSkillLevelUpReq,
    LifeSkillLevelUpRsp,
    StatusCode,
    LifeBaseInfo,
    PackNotice,
)

import utils.db as db
from utils.res_loader import res
from utils import item_mgr as items_util
from utils import achieve_track

# 成就: 学习生活技能类型映射已移入 achieve_track(事件 learn_life_skill)


def _skill_cfg(life_type, skill_id):
    """返回 (逐级条目 tuple, 生活等级需求键, 材料键); 表/技能缺失返回 (None, ...)"""
    m = Config.LIFE_SKILL_LEVEL_UP_SKILL_TABLES.get(life_type)
    if not m:
        return None, None, None
    fname, tname, items_key, lv_key, need_key = m
    for e in res.get(fname, {}).get(tname, {}).get("datas") or ():
        if e.get("i_d") == skill_id:
            return e.get(items_key, ()), lv_key, need_key
    return (), lv_key, need_key


def _life_level(player_id, life_type):
    life_blob = db.get_life(player_id, life_type)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


@packet_handler(MsgId.LifeSkillLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = LifeSkillLevelUpReq()
        req.ParseFromString(data)

        rsp = LifeSkillLevelUpRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.is_force_study = req.is_force_study

        now = int(time.time())

        def fail(code):
            rsp.status = code
            session.send(MsgId.LifeSkillLevelUpRsp, rsp, packet_id)  # 1393,1394
            return

        levels, lv_key, need_key = _skill_cfg(req.life_type, req.skill_id)

        lv, start_time = db.get_life_skill(session.player_id, req.life_type, req.skill_id)

        if not levels:
            fail(StatusCode.StatusCode_PlayerLifeSkillNotExist)
            return
        previous = next((entry for entry in levels if entry.get("level") == lv), None)
        if req.is_force_study:
            if previous is None:
                fail(StatusCode.StatusCode_PlayerLifeSkillNotExist)
                return
            remaining = max(0, start_time + previous.get("need_time", 0) - now) if start_time else 0
            if remaining:
                seconds_per_item = Config.LIFE_SKILL_SPEEDUP_SECONDS_PER_ITEM
                cost = (remaining + seconds_per_item - 1) // seconds_per_item
                pack = PackNotice(status=StatusCode.StatusCode_OK)
                if not items_util.consume_items(session.player_id,
                        [(Config.LIFE_SKILL_SPEEDUP_ITEM_ID, cost)], pack_notice=pack, session=session):
                    fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                    return
                rsp.items.extend(pack.items)
                session.send(MsgId.PackNotice, pack, 0)
                start_time = now - previous.get("need_time", 0)
                db.set_life_skill(session.player_id, req.life_type, req.skill_id, lv, start_time)
            self._send_skill(session, req, rsp, packet_id, lv, start_time)
            return
        if previous is not None and start_time and now < start_time + previous.get("need_time", 0):
            fail(StatusCode.StatusCode_SkillAlreadyStudy)
            return
        max_lv = max(entry.get("level", 0) for entry in levels)
        if lv >= max_lv:
            fail(StatusCode.StatusCode_LifeSkillMaxLv)
            return
        cfg = next((entry for entry in levels if entry.get("level") == lv + 1), None)
        if cfg is None:
            fail(StatusCode.StatusCode_CFG_NOT_FOUND)
            return
        if cfg.get(lv_key, 0) > _life_level(session.player_id, req.life_type):
            fail(StatusCode.StatusCode_LifeLvNotEnough)
            return
        needs = {}
        if cfg.get("need_currency_i_d"):
            needs[cfg["need_currency_i_d"]] = cfg.get("need_currency_count", 0)
        for item in cfg.get(need_key, ()) if need_key else ():
            if item.get("need_item_i_d"):
                identity = item["need_item_i_d"]
                needs[identity] = needs.get(identity, 0) + item.get("need_item_count", 0)
        if needs:
            pack = PackNotice(status=StatusCode.StatusCode_OK)
            if not items_util.consume_items(session.player_id, list(needs.items()),
                    pack_notice=pack, session=session):
                fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                return
            rsp.items.extend(pack.items)
            session.send(MsgId.PackNotice, pack, 0)

        lv += 1
        db.set_life_skill(session.player_id, req.life_type, req.skill_id, lv, now)

        achieve_track.report(session, "learn_life_skill", life_type=req.life_type)
        self._send_skill(session, req, rsp, packet_id, lv, now)

    def _send_skill(self, session, req, rsp, packet_id, level, start_time):
        rsp.life_skills.life_type = req.life_type
        rsp.life_skills.life_skill_info.add(skill_id=req.skill_id, lv=level, start_study_time=start_time)
        session.send(MsgId.LifeSkillLevelUpRsp, rsp, packet_id)
        notice = LifeSkillLevelUpNotice(status=StatusCode.StatusCode_OK)
        notice.life_skills.add().CopyFrom(rsp.life_skills)
        session.send(MsgId.LifeSkillLevelUpNotice, notice, 0)
