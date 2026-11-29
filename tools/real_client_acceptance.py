"""Real-client movement, interaction, exit and restart acceptance."""

import argparse
import ctypes
import json
import os
import queue
import select
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from cramjam import snappy

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from network.msg_id import MsgId
from proto.net_pb2 import (
    PacketHead,
    PlayerMainDataReq,
    PlayerOfflineReq,
    PlayerRecorderData,
    PlayerSceneRecordReq,
    PlayerSceneSyncDataNotice,
    PlayerLoginReq,
    VerifyLoginTokenReq,
    SceneActionType,
    SceneSitChairReq,
    SceneSitChairRsp,
    SendActionNotice,
    SendActionReq,
    ServerSceneSyncDataNotice,
    Vector3,
)
from tools.lobby_e2e import Bot, frame, wait_for_scene_action


SERVER_CODE = r'''
import logging
import sys
sys.path.insert(0, sys.argv[1])
logging.basicConfig(filename=sys.argv[3], level=logging.DEBUG, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
import threading
import utils.log as log_module
log_module.start = lambda stop_event=None: stop_event or threading.Event()
from config import Config
Config.DB_PATH = sys.argv[2]
Config.IN_MEMORY = False
Config.LOBBY_STATE_PATH = None
Config.GATEWAY_STATE_PATH = None
Config.LOBBY_ETCD_ENDPOINT = None
Config.LOBBY_ETCD_EXECUTABLE = ""
Config.LOBBY_HOST_ID = "real-client-acceptance"
Config.RES_VERSION = "2026-10-21-14-05-50_2026-10-21-14-05-50"
Config.RES_URL = "http://127.0.0.1:21000/Resources"
Config.SS_SERVER_URL = "http://127.0.0.1:21000"
Config.PAY_URL = "http://127.0.0.1:21000"
Config.PHOTO_SHARE_CDN_URL = "http://127.0.0.1:21000"
Config.ALLOW_LOCAL_TOKEN = True
Config.LOCAL_TOKEN_UIDS = (1000000, 1000001, 1000002, 1000003)
Config.DEBUG_PACKET_PASS = [1007, 1008, 1203, 1206, 2201, 2202]
from http_server.handlers.dispatch_handler import DispatchHandler
_original_region_info = DispatchHandler.region_info
def _proxy_region_info():
    value = _original_region_info()
    value['gate_tcp_port'] = 11034
    return value
DispatchHandler.region_info = staticmethod(_proxy_region_info)
import main
main.main()
'''


def start_process(argv, cwd, log_path):
    kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "bufsize": 1,
        "cwd": str(cwd),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as log:
        kwargs["stderr"] = log
        return subprocess.Popen(argv, **kwargs)


def stop_process(process):
    if process is None or process.poll() is not None:
        return
    try:
        process.stdin.close()
        process.wait(timeout=5.0)
    except Exception:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        else:
            process.kill()
        process.wait(timeout=5.0)


def wait_port(host, port, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


class Worker:
    def __init__(self, process):
        self.process = process
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)

    def wait_ready(self, timeout=60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                value = json.loads(self.lines.get(timeout=0.2))
            except queue.Empty:
                if self.process.poll() is not None:
                    raise RuntimeError("real client worker exited before ready")
                continue
            if value.get("event") == "worker-ready":
                return value
        raise TimeoutError("real client worker did not become ready")

    def command(self, op, **values):
        self.process.stdin.write(json.dumps({"op": op, **values}) + "\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                value = json.loads(self.lines.get(timeout=0.2))
            except queue.Empty:
                if self.process.poll() is not None:
                    raise RuntimeError("real client worker exited during command")
                continue
            if value.get("op") == op:
                if not value.get("ok"):
                    raise RuntimeError(f"real client command failed: {value}")
                return value
        raise TimeoutError(f"real client command timed out: {op}")

    def quit(self):
        try:
            self.command("quit")
            self.process.wait(timeout=15.0)
        except Exception:
            stop_process(self.process)
            if self.process.poll() is None:
                raise


class StreamObserver:
    MAX_BODY_BYTES = 32 * 1024 * 1024

    def __init__(self, on_packet):
        self.on_packet = on_packet
        self.buffer = bytearray()
        self.error = None

    def feed(self, data):
        if self.error is not None:
            return
        self.buffer.extend(data)
        try:
            while len(self.buffer) >= 2:
                header_len = struct.unpack_from(">H", self.buffer)[0]
                if not 0 < header_len <= 65535:
                    raise ValueError("invalid protobuf frame header length")
                if len(self.buffer) < 2 + header_len:
                    return
                head = PacketHead.FromString(bytes(self.buffer[2:2 + header_len]))
                if not 0 <= head.body_len <= self.MAX_BODY_BYTES:
                    raise ValueError("invalid protobuf body length")
                total = 2 + header_len + head.body_len
                if len(self.buffer) < total:
                    return
                body = bytes(self.buffer[2 + header_len:total])
                del self.buffer[:total]
                if head.flag == 1:
                    body = bytes(snappy.decompress_raw(body))
                self.on_packet(head.msg_id, body)
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"


class ProtocolObservation:
    def __init__(self):
        self.condition = threading.Condition()
        self.events = []

    def record(self, msg_id, body):
        events = []
        if msg_id == MsgId.ServerSceneSyncDataNotice:
            notice = ServerSceneSyncDataNotice.FromString(body)
            for item in notice.data:
                events.append({
                    "kind": "scene_action",
                    "player_id": item.player_id,
                    "actions": [data.action_type for data in item.server_data],
                })
        elif msg_id == MsgId.PlayerSceneSyncDataNotice:
            notice = PlayerSceneSyncDataNotice.FromString(body)
            for item in notice.data:
                positions = []
                for recorder in item.data:
                    for character in recorder.char_recorder_data_lst:
                        pos = character.pos
                        positions.append((pos.x, pos.y, pos.z))
                events.append({
                    "kind": "position",
                    "player_id": item.player_id,
                    "positions": positions,
                })
        elif msg_id == MsgId.SceneSitChairRsp:
            response = SceneSitChairRsp.FromString(body)
            events.append({
                "kind": "sit",
                "player_id": response.player_id,
                "is_sit": response.is_sit,
            })
        elif msg_id == MsgId.SendActionNotice:
            notice = SendActionNotice.FromString(body)
            events.append({
                "kind": "action",
                "player_id": notice.from_player_id,
                "action_id": notice.action_id,
            })
        if events:
            with self.condition:
                self.events.extend(events)
                del self.events[:-20000]
                self.condition.notify_all()

    def wait_for(self, kind, player_id, timeout, after=0, **expected):
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                for event in reversed(self.events[after:]):
                    if event["kind"] != kind or event["player_id"] != player_id:
                        continue
                    if kind == "scene_action" and expected.get("action") not in event["actions"]:
                        continue
                    if kind == "position" and expected.get("position") not in event["positions"]:
                        continue
                    if kind == "sit" and event["is_sit"] != expected.get("is_sit"):
                        continue
                    if kind == "action" and event["action_id"] != expected.get("action_id"):
                        continue
                    return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(min(remaining, 0.2))


class ClientProxy:
    def __init__(self, listen_port, target_port):
        self.listen_port = listen_port
        self.target_port = target_port
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", listen_port))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.pairs = []
        self.connections = 0
        self.observation_errors = []
        self.next_auth = None
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                server = socket.create_connection(("127.0.0.1", self.target_port), timeout=5)
            except OSError:
                client.close()
                continue
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            server.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            observation = ProtocolObservation()
            observer = StreamObserver(observation.record)
            pair = {
                "client": client,
                "server": server,
                "observer": observer,
                "observation": observation,
                "closed": False,
            }
            with self.lock:
                self.pairs.append(pair)
                self.connections += 1
                auth = self.next_auth
                self.next_auth = None
            pair["auth_pending"] = auth
            threading.Thread(target=self._forward, args=(pair,), daemon=True).start()

    @staticmethod
    def _inject_auth(server, auth):
        verify = VerifyLoginTokenReq(
            sdk_uid=str(auth[0]),
            login_token="local-session",
            account_type=9999,
            device_uuid=f"real-client-{auth[0]}",
        )
        login = PlayerLoginReq(is_reconnect=auth[1])
        server.sendall(
            frame(MsgId.VerifyLoginTokenReq, verify.SerializeToString(), 940001)
            + frame(MsgId.PlayerLoginReq, login.SerializeToString(), 940002)
        )

    @staticmethod
    def _forward(pair):
        client = pair["client"]
        server = pair["server"]
        auth_buffer = bytearray()
        try:
            while True:
                readable, _, _ = select.select([client, server], [], [], 0.2)
                if not readable:
                    continue
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    if source is client and pair.get("auth_pending") is not None:
                        auth_buffer.extend(data)
                        if len(auth_buffer) < 2:
                            continue
                        header_len = struct.unpack_from(">H", auth_buffer)[0]
                        if len(auth_buffer) < 2 + header_len:
                            continue
                        head = PacketHead.FromString(bytes(auth_buffer[2:2 + header_len]))
                        if head.msg_id != MsgId.VerifyLoginTokenReq:
                            ClientProxy._inject_auth(server, pair["auth_pending"])
                        pair["auth_pending"] = None
                        data = bytes(auth_buffer)
                        auth_buffer.clear()
                    if source is server:
                        pair["observer"].feed(data)
                    target = server if source is client else client
                    target.sendall(data)
        except OSError:
            pass
        finally:
            pair["closed"] = True
            for sock in (client, server):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    def authenticate_next(self, uid, reconnect):
        with self.lock:
            self.next_auth = (uid, bool(reconnect))

    def wait_connection(self, count, timeout=30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if self.connections >= count and len(self.pairs) >= count and not self.pairs[count - 1]["closed"]:
                    return count - 1
            time.sleep(0.05)
        raise TimeoutError(f"real client proxy connection {count} timed out")

    def inject(self, data, connection=None):
        with self.lock:
            if connection is None:
                pair = self.pairs[-1] if self.pairs else None
            else:
                pair = self.pairs[connection] if connection < len(self.pairs) else None
            server = pair["server"] if pair is not None and not pair["closed"] else None
        if server is None:
            raise RuntimeError("real client proxy has no open server connection")
        server.sendall(data)

    def close_client(self, connection=None):
        with self.lock:
            if connection is None:
                pair = self.pairs[-1] if self.pairs else None
            else:
                pair = self.pairs[connection] if connection < len(self.pairs) else None
            client = pair["client"] if pair is not None else None
        if client is not None:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def observation(self, connection):
        with self.lock:
            if connection >= len(self.pairs):
                raise RuntimeError("real client proxy observation connection is unavailable")
            return self.pairs[connection]["observation"]

    def observer_errors(self):
        with self.lock:
            return [
                pair["observer"].error
                for pair in self.pairs
                if pair["observer"].error is not None
            ]

    def stop(self):
        self.stop_event.set()
        try:
            self.listener.close()
        except OSError:
            pass
        with self.lock:
            pairs = list(self.pairs)
        for pair in pairs:
            for sock in (pair["client"], pair["server"]):
                try:
                    sock.close()
                except OSError:
                    pass
        self.thread.join(timeout=2.0)


def wait_scene_action_debug(bot, player_id, action_type, timeout=30.0):
    deadline = time.monotonic() + timeout
    observed = []
    deferred = []
    try:
        while time.monotonic() < deadline:
            try:
                msg_id, body = bot.next_message(timeout=0.1)
            except queue.Empty:
                continue
            if msg_id != MsgId.ServerSceneSyncDataNotice:
                deferred.append((msg_id, body))
                continue
            notice = ServerSceneSyncDataNotice.FromString(body)
            for item in notice.data:
                actions = [data.action_type for data in item.server_data]
                observed.append({"player_id": item.player_id, "actions": actions})
                if item.player_id == player_id and action_type in actions:
                    return True, observed
        return False, observed
    finally:
        bot.deferred[0:0] = deferred


def wait_position(bot, player_id, expected, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id != MsgId.PlayerSceneSyncDataNotice:
            continue
        notice = PlayerSceneSyncDataNotice.FromString(body)
        for item in notice.data:
            if item.player_id != player_id:
                continue
            for recorder in item.data:
                for character in recorder.char_recorder_data_lst:
                    pos = character.pos
                    if (pos.x, pos.y, pos.z) == tuple(expected):
                        return True
    return False


def wait_sit(bot, player_id, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id == MsgId.SceneSitChairRsp:
            rsp = SceneSitChairRsp.FromString(body)
            if rsp.player_id == player_id and rsp.is_sit:
                return True
    return False


def wait_action(bot, player_id, action_id, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id == MsgId.SendActionNotice:
            notice = SendActionNotice.FromString(body)
            if notice.from_player_id == player_id and notice.action_id == action_id:
                return True
    return False


def position_packet(x, y, z, packet_id):
    recorder = PlayerRecorderData()
    character = recorder.char_recorder_data_lst.add()
    character.char_id = 1
    character.pos.CopyFrom(Vector3(x=int(x), y=int(y), z=int(z)))
    character.rot.CopyFrom(Vector3(x=0, y=0, z=0))
    request = PlayerSceneRecordReq(data=recorder)
    return frame(MsgId.PlayerSceneRecordReq, request.SerializeToString(), packet_id)


def simple_packet(msg_id, request, packet_id):
    return frame(msg_id, request.SerializeToString(), packet_id)


def read_generation(database_path, player_id=1000000):
    connection = sqlite3.connect(database_path)
    try:
        row = connection.execute(
            "SELECT v FROM player_kv WHERE player_id=? "
            "AND ns='lobby_session' AND k='generation'",
            (player_id,),
        ).fetchone()
        return int(row[0]) if row else None
    finally:
        connection.close()


def start_client_worker(args, client, uid, data_dir, label, reconnect=False):
    worker_log = Path("logs") / f"{label}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    command = [
        str(args.launcher_python),
        str(REPO_ROOT / "tools" / "real_client_worker.py"),
        "--client",
        str(client),
        "--uid",
        str(uid),
        "--log",
        str(worker_log),
        "--result-path",
        "real-client-result.json",
        "--pid-path",
        "real-client.pid.json",
    ]
    if reconnect:
        command.append("--reconnect")
    if args.fresh_cache:
        command.append("--fresh-cache")
    if args.force_login:
        command.append("--force-login")
    return Worker(start_process(command, REPO_ROOT, data_dir / f"{label}-control.log"))


def wait_client_network(worker):
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        status = worker.command("status")["result"]
        if status.get("networkObserved"):
            return status
        time.sleep(0.2)
    raise RuntimeError("real client network session was not observed")


def wait_process_exit(pid, timeout=15.0):
    deadline = time.monotonic() + timeout
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    while time.monotonic() < deadline:
        if os.name == "nt":
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                error = ctypes.get_last_error()
                if error in (3, 87):
                    return
                if error != 5:
                    raise ctypes.WinError(error)
            else:
                code = ctypes.c_ulong()
                try:
                    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    if code.value != 259:
                        return
                finally:
                    kernel32.CloseHandle(handle)
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return
        time.sleep(0.1)
    raise TimeoutError(f"real client process {pid} did not exit")


def run(args):
    duo = args.client_2 is not None
    result = {
        "schema_version": 2 if duo else 1,
        "ok": False,
        "scope_notice": (
            "两个独立真实游戏客户端与一个协议机器人、本机回环；被动解析双方 protobuf 流，"
            "首次登录由适配器触发标准 SDK 成功回调，重启连接由代理注入标准登录握手；"
            "不使用截图或输入自动化。"
            if duo else
            "一个真实游戏客户端与一个协议机器人、本机回环；不使用截图或输入自动化。"
        ),
        "checks": {},
        "errors": [],
    }
    server = None
    worker = None
    worker2 = None
    bot = None
    clients = []
    proxy = None
    data_dir = args.data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    database_path = data_dir / "player.db"
    try:
        server = start_process(
            [
                str(args.server_python),
                "-c",
                SERVER_CODE,
                str(REPO_ROOT),
                str(database_path),
                str(data_dir / "server-debug.log"),
            ],
            REPO_ROOT,
            data_dir / "server.log",
        )
        if not wait_port("127.0.0.1", 11033):
            raise RuntimeError("acceptance server did not start")
        proxy = ClientProxy(11034, 11033)

        bot = Bot(1000001, "127.0.0.1", 11033).start()
        clients.append(bot)
        result["checks"]["protocol_bot_login"] = True

        client = args.client.resolve()
        restart_client = (args.restart_client or client).resolve()
        result["restart_client"] = str(restart_client)
        worker = start_client_worker(args, client, 1000000, data_dir, "real-client-primary")
        result["client_process"] = worker.wait_ready()
        primary_connection = proxy.wait_connection(1)
        result["network_status"] = wait_client_network(worker)
        result["checks"]["real_client_login"] = True
        visible, observed_actions = wait_scene_action_debug(
            bot, 1000000, SceneActionType.SceneActionType_ENTER, timeout=30.0
        )
        result["observed_scene_actions"] = observed_actions
        result["checks"]["real_client_visible_to_bot"] = visible
        if not result["checks"]["real_client_visible_to_bot"]:
            result["bot_recent_ids"] = bot.received_ids[-80:]
            result["bot_errors"] = list(bot.errors)
            raise RuntimeError("real client login did not publish a scene entry")

        secondary_connection = None
        if duo:
            client2 = args.client_2.resolve()
            worker2 = start_client_worker(args, client2, 1000002, data_dir, "real-client-secondary")
            result["client2_process"] = worker2.wait_ready()
            secondary_connection = proxy.wait_connection(2)
            result["client2_network_status"] = wait_client_network(worker2)
            result["checks"]["real_client_2_login"] = True
            result["checks"]["real_client_2_visible_to_bot"] = wait_scene_action_debug(
                bot, 1000002, SceneActionType.SceneActionType_ENTER, timeout=30.0
            )[0]
            primary_observation = proxy.observation(primary_connection)
            secondary_observation = proxy.observation(secondary_connection)
            result["checks"]["primary_received_secondary_enter"] = (
                primary_observation.wait_for(
                    "scene_action", 1000002, 30.0,
                    action=SceneActionType.SceneActionType_ENTER,
                ) is not None
            )
            if not (
                result["checks"]["real_client_2_visible_to_bot"]
                and result["checks"]["primary_received_secondary_enter"]
            ):
                raise RuntimeError("the second real client did not join the observed scene")

        proxy.inject(position_packet(30, 22, 0, 920001), primary_connection)
        result["checks"]["real_client_move_exact_coordinate"] = wait_position(
            bot, 1000000, (30, 22, 0)
        )
        if duo:
            result["checks"]["primary_move_seen_by_secondary_exact"] = (
                secondary_observation.wait_for(
                    "position", 1000000, 8.0, position=(30, 22, 0)
                ) is not None
            )
            proxy.inject(position_packet(28, 20, 0, 930001), secondary_connection)
            result["checks"]["secondary_move_seen_by_primary_exact"] = (
                primary_observation.wait_for(
                    "position", 1000002, 8.0, position=(28, 20, 0)
                ) is not None
            )

        proxy.inject(
            simple_packet(
                MsgId.SceneSitChairReq,
                SceneSitChairReq(chair_id=1, seat_id=0, is_sit=True),
                920002,
            ),
            primary_connection,
        )
        result["checks"]["real_client_sit_broadcast"] = wait_sit(bot, 1000000)
        if duo:
            result["checks"]["primary_sit_seen_by_secondary"] = (
                secondary_observation.wait_for("sit", 1000000, 8.0, is_sit=True) is not None
            )
            proxy.inject(
                simple_packet(
                    MsgId.SceneSitChairReq,
                    SceneSitChairReq(chair_id=1, seat_id=0, is_sit=True),
                    930002,
                ),
                secondary_connection,
            )
            result["checks"]["secondary_sit_seen_by_primary"] = (
                primary_observation.wait_for("sit", 1000002, 8.0, is_sit=True) is not None
            )

        proxy.inject(
            simple_packet(MsgId.SendActionReq, SendActionReq(action_id=101), 920003),
            primary_connection,
        )
        result["checks"]["real_client_action_broadcast"] = wait_action(bot, 1000000, 101)
        if duo:
            result["checks"]["primary_action_seen_by_secondary"] = (
                secondary_observation.wait_for("action", 1000000, 8.0, action_id=101) is not None
            )
            proxy.inject(
                simple_packet(MsgId.SendActionReq, SendActionReq(action_id=102), 930003),
                secondary_connection,
            )
            result["checks"]["secondary_action_seen_by_primary"] = (
                primary_observation.wait_for("action", 1000002, 8.0, action_id=102) is not None
            )

        generation_before = read_generation(database_path)
        proxy.inject(
            simple_packet(MsgId.PlayerOfflineReq, PlayerOfflineReq(), 920004),
            primary_connection,
        )
        worker.quit()
        worker = None
        wait_process_exit(result["client_process"]["pid"])
        result["checks"]["real_client_leave_after_exit"] = wait_for_scene_action(
            bot, 1000000, SceneActionType.SceneActionType_LEAVE
        )
        if duo:
            result["checks"]["primary_leave_seen_by_secondary"] = (
                secondary_observation.wait_for(
                    "scene_action", 1000000, 8.0,
                    action=SceneActionType.SceneActionType_LEAVE,
                ) is not None
            )
            worker2.quit()
            worker2 = None
            restart_observer = Bot(1000003, "127.0.0.1", 11033).start()
            clients.append(restart_observer)
        else:
            restart_observer = bot

        proxy.authenticate_next(1000000, reconnect=True)
        worker = start_client_worker(
            args, restart_client, 1000000, data_dir, "real-client-primary-restart", reconnect=True
        )
        worker.wait_ready()
        with proxy.lock:
            restart_connection_count = proxy.connections + 1
        restart_connection = proxy.wait_connection(restart_connection_count)
        result["restart_connection"] = restart_connection + 1
        time.sleep(2.0)
        proxy.inject(
            simple_packet(MsgId.PlayerMainDataReq, PlayerMainDataReq(), 920005),
            restart_connection,
        )
        generation_after = read_generation(database_path)
        result["generation_before_restart"] = generation_before
        result["generation_after_restart"] = generation_after
        result["checks"]["restart_preserves_session_generation"] = (
            generation_before is not None and generation_before == generation_after
        )
        reentered, restart_actions = wait_scene_action_debug(
            restart_observer, 1000000, SceneActionType.SceneActionType_ENTER, timeout=30.0
        )
        result["restart_scene_actions"] = restart_actions
        result["checks"]["restart_reentered_scene"] = reentered
        result["checks"]["restart_restores_exact_coordinate"] = reentered and wait_position(
            restart_observer, 1000000, (30, 22, 0), timeout=30.0
        )

        worker.quit()
        worker = None
        result["errors"] = list(bot.errors)
        if restart_observer is not bot:
            result["errors"].extend(restart_observer.errors)
        result["errors"].extend(proxy.observer_errors())
        result["ok"] = all(result["checks"].values()) and not result["errors"]
    except Exception as error:
        result["errors"].append(f"{type(error).__name__}: {error}")
        result["errors"].append(traceback.format_exc())
    finally:
        if worker2 is not None:
            stop_process(worker2.process)
        if worker is not None:
            stop_process(worker.process)
        for client in clients:
            client.close()
        if proxy is not None:
            result["errors"].extend(proxy.observer_errors())
            proxy.stop()
        stop_process(server)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--client",
        type=Path,
        default=Path(r"C:\OverFieldLab\runtime\OverFieldLauncher-CN-v1.3.0\profiles\solo\client"),
    )
    parser.add_argument("--restart-client", type=Path, help="Optional fresh validated private client used for the restart phase.")
    parser.add_argument("--fresh-cache", action="store_true")
    parser.add_argument("--force-login", action="store_true")
    parser.add_argument("--client-2", type=Path, help="Optional second independent private client for bidirectional acceptance.")
    parser.add_argument(
        "--launcher-python",
        type=Path,
        default=Path(r"C:\OverFieldLab\runtime\launcher-venv\Scripts\python.exe"),
    )
    parser.add_argument(
        "--server-python",
        type=Path,
        default=Path(r"C:\OverFieldLab\runtime\ofps-venv\Scripts\python.exe"),
    )
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(args)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text + "\n", encoding="utf-8")
    if not result["ok"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
