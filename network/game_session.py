import asyncio
import logging
import struct
import threading
from collections import deque
from google.protobuf.message import Message
from network.msg_id import MsgId

from cramjam import snappy
from config import Config
from proto.net_pb2 import ScenePlayer, PosColor, PacketHead, PlayerOfflineRsp, PlayerOfflineReason, StatusCode
from network.packet_factory import PacketFactory
from network.rate_limit import DecayingCounter

logger = logging.getLogger(__name__)

_HEADER_STRUCT = struct.Struct(">H")
_UNAUTH_CMDS = PacketFactory._UNAUTH_CMDS
_NOSEQ_CMDS = frozenset((MsgId.VerifyLoginTokenRsp, MsgId.PlayerLoginRsp,
                       MsgId.PlayerMainDataRsp, MsgId.PlayerPingRsp))
_COMPRESS_THRESHOLD = Config.COMPRESS_THRESHOLD
_MAX_HEADER_LENGTH = 64 * 1024
_MAX_BODY_LENGTH = 16 * 1024 * 1024

id_to_name = {
    v: k
    for k, v in vars(MsgId).items()
    if not k.startswith("__") and isinstance(v, int)
}


class SendTask:
    __slots__ = ("msg_id", "data", "packet_id", "flag")

    def __init__(self, msg_id, data, packet_id, flag):
        self.msg_id = msg_id
        self.data = data
        self.packet_id = packet_id
        self.flag = flag


class GameSession:
    """One client state object whose socket IO is owned by the server event loop."""

    __slots__ = (
        "reader",
        "writer",
        "socket",
        "address",
        "_loop",
        "_recv_buf",
        "_packet_counter",
        "_send_queue",
        "_send_lock",
        "_send_event",
        "_send_task",
        "_seq_id",
        "_close_lock",
        "_closed",
        "_ordered_submit_lock",
        "_ordered_tail",
        "_auth_packet_pending",
        "packet_order_lock",
        "scene_lock",
        # 玩家状态
        "player_id",
        "player_name",
        "scene_id",
        "channel_id",
        "chat_channel_id",
        "avatar_id",
        "badge_id",
        "scene_player",
        "seated_chair",
        "seated_vehicle",
        "temp_pack",
        "temp_pack_max_size",
        "pet_box_coin_rate",
        "manual_task_counts",
        "manual_update_pending",
        "pos",
        "drop_items",
        "drop_lock",
        "temp_furnitures",
        "temp_furniture_lock",
        "pending_furniture",
        "gomoku_single_result",
        "color_data",
        "fishing",
        "fishing_cast",
        "fishing_timer",
        "dungeon",
        "dungeon_gather_group",
        "dungeon_gather_counts",
        "abyss_bonus_type",
        "abyss_return_team",
        "abyss_start_ready_at",
        "abyss_pending_start",
        "abyss_rank",
        "quests",
        "event_quest_day",
        "activity_quest_day",
        "drop_rate_values",
        "part_time_week",
        "_running",
        "verified",
        "logged_in",
        "remote",
    )

    _READ_SIZE = 64 * 1024
    _SEND_BATCH_LIMIT = 50

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, address
    ):
        self.reader = reader
        self.writer = writer
        # Kept as an alias for integrations that inspect the old socket field.
        self.socket = writer
        self.address = address
        self._loop = asyncio.get_running_loop()

        self._recv_buf = bytearray()
        self._packet_counter = DecayingCounter(*Config.CLIENT_PACKET_RATE_LIMIT[1:])
        self._send_queue = deque()
        self._send_lock = threading.Lock()
        self._send_event = asyncio.Event()
        self._send_task = None
        self._seq_id = 1
        self._close_lock = threading.Lock()
        self._closed = False
        self._ordered_submit_lock = threading.Lock()
        self._ordered_tail = None
        self._auth_packet_pending = False
        self.packet_order_lock = threading.Lock()
        self.scene_lock = threading.RLock()

        self.player_id = 0
        self.player_name = ""
        self.scene_id = 1
        self.channel_id = 1
        self.chat_channel_id = 1
        self.avatar_id = 41101
        self.badge_id = Config.DEFAULT_BADGE_ID
        self.scene_player = ScenePlayer()
        self.seated_chair = None
        self.seated_vehicle = None
        self.temp_pack = []
        self.temp_pack_max_size = None
        self.pet_box_coin_rate = 0
        self.manual_task_counts = None
        self.manual_update_pending = False
        self.pos = {}
        self.drop_items = {}
        self.drop_lock = threading.RLock()
        self.temp_furnitures = {}
        self.temp_furniture_lock = threading.RLock()
        self.pending_furniture = None
        self.gomoku_single_result = None
        self.color_data = [None, None, PosColor()]
        self.fishing = False
        self.fishing_cast = None
        self.fishing_timer = None
        self.dungeon = [0, 0, 0, -1]
        self.dungeon_gather_group = 0
        self.dungeon_gather_counts = {}
        self.abyss_bonus_type = None
        self.abyss_return_team = None
        self.abyss_start_ready_at = 0
        self.abyss_pending_start = None
        self.abyss_rank = 0
        self.quests = {}
        self.event_quest_day = None
        self.activity_quest_day = None
        self.drop_rate_values = None
        self.part_time_week = None

        self.running = True
        self.verified = False
        self.logged_in = False
        self.remote = False

    @property
    def running(self):
        return self._running

    @running.setter
    def running(self, value):
        self._running = value
        if not value:
            loop = getattr(self, "_loop", None)
            event = getattr(self, "_send_event", None)
            if loop is not None and event is not None:
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    self.close()

    async def run(self):
        self._send_task = asyncio.create_task(
            self._send_loop(), name=f"sender-{self.address}"
        )
        try:
            while self.running:
                data = await self.reader.read(self._READ_SIZE)
                if not data:
                    break
                self._recv_buf.extend(data)
                if len(self._recv_buf) > _MAX_BODY_LENGTH + _MAX_HEADER_LENGTH:
                    logger.warning("Packet buffer exceeded limit for %s", self.address)
                    break
                self._process_buffer()
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError):
            pass
        except Exception:
            logger.exception("Session error for %s", self.address)
        finally:
            if self._send_task is not None and not self.running and not self._closed:
                # 旧连接读端同时结束时，也先送出已排队的踢下线通知。
                try:
                    await asyncio.wait_for(self._send_task, timeout=3)
                except TimeoutError:
                    logger.warning("Timed out draining stopped session %s", self.address)
            self.close()
            if self._send_task is not None:
                self._send_task.cancel()
                await asyncio.gather(self._send_task, return_exceptions=True)
            if not self.writer.is_closing():
                self.writer.close()
            try:
                await self.writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    def _process_buffer(self):
        pos = 0
        end = len(self._recv_buf)

        while self.running and pos + 2 <= end:
            hlen = _HEADER_STRUCT.unpack_from(self._recv_buf, pos)[0]
            if hlen > _MAX_HEADER_LENGTH:
                self.close()
                return
            hend = pos + 2 + hlen
            if hend > end:
                break

            head = PacketHead()
            try:
                head.ParseFromString(bytes(self._recv_buf[pos + 2 : hend]))
            except Exception:
                logger.warning("Invalid packet header from %s", self.address)
                self.close()
                return

            body_len = head.body_len
            if body_len > _MAX_BODY_LENGTH:
                logger.warning("Packet body exceeded limit from %s", self.address)
                self.close()
                return
            pend = hend + body_len
            if pend > end:
                break

            limit = Config.CLIENT_PACKET_RATE_LIMIT[0]
            if limit > 0:
                count = self._packet_counter.hit()
                if count > limit:
                    logger.warning("Client packet rate limit exceeded: peer=%s verified=%s count=%s limit=%s",
                                   self.address, self.verified, count, limit)
                    self._kick_for_rate_limit()
                    return

            msg_id = head.msg_id
            if msg_id not in Config.DEBUG_PACKET_PASS:
                logger.debug("Received message: %s", id_to_name.get(msg_id))
            if not self.verified and msg_id not in _UNAUTH_CMDS:
                if not (self._auth_packet_pending and msg_id in (MsgId.PlayerLoginReq, MsgId.PlayerMainDataReq)):
                    self.close()
                    return

            if msg_id == MsgId.VerifyLoginTokenReq:
                self._auth_packet_pending = True

            body = bytes(self._recv_buf[hend:pend])
            try:
                PacketFactory.submit_packet(
                    msg_id,
                    body,
                    head.packet_id,
                    self,
                    compressed=head.flag == 1,
                    ordered=PacketFactory.is_ordered_packet(msg_id, self),
                )
            except RuntimeError:
                logger.exception("Packet executor is unavailable")
                self.close()
                return
            pos = pend

        if pos:
            del self._recv_buf[:pos]

    def _kick_for_rate_limit(self):
        # 在事件循环直接写出通知，停止业务并丢弃排队响应，不等待工作线程。
        self.running = False
        with self._send_lock:
            self._send_queue.clear()
        notice = PlayerOfflineRsp(status=StatusCode.StatusCode_OK,
                                 reason=PlayerOfflineReason.PlayerOfflineReason_KICK)
        body = notice.SerializeToString()
        head = PacketHead(msg_id=MsgId.PlayerOfflineRsp, body_len=len(body), seq_id=self._seq_id)
        header = head.SerializeToString()
        self.writer.write(_HEADER_STRUCT.pack(len(header)) + header + body)
        # 写入内核后立即关闭；对端不读时也不能等待发送缓冲区排空。
        self.writer.transport.abort()
        self.close()

    def send(self, msg_id: int, message: Message, packet_id: int, is_bin: bool = False):
        if not self.running:
            return
        if not is_bin and msg_id in (MsgId.PackNotice, MsgId.PackNotShowNotice):
            from utils import furniture_inventory
            message = furniture_inventory.project_pack(self, message)
        data, flag = self.prepare_packet(message, is_bin)
        self.send_encoded(msg_id, data, packet_id, flag)

    @staticmethod
    def prepare_packet(message, is_bin=False):
        """共享的广播数据体只序列化/压缩一次，返回不可变 bytes 和压缩标记。"""
        data = bytes(message) if is_bin else message.SerializeToString()
        flag = 0
        if len(data) > _COMPRESS_THRESHOLD:
            data = bytes(snappy.compress_raw(data))
            flag = 1
        return data, flag

    def send_encoded(self, msg_id: int, data: bytes, packet_id: int, flag: int):
        """入队已编码的数据体；包头和发送序号仍由每个连接单独生成。"""
        if msg_id not in Config.DEBUG_PACKET_PASS:
            logger.debug("Sending message: %s", id_to_name.get(msg_id))
        task = SendTask(msg_id, data, packet_id, flag)

        with self._close_lock:
            if not self.running:
                return
            with self._send_lock:
                self._send_queue.append(task)
        try:
            self._loop.call_soon_threadsafe(self._send_event.set)
        except RuntimeError:
            self.close()

    async def _send_loop(self):
        out_buf = bytearray(65536)
        head_proto = PacketHead()
        try:
            while True:
                await self._send_event.wait()
                while True:
                    with self._send_lock:
                        tasks = []
                        while self._send_queue and len(tasks) < self._SEND_BATCH_LIMIT:
                            tasks.append(self._send_queue.popleft())
                        if not self._send_queue:
                            self._send_event.clear()
                    if not tasks:
                        if not self.running:
                            self.close()
                            return
                        break

                    current_offset = 0
                    for task in tasks:
                        body_len = len(task.data)
                        head_proto.Clear()
                        head_proto.msg_id = task.msg_id
                        if task.packet_id:
                            head_proto.packet_id = task.packet_id
                        head_proto.flag = task.flag
                        head_proto.body_len = body_len
                        if task.msg_id in _NOSEQ_CMDS:
                            head_proto.seq_id = 0
                        else:
                            head_proto.seq_id = self._seq_id
                            self._seq_id += 1

                        header = head_proto.SerializeToString()
                        total_len = 2 + len(header) + body_len
                        if current_offset + total_len > len(out_buf):
                            new_size = max(
                                len(out_buf) * 2, current_offset + total_len + 8192
                            )
                            new_buf = bytearray(new_size)
                            new_buf[:current_offset] = out_buf[:current_offset]
                            out_buf = new_buf

                        _HEADER_STRUCT.pack_into(out_buf, current_offset, len(header))
                        header_start = current_offset + 2
                        out_buf[header_start : header_start + len(header)] = header
                        body_start = header_start + len(header)
                        out_buf[body_start : body_start + body_len] = task.data
                        current_offset += total_len

                    # 重复登录先入队踢下线通知再停止业务；排空旧队列后关闭 TCP。
                    if getattr(self, "_closed", False) or self.writer.is_closing():
                        return
                    self.writer.write(memoryview(out_buf)[:current_offset])
                    await self.writer.drain()
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError):
            self.close()
        except Exception:
            logger.exception("Send loop error for %s", self.address)
            self.close()

    def close(self):
        with self._close_lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            self._running = False
        from server.furniture_state import reclaim
        from server.scene_data import release_chair

        try:
            release_chair(self)
        except Exception:
            logger.exception("Failed to release seats for %s", self.player_id)
        try:
            reclaim(self)
        except Exception:
            logger.exception("Failed to reclaim temporary furniture for %s", self.player_id)
        finally:
            try:
                self._loop.call_soon_threadsafe(self._close_from_loop)
            except RuntimeError:
                pass

    def _close_from_loop(self):
        self._send_event.set()
        if not self.writer.is_closing():
            self.writer.close()
