"""Headless two-server, two-client multiplayer acceptance test."""

import argparse
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from lobby_e2e import Bot
from network.msg_id import MsgId
from network.remote_link import REMOTE_PLAYER_ID_BASE
from proto.net_pb2 import (
    ChatMsgNotice,
    PlayerSceneSyncDataNotice,
    PopEmojiNotice,
    SceneActionType,
    SceneDataNotice,
    ServerSceneSyncDataNotice,
)
from tools.network_impairment import UdpImpairmentConfig, UdpImpairmentRelay


def free_tcp_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_port(port, process, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server exited with code {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"port {port} did not open")


def wait_for_listening(log_path, process, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server exited with code {process.returncode}")
        if log_path.exists() and "Listening on" in log_path.read_text(
            encoding="utf-8", errors="replace"
        ):
            return
        time.sleep(0.05)
    raise TimeoutError("KCP listener did not start")


def wait_for_link(log_path, process, timeout=20.0, minimum=1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server exited with code {process.returncode}")
        if log_path.exists() and log_path.read_text(
            encoding="utf-8", errors="replace"
        ).count("Server connected:") >= minimum:
            return
        time.sleep(0.05)
    raise TimeoutError("KCP link did not reach the required connection count")


def start_server(
    python,
    directory,
    host_id,
    link_port,
    peer_link_port,
    log_path,
    identity_path,
    trusted_node_ids,
    self_addr,
):
    game_port = free_tcp_port()
    http_port = free_tcp_port()
    code = r'''
import sys
sys.path.insert(0, sys.argv[1])
from config import Config
Config.DB_PATH = sys.argv[2]
Config.LOBBY_STATE_PATH = None
Config.LOBBY_HOST_ID = sys.argv[3]
Config.GAME_SERVER_IP = "127.0.0.1"
Config.GAME_SERVER_PORT = int(sys.argv[4])
Config.GAME_SERVER_GADGET_IP = Config.GAME_SERVER_IP
Config.GAME_SERVER_GADGET_PORT = Config.GAME_SERVER_PORT
Config.HTTP_HOST = "127.0.0.1"
Config.HTTP_PORT = int(sys.argv[5])
Config.RES_URL = "http://127.0.0.1:%s/Resources" % Config.HTTP_PORT
Config.SS_SERVER_URL = "http://127.0.0.1:%s" % Config.HTTP_PORT
Config.PAY_URL = "http://127.0.0.1:%s" % Config.HTTP_PORT
Config.PHOTO_SHARE_CDN_URL = "http://127.0.0.1:%s" % Config.HTTP_PORT
Config.ALLOW_LOCAL_TOKEN = True
Config.LOCAL_TOKEN_UIDS = (1000000, 1000001)
Config.METRICS_LOG_INTERVAL_SEC = 3600.0
Config.LINK_OTHER_SERVER = True
Config.SERVER_NAME = sys.argv[3]
Config.LINK_LISTEN = ("127.0.0.1", int(sys.argv[6]))
Config.SELF_ADDR = (sys.argv[11].split(":")[0], int(sys.argv[11].split(":")[1]))
Config.SELF_ADDR_IS_PUBLIC = True
Config.LINK_POOL = [] if int(sys.argv[7]) == 0 else [("127.0.0.1", int(sys.argv[7]))]
Config.LINK_POOL_CACHE = sys.argv[8]
Config.LINK_IDENTITY_PATH = sys.argv[9]
Config.LINK_TRUSTED_NODE_IDS = tuple(sys.argv[10].split(","))
import main
main.main()
'''
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    with open(log_path, "wb") as log:
        process = subprocess.Popen(
            [
                python,
                "-c",
                code,
                str(REPO_ROOT),
                str(directory / f"{host_id}.db"),
                host_id,
                str(game_port),
                str(http_port),
                str(link_port),
                str(peer_link_port),
                str(directory / f"{host_id}.link.json"),
                str(identity_path),
                ",".join(trusted_node_ids),
                f"{self_addr[0]}:{self_addr[1]}",
            ],
            cwd=REPO_ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
    return process, game_port, link_port


def wait_for_remote_enter(bot, timeout=8.0):
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id != MsgId.ServerSceneSyncDataNotice:
            continue
        notice = ServerSceneSyncDataNotice.FromString(body)
        seen.extend(item.player_id for item in notice.data)
        for item in notice.data:
            if item.player_id < REMOTE_PLAYER_ID_BASE:
                continue
            if any(
                action.action_type == SceneActionType.SceneActionType_ENTER
                for action in item.server_data
            ):
                return item.player_id
    raise TimeoutError(f"remote ENTER was not received; seen={seen[-20:]}")


def wait_for_remote_roster(bot, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id != MsgId.SceneDataNotice:
            continue
        notice = SceneDataNotice.FromString(body)
        for player in notice.data.players:
            if player.player_id >= REMOTE_PLAYER_ID_BASE:
                return player.player_id
    raise TimeoutError("remote player was not in the initial scene roster")


def wait_for_remote_position(bot, player_id, expected, timeout=5.0, observed=None):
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
                if not recorder.char_recorder_data_lst:
                    continue
                pos = recorder.char_recorder_data_lst[0].pos
                actual = (int(pos.x), int(pos.y), int(pos.z))
                if observed is not None:
                    observed.append(actual)
                if actual == tuple(expected):
                    return {
                        "player_id": int(player_id),
                        "sent": list(expected),
                        "received": list(actual),
                    }
    return None


def wait_for_remote_chat(bot, player_id, text, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id == MsgId.ChatMsgNotice:
            notice = ChatMsgNotice.FromString(body)
            if notice.msg.player_id == player_id and notice.msg.text == text:
                return True
    return False


def wait_for_remote_emoji(bot, player_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id == MsgId.PopEmojiNotice:
            notice = PopEmojiNotice.FromString(body)
            if notice.from_player_id == player_id:
                return True
    return False


def wait_for_remote_leave(bot, player_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id != MsgId.ServerSceneSyncDataNotice:
            continue
        notice = ServerSceneSyncDataNotice.FromString(body)
        for item in notice.data:
            if item.player_id != player_id:
                continue
            if any(
                action.action_type == SceneActionType.SceneActionType_LEAVE
                for action in item.server_data
            ):
                return True
    return False


def cleanup_directory(path):
    for _ in range(40):
        try:
            shutil.rmtree(path)
            return
        except PermissionError:
            time.sleep(0.05)
        except FileNotFoundError:
            return
    raise PermissionError(f"unable to remove test directory {path}")


def run(python, directory, impair=False):
    result = {
        "passed": False,
        "checks": {},
        "errors": [],
        "events": [],
        "scope_notice": "同机双真实 GameServer 进程与协议机器人；网络损伤为本机回环功能证据，不代表公网或容量。",
    }

    def record(event, **fields):
        result["events"].append(
            {"timestamp": time.time(), "event": event, **fields}
        )

    processes = []
    clients = []
    relays = []
    try:
        from network import remote_link
        from server import link_identity
        from utils.secure_store import atomic_write, protect_bytes

        if remote_link.KCP_IMPORT_FAILED:
            raise RuntimeError(
                "KCP extension is unavailable; build utils/kcp/setup.py first"
            )
        identity_paths = {}
        node_ids = {}
        for host_id in ("host-a", "host-b"):
            private_key = link_identity.generate_private_key()
            raw = link_identity.serialize_private_key(private_key)
            path = directory / f"{host_id}.identity"
            atomic_write(path, protect_bytes(raw, b"ofps-link-identity-v1"))
            identity_paths[host_id] = path
            node_ids[host_id] = link_identity.node_id_for_public_key(
                link_identity.public_key_bytes(private_key)
            )
        link_a = free_udp_port()
        link_b = free_udp_port()
        if impair:
            impairment = UdpImpairmentConfig(
                delay_seconds=0.02,
                jitter_seconds=0.005,
                loss_rate=0.03,
                reorder_rate=0.1,
                reorder_window_seconds=0.01,
                seed=20261129,
                partition_key="kcp-link",
            )
            relay_a = UdpImpairmentRelay(
                ("127.0.0.1", link_a), config=impairment
            ).start()
            relay_b = UdpImpairmentRelay(
                ("127.0.0.1", link_b), config=impairment
            ).start()
            relays.extend((relay_a, relay_b))
            self_addr_a = relay_a.listen_address
            self_addr_b = relay_b.listen_address
            result["network_impairment"] = {
                "enabled": True,
                "config": impairment.__dict__,
                "relay_a": relay_a.stats(),
                "relay_b": relay_b.stats(),
            }
        else:
            self_addr_a = ("127.0.0.1", link_a)
            self_addr_b = ("127.0.0.1", link_b)
            result["network_impairment"] = {"enabled": False}
        server_a, port_a, _ = start_server(
            python,
            directory,
            "host-a",
            link_a,
            0,
            directory / "host-a.log",
            identity_paths["host-a"],
            [node_ids["host-b"]],
            self_addr_a,
        )
        processes.append(server_a)
        wait_for_port(port_a, server_a)
        wait_for_listening(directory / "host-a.log", server_a)
        server_b, port_b, _ = start_server(
            python,
            directory,
            "host-b",
            link_b,
            self_addr_a[1],
            directory / "host-b.log",
            identity_paths["host-b"],
            [node_ids["host-a"]],
            self_addr_b,
        )
        processes.append(server_b)
        wait_for_port(port_b, server_b)
        wait_for_listening(directory / "host-b.log", server_b)
        wait_for_link(directory / "host-b.log", server_b)
        result["checks"]["kcp_link_connected"] = True
        record("kcp_link_connected", host_a=port_a, host_b=port_b)

        first = Bot(1000000, "127.0.0.1", port_a)
        clients.append(first)
        first.start()
        second = Bot(1000001, "127.0.0.1", port_b)
        clients.append(second)
        second.start()

        remote_second = wait_for_remote_enter(first)
        remote_first = wait_for_remote_roster(second)
        result["checks"]["remote_enter_and_initial_roster"] = True
        result["remote_player_ids"] = [remote_first, remote_second]
        record(
            "remote_roster_visible",
            first_remote_player_id=remote_first,
            second_remote_player_id=remote_second,
        )

        for index in range(10):
            first.send_position(10 + index * 2, 20)
            second.send_position(12 + index * 2, 22)
            time.sleep(0.03)
        first_observed = []
        second_observed = []
        first_position = wait_for_remote_position(
            first, remote_second, (30, 22, 0), observed=first_observed
        )
        second_position = wait_for_remote_position(
            second, remote_first, (28, 20, 0), observed=second_observed
        )
        result["checks"]["remote_position_to_first"] = first_position is not None
        result["checks"]["remote_position_to_second"] = second_position is not None
        record(
            "remote_position_coordinates_visible",
            sync_level="protocol_coordinates",
            client_kind="headless_protocol_bot",
            first_remote_player_id=remote_second,
            second_remote_player_id=remote_first,
            first_position=first_position,
            second_position=second_position,
            first_observed=first_observed[-20:],
            second_observed=second_observed[-20:],
            first_received=result["checks"]["remote_position_to_first"],
            second_received=result["checks"]["remote_position_to_second"],
        )

        first.send_chat("multi-host-chat")
        result["checks"]["cross_host_chat"] = wait_for_remote_chat(
            second, remote_first, "multi-host-chat"
        )
        record(
            "cross_host_chat",
            text="multi-host-chat",
            received=result["checks"]["cross_host_chat"],
        )

        first.send_emoji(1)
        result["checks"]["cross_host_emoji"] = wait_for_remote_emoji(
            second, remote_first
        )
        record(
            "cross_host_emoji",
            emoji_id=1,
            received=result["checks"]["cross_host_emoji"],
        )

        if impair:
            link_count_before = directory.joinpath("host-b.log").read_text(
                encoding="utf-8", errors="replace"
            ).count("Server connected:")
            for relay in relays:
                relay.set_partition(True)
            time.sleep(0.3)
            before = [relay.stats()["counters"]["datagrams_forwarded"] for relay in relays]
            first.send_chat("partitioned-chat")
            partitioned_received = wait_for_remote_chat(
                second, remote_first, "partitioned-chat", timeout=1.0
            )
            time.sleep(0.3)
            after = [relay.stats()["counters"]["datagrams_forwarded"] for relay in relays]
            result["checks"]["partition_blocks_cross_host_chat"] = not partitioned_received
            result["checks"]["partition_forwards_zero_datagrams"] = before == after
            record(
                "kcp_partition",
                received=partitioned_received,
                forwarded_before=before,
                forwarded_after=after,
            )
            for relay in relays:
                relay.set_partition(False)
            recovery_started = time.monotonic()
            wait_for_link(
                directory / "host-b.log", server_b, timeout=20.0,
                minimum=link_count_before + 1,
            )
            recovery_seconds = time.monotonic() - recovery_started
            first.send_chat("recovered-chat")
            result["checks"]["kcp_recovers_after_partition"] = wait_for_remote_chat(
                second, remote_first, "recovered-chat", timeout=5.0
            )
            record(
                "kcp_recovered",
                received=result["checks"]["kcp_recovers_after_partition"],
                recovery_seconds=recovery_seconds,
            )
            result["network_impairment"]["after_recovery"] = {
                "relay_a": relay_a.stats(),
                "relay_b": relay_b.stats(),
            }

        second.close()
        clients.remove(second)
        result["checks"]["remote_leave_visible"] = wait_for_remote_leave(
            first, remote_second, timeout=15.0
        )
        result["errors"] = first.errors
        result["passed"] = all(result["checks"].values()) and not result["errors"]
        return result
    except Exception as error:
        result["errors"].append(f"{type(error).__name__}: {error}")
        for client in clients:
            result["errors"].extend(client.errors)
        return result
    finally:
        for relay in relays:
            relay.stop()
        for client in clients:
            client.close()
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5.0)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--impair", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    runtime = Path(r"C:\OverFieldLab\runtime\ofps-multihost-e2e")
    runtime.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="run-", dir=runtime))
    try:
        result = run(args.python, directory, impair=args.impair)
        if not result["passed"]:
            for name in ("host-a.log", "host-b.log"):
                path = directory / name
                if path.exists():
                    shutil.copyfile(path, runtime / f"last-{name}")
            result["server_logs"] = {}
            for name in ("host-a.log", "host-b.log"):
                path = directory / name
                if path.exists():
                    result["server_logs"][name] = path.read_text(
                        encoding="utf-8", errors="replace"
                    )[-12000:]
        text = json.dumps(result, ensure_ascii=False, indent=2)
        print(text)
        if args.output:
            args.output.write_text(text + "\n", encoding="utf-8")
            jsonl_output = args.output.with_suffix(".jsonl")
            jsonl_output.write_text(
                "".join(
                    json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    + "\n"
                    for event in result["events"]
                ),
                encoding="utf-8",
            )
        if not result["passed"]:
            raise SystemExit(1)
    finally:
        cleanup_directory(directory)


if __name__ == "__main__":
    main()
