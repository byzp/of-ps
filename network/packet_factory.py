import logging
from typing import Dict
import traceback
from concurrent.futures import Future

from cramjam import snappy

from network.packet_handler import PacketHandler
from network.auto_executor import AutoScalingExecutor
from utils.scanner import scan_handlers
from network.msg_id import MsgId
from config import Config
from proto import net_pb2

logger = logging.getLogger(__name__)

id_to_name = {
    v: k
    for k, v in vars(MsgId).items()
    if not k.startswith("__") and isinstance(v, int)
}


class PacketFactory:
    _handlers: Dict[int, PacketHandler] = {}
    _executor: AutoScalingExecutor = None

    # 需要同步处理的
    _SYNC_CMDS = frozenset((1001, 1003, 1005))

    @classmethod
    def initialize_handlers(cls, package_name: str):
        """Scan and register all packet handlers"""
        try:
            if cls._executor is not None:
                cls._executor.shutdown(wait=False, cancel_futures=True)
            cls._executor = AutoScalingExecutor(
                min_workers=Config.PACKET_POOL_MIN_WORKERS,
                max_workers=Config.PACKET_POOL_MAX_WORKERS,
                thread_name_prefix="packet",
            )

            handler_classes = scan_handlers(package_name)

            for handler_class in handler_classes:
                if hasattr(handler_class, "msg_id"):
                    instance = handler_class()
                    cls._handlers[handler_class.msg_id] = instance
                    # logger.debug(f"Registered handler for msg_id: {handler_class.msg_id}")

            logger.info(f"Registered {len(cls._handlers)} handlers in total")

        except Exception as e:
            exception_traceback = traceback.format_exc()
            logger.error(f"Failed to register handlers: {exception_traceback}")

    @classmethod
    def shutdown(cls, wait=False, cancel_futures=True):
        executor = cls._executor
        cls._executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    @classmethod
    def submit_packet(
        cls,
        msg_id: int,
        data: bytes,
        packet_id: int,
        session,
        compressed: bool = False,
        ordered: bool = False,
    ):
        """Submit one complete frame to the expanding packet executor."""
        if cls._executor is None:
            raise RuntimeError("packet executor is not initialized")
        if ordered:
            return cls._submit_ordered(msg_id, data, packet_id, session, compressed)
        return cls._executor.submit(
            cls._process_packet,
            msg_id,
            data,
            packet_id,
            session,
            compressed,
        )

    @classmethod
    def is_ordered_packet(cls, msg_id: int, session) -> bool:
        return (
            msg_id in cls._SYNC_CMDS
            or msg_id in Config.DUNGEON_ORDERED_MESSAGE_IDS
            or (session.dungeon[0] and msg_id in Config.DUNGEON_POINT_MESSAGE_IDS)
        )

    @classmethod
    def _submit_ordered(cls, msg_id, data, packet_id, session, compressed):
        completion = Future()
        with session._ordered_submit_lock:
            previous = session._ordered_tail
            session._ordered_tail = completion

        def run():
            try:
                result = cls._process_packet(
                    msg_id, data, packet_id, session, compressed
                )
            except BaseException as exc:
                completion.set_exception(exc)
            else:
                completion.set_result(result)

        def schedule(_):
            executor = cls._executor
            if executor is None:
                completion.set_exception(RuntimeError("packet executor is shut down"))
                return
            try:
                executor.submit(run)
            except BaseException as exc:
                completion.set_exception(exc)

        if previous is None:
            schedule(None)
        else:
            previous.add_done_callback(schedule)
        return completion

    @classmethod
    def process_packet(cls, msg_id: int, data: bytes, packet_id: int, session):
        """Process an already decoded packet synchronously for legacy callers."""
        if cls.is_ordered_packet(msg_id, session):
            with session.packet_order_lock:
                cls._process_packet(msg_id, data, packet_id, session, False)
        else:
            cls._process_packet(msg_id, data, packet_id, session, False)

    @classmethod
    def _process_packet(
        cls,
        msg_id: int,
        data: bytes,
        packet_id: int,
        session,
        compressed: bool,
    ):
        if compressed:
            try:
                data = bytes(snappy.decompress_raw(data))
            except Exception:
                logger.warning("Invalid compressed packet from %s", session.address)
                session.close()
                return

        handler = cls._handlers.get(msg_id)

        if handler:
            if msg_id in (1003, 1005) and not session.verified:
                session.close()
            else:
                cls._handle_packet(handler, session, data, packet_id, msg_id)
        else:
            logger.warning(f"No handler found for msg_id: {msg_id}")
            cls._log_unknown_packet(msg_id, data)
            session.send(msg_id + 1, b"\x08\x02", packet_id, True)

    @classmethod
    def _handle_packet(cls, handler, session, data: bytes, packet_id: int, msg_id: int):
        try:
            handler.handle(session, data, packet_id)
        except Exception:
            exception_traceback = traceback.format_exc()
            logger.error(f"Error processing {msg_id} packet: \n{exception_traceback}")
            cls._log_unknown_packet(msg_id, data)
            session.send(msg_id + 1, b"\x08\x02", packet_id, True)

    @classmethod
    def _log_unknown_packet(cls, msg_id: int, data: bytes):
        name = id_to_name.get(msg_id)
        if name:
            msg_class = getattr(net_pb2, name, None)
            if msg_class:
                try:
                    msg = msg_class()
                    msg.ParseFromString(data)
                    print(msg)
                except Exception:
                    pass
