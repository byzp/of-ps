"""跨服社交 RPC 传输层。

好友申请/同意等需要同步返回状态，私聊只需要单向投递。业务处理在
server.social_service 中，本模块只负责封装 SocialEnvelope、等待应答和分发。
"""

import logging
import threading
import uuid

from config import Config
from proto.net_pb2 import SocialEnvelope, StatusCode

logger = logging.getLogger(__name__)

_pending = {}
_pending_lock = threading.Lock()


def _timeout():
    try:
        return max(0.2, float(getattr(Config, "SOCIAL_RPC_TIMEOUT", 5.0)))
    except (TypeError, ValueError):
        return 5.0


def _new_request(op, to_server_uid, to_player_id, payload, from_player_id):
    env = SocialEnvelope()
    env.request_id = uuid.uuid4().hex
    env.op = op
    env.reply = False
    env.from_server_uid = remote_link().get_server_uid()
    env.from_server_name = remote_link().get_server_label()
    env.from_player_id = int(from_player_id or 0)
    env.to_server_uid = str(to_server_uid or "")
    env.to_player_id = int(to_player_id or 0)
    if payload:
        env.payload = bytes(payload)
    return env


def remote_link():
    # 延迟导入，避免 remote_link -> social_link -> remote_link 的循环导入。
    from network import remote_link as link
    return link


def call_remote(
    to_server_uid,
    op,
    to_player_id,
    payload=b"",
    *,
    from_player_id=0,
    timeout=None,
):
    """向目标服发送 RPC 并等待应答，返回 (StatusCode, payload_bytes)。"""
    link = remote_link()
    if not to_server_uid or to_server_uid == link.get_server_uid():
        return int(StatusCode.StatusCode_FAIL), b""
    env = _new_request(op, to_server_uid, to_player_id, payload, from_player_id)
    event = threading.Event()
    slot = {}
    with _pending_lock:
        _pending[env.request_id] = (event, slot)
    try:
        if not link.send_social(env):
            return int(StatusCode.StatusCode_FAIL), b""
        wait = _timeout() if timeout is None else max(0.2, float(timeout))
        if not event.wait(wait):
            logger.info(
                "social rpc timeout op=%s target=%s player=%s",
                env.op, to_server_uid, to_player_id,
            )
            return int(StatusCode.StatusCode_FAIL), b""
        return int(slot.get("status", StatusCode.StatusCode_FAIL)), bytes(
            slot.get("payload", b"")
        )
    finally:
        with _pending_lock:
            _pending.pop(env.request_id, None)


def send_oneway(to_server_uid, op, to_player_id, payload=b"", *, from_player_id=0):
    """单向消息（跨服私聊），不等待应答；无法路由时返回 False。"""
    if not to_server_uid or to_server_uid == remote_link().get_server_uid():
        return False
    env = _new_request(op, to_server_uid, to_player_id, payload, from_player_id)
    return remote_link().send_social(env)


def handle_incoming(env, origin_name, origin_uid):
    """由 remote_link 收到目标为本服的 SOCIAL 消息后调用。"""
    if env.reply:
        with _pending_lock:
            waiter = _pending.get(env.request_id)
        if waiter is not None:
            event, slot = waiter
            slot["status"] = int(env.status)
            slot["payload"] = bytes(env.payload)
            event.set()
        return

    # 延迟导入业务层，防止启动阶段循环依赖。
    from server import social_service

    try:
        status, reply_payload = social_service.handle_envelope(env, origin_name, origin_uid)
    except Exception:
        logger.exception("social envelope failed op=%s from=%s", env.op, origin_name)
        status, reply_payload = int(StatusCode.StatusCode_SYS_ERR), b""

    # 私聊是单向通知，不需要应答。
    if env.op == SocialEnvelope.PRIVATE_CHAT:
        return
    link = remote_link()
    reply = SocialEnvelope()
    reply.request_id = env.request_id
    reply.op = env.op
    reply.reply = True
    reply.from_server_uid = link.get_server_uid()
    reply.from_server_name = link.get_server_label()
    reply.from_player_id = env.to_player_id
    reply.to_server_uid = env.from_server_uid
    reply.to_player_id = env.from_player_id
    reply.status = int(status or StatusCode.StatusCode_SYS_ERR)
    if reply_payload:
        reply.payload = bytes(reply_payload)
    if not link.send_social(reply):
        logger.debug(
            "social reply lost op=%s to=%s request=%s",
            env.op, env.from_server_uid, env.request_id,
        )
