"""Real GameServer process failover acceptance against three local etcd members."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lobby_e2e import Bot, frame
from network.msg_id import MsgId
from proto.net_pb2 import (
    ChatMsgNotice,
    EGomokuChessBoardStatus,
    GetGomokuOnlineChessboardReq,
    GetGomokuOnlineChessboardRsp,
    GomokuOnlinePlayerPlaceStoneReq,
    GomokuOnlinePlayerPlaceStoneRsp,
    GomokuOnlinePlayerReadyReq,
    GomokuOnlinePlayerReadyRsp,
    GomokuOnlinePlayerStartPlayReq,
    GomokuOnlinePlayerStartPlayRsp,
    SendChatMsgRsp,
    StatusCode,
)
from server.etcd_authority import (
    AuthorityCredential,
    AuthorityError,
    ChannelAuthority,
    EtcdClient,
    NotLeaderError,
)
from server.etcd_sidecar import EtcdSidecar
from tools.etcd_resource_baseline import _cluster_config

CHANNEL_ID = "public"
CONFIG_GENERATION = 1
SCOPE_NOTICE = (
    "单机三进程 etcd 与两个真实 GameServer 进程验收；"
    "不代表跨物理节点、公网链路或真实游戏客户端容量。"
)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_port(port, process, timeout=15.0):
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


def start_server(
    python,
    repo_root,
    directory,
    host_id,
    game_port,
    http_port,
    etcd_endpoint,
    log_path,
    delay_event_applied=0.0,
):
    code = r'''
import os
import sys
import time
sys.path.insert(0, sys.argv[1])
from config import Config
Config.DB_PATH = sys.argv[2]
Config.LOBBY_STATE_PATH = sys.argv[3]
Config.LOBBY_HOST_ID = sys.argv[4]
Config.LOBBY_ETCD_ENDPOINT = sys.argv[5]
Config.LOBBY_ETCD_EXECUTABLE = ""
Config.LOBBY_CHANNEL_ID = "public"
Config.LOBBY_CONFIG_GENERATION = 1
Config.LOBBY_LEASE_SECONDS = 2.0
Config.LOBBY_SNAPSHOT_INTERVAL_SEC = 0.2
Config.GAME_SERVER_IP = "127.0.0.1"
Config.GAME_SERVER_PORT = int(sys.argv[6])
Config.GAME_SERVER_GADGET_IP = Config.GAME_SERVER_IP
Config.GAME_SERVER_GADGET_PORT = Config.GAME_SERVER_PORT
Config.HTTP_HOST = "127.0.0.1"
Config.HTTP_PORT = int(sys.argv[7])
Config.RES_URL = "http://127.0.0.1:%s/Resources" % Config.HTTP_PORT
Config.SS_SERVER_URL = "http://127.0.0.1:%s" % Config.HTTP_PORT
Config.PAY_URL = "http://127.0.0.1:%s" % Config.HTTP_PORT
Config.PHOTO_SHARE_CDN_URL = "http://127.0.0.1:%s" % Config.HTTP_PORT
Config.ALLOW_LOCAL_TOKEN = True
Config.LOCAL_TOKEN_UIDS = (1000000, 1000001)
Config.VERIFY_TOKEN = False
Config.LINK_OTHER_SERVER = False
Config.METRICS_LOG_INTERVAL_SEC = 3600.0
delay = float(sys.argv[8])
if delay > 0:
    from server.replicated_events import ReplicatedEventLog
    original_mark_applied = ReplicatedEventLog.mark_applied
    def delayed_mark_applied(self, *args, **kwargs):
        time.sleep(delay)
        return original_mark_applied(self, *args, **kwargs)
    ReplicatedEventLog.mark_applied = delayed_mark_applied
import main
main.main()
'''
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    with open(log_path, "wb") as log:
        kwargs["stdout"] = log
        process = subprocess.Popen(
            [
                python,
                "-c",
                code,
                str(repo_root),
                str(directory / "player.db"),
                str(directory / "lobby-state.json"),
                host_id,
                etcd_endpoint,
                str(game_port),
                str(http_port),
                str(delay_event_applied),
            ],
            cwd=repo_root,
            **kwargs,
        )
    return process


def load_credential(client):
    current = client.range("channels/public/host")
    if current is None:
        raise RuntimeError("channel host record is missing")
    value = json.loads(current["value"])
    return AuthorityCredential(
        channel_id=CHANNEL_ID,
        host_id=value["host_id"],
        app_term=int(value["app_term"]),
        config_generation=int(value["config_generation"]),
        lease_id=int(current["lease"]),
        key_version=int(current["version"]),
        key="channels/public/host",
        noop_committed=True,
        key_revision=int(current["mod_revision"]),
    )


def wait_for_snapshot(authority, host_id, player_ids, timeout=10.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        raw = authority.load_snapshot(CHANNEL_ID)
        if raw is not None:
            last = json.loads(raw)
            if last.get("host_id") == host_id and all(
                str(player_id) in last.get("projections", {}) for player_id in player_ids
            ):
                return last
        time.sleep(0.05)
    raise TimeoutError(f"snapshot for {host_id} did not contain {player_ids}: {last}")


def wait_for_roster(authority, player_ids, timeout=10.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        raw = authority.load_roster(CHANNEL_ID)
        if raw is not None:
            last = json.loads(raw)
            members = {int(item["player_id"]) for item in last.get("members", [])}
            if set(player_ids).issubset(members):
                return last
        time.sleep(0.05)
    raise TimeoutError(f"roster did not contain {player_ids}: {last}")


def wait_for_chat(bot, text, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id == MsgId.ChatMsgNotice:
            notice = ChatMsgNotice.FromString(body)
            if notice.msg.text == text:
                return notice
    raise TimeoutError(f"chat notice not received: {text}")


def wait_for_response(bot, packet_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg_id, body = bot.next_message(timeout=0.1)
        except queue.Empty:
            continue
        if msg_id == MsgId.SendChatMsgRsp:
            response = SendChatMsgRsp.FromString(body)
            if response.status == StatusCode.StatusCode_OK:
                return response
    raise TimeoutError(f"chat response {packet_id} not received")


def send_gomoku_request(bot, msg_id, request, packet_id):
    bot.sock.sendall(frame(msg_id, request.SerializeToString(), packet_id))


def wait_for_gomoku_response(bot, msg_id, timeout=5.0):
    _, body = bot.wait_for(msg_id, timeout=timeout)
    return body


def start_zero_wager_round(first, second, board_id, packet_base):
    for offset, bot in enumerate((first, second)):
        send_gomoku_request(
            bot,
            MsgId.GomokuOnlinePlayerReadyReq,
            GomokuOnlinePlayerReadyReq(id=board_id, coin_num=0),
            packet_base + offset,
        )
        response = GomokuOnlinePlayerReadyRsp.FromString(
            wait_for_gomoku_response(bot, MsgId.GomokuOnlinePlayerReadyRsp)
        )
        if response.status != StatusCode.StatusCode_OK:
            raise AssertionError("gomoku ready rejected")
    send_gomoku_request(
        first,
        MsgId.GomokuOnlinePlayerStartPlayReq,
        GomokuOnlinePlayerStartPlayReq(id=board_id),
        packet_base + 2,
    )
    response = GomokuOnlinePlayerStartPlayRsp.FromString(
        wait_for_gomoku_response(first, MsgId.GomokuOnlinePlayerStartPlayRsp)
    )
    if response.status != StatusCode.StatusCode_OK:
        raise AssertionError("gomoku start rejected")


def place_gomoku_stone(bot, board_id, packet_id, row=7, col=0):
    request = GomokuOnlinePlayerPlaceStoneReq(id=board_id, row=row, col=col)
    send_gomoku_request(
        bot, MsgId.GomokuOnlinePlayerPlaceStoneReq, request, packet_id
    )
    return GomokuOnlinePlayerPlaceStoneRsp.FromString(
        wait_for_gomoku_response(bot, MsgId.GomokuOnlinePlayerPlaceStoneRsp)
    )


def wait_for_host_key_gone(client, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if client.range("channels/public/host") is None:
                return
        except AuthorityError:
            pass
        time.sleep(0.05)
    raise TimeoutError("old channel host lease did not expire")


def wait_for_credential(client, host_id, minimum_term, timeout=10.0):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            credential = load_credential(client)
            if (
                credential.host_id == host_id
                and credential.app_term >= minimum_term
            ):
                return credential
        except (AuthorityError, RuntimeError, ValueError) as error:
            last_error = error
        time.sleep(0.05)
    raise TimeoutError(f"credential for {host_id} not available: {last_error}")


def expect_rejection(action):
    try:
        action()
    except (AuthorityError, NotLeaderError) as error:
        return type(error).__name__
    raise AssertionError("stale authority operation was accepted")


def run_acceptance(args):
    report = {
        "schema_version": 1,
        "ok": False,
        "scope_notice": SCOPE_NOTICE,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "checks": {},
    }
    sidecars = []
    servers = []
    bots = []
    try:
        executable = Path(args.executable).expanduser().resolve()
        if not executable.is_file():
            raise FileNotFoundError(f"etcd executable not found: {executable}")
        data_root = Path(args.data_dir).expanduser().resolve()
        data_root.mkdir(parents=True, exist_ok=True)
        configs = _cluster_config(
            "cluster", data_root / "etcd", args.client_base_port, args.peer_base_port
        )
        for config in configs:
            sidecar = EtcdSidecar(
                executable,
                startup_timeout=args.startup_timeout,
                **config,
            )
            sidecars.append(sidecar)
            sidecar.start(wait_for_health=False)
        for sidecar in sidecars:
            sidecar.wait_until_healthy(timeout=args.startup_timeout)
        report["checks"]["three_etcd_members_healthy"] = True

        client = EtcdClient(configs[1]["client_url"])
        authority = ChannelAuthority(client, lease_seconds=2.0)
        game_port_a = free_port()
        http_port_a = free_port()
        host_a = start_server(
            sys.executable,
            REPO_ROOT,
            data_root,
            "host-a",
            game_port_a,
            http_port_a,
            configs[0]["client_url"],
            data_root / "host-a.log",
            delay_event_applied=args.delay_event_applied,
        )
        servers.append(host_a)
        wait_for_port(game_port_a, host_a)
        first = Bot(1000000, "127.0.0.1", game_port_a).start()
        second = Bot(1000001, "127.0.0.1", game_port_a).start()
        bots.extend([first, second])
        first.send_position(11, 22, 33)
        second.send_position(44, 55, 66)
        wait_for_snapshot(authority, "host-a", (1000000, 1000001))
        wait_for_roster(authority, (1000000, 1000001))
        report["checks"]["real_server_periodic_snapshot_and_roster"] = True

        chat_packet_id = 900001
        first.send_chat("before-crash-window", packet_id=chat_packet_id)
        wait_for_response(first, chat_packet_id)
        notice = wait_for_chat(second, "before-crash-window")
        report["chat_identity"] = {
            "packet_id": chat_packet_id,
            "session_generation": notice.msg.session_generation,
            "event_seq": notice.msg.event_seq,
        }
        report["checks"]["real_chat_committed_broadcast_and_history"] = True

        gomoku_board_id = 8800
        gomoku_packet_id = 910003
        start_zero_wager_round(first, second, gomoku_board_id, 910000)
        first_move = place_gomoku_stone(first, gomoku_board_id, gomoku_packet_id)
        if first_move.status != StatusCode.StatusCode_OK:
            raise AssertionError("initial gomoku move rejected")
        first_move_bytes = first_move.SerializeToString()
        report["request_journal_identity"] = {
            "msg_id": MsgId.GomokuOnlinePlayerPlaceStoneReq,
            "packet_id": gomoku_packet_id,
            "board_id": gomoku_board_id,
        }

        old_credential = load_credential(client)
        killed_at = time.monotonic()
        host_a.kill()
        host_a.wait(timeout=5.0)
        sidecars[0].process.kill()
        sidecars[0].process.wait(timeout=5.0)
        sidecars[0].state = "FAILED"
        report["checks"]["host_and_etcd_member_killed"] = True

        wait_for_host_key_gone(client, args.failover_timeout)

        game_port_b = free_port()
        http_port_b = free_port()
        host_b = start_server(
            sys.executable,
            REPO_ROOT,
            data_root,
            "host-b",
            game_port_b,
            http_port_b,
            configs[1]["client_url"],
            data_root / "host-b.log",
        )
        servers.append(host_b)
        wait_for_port(game_port_b, host_b)
        new_credential = wait_for_credential(
            client, "host-b", old_credential.app_term + 1
        )
        if new_credential.host_id != "host-b" or new_credential.app_term <= old_credential.app_term:
            raise AssertionError("new host did not acquire a higher authority term")
        report["failover_seconds"] = time.monotonic() - killed_at
        report["new_authority"] = asdict(new_credential)
        report["checks"]["real_server_acquired_new_term"] = True

        for bot in bots:
            bot.close()
        bots.clear()
        first = Bot(1000000, "127.0.0.1", game_port_b)
        first.packet_id = chat_packet_id
        first.start(reconnect=True)
        second = Bot(1000001, "127.0.0.1", game_port_b).start()
        bots.extend([first, second])
        wait_for_snapshot(authority, "host-b", (1000000, 1000001))
        wait_for_roster(authority, (1000000, 1000001))
        report["checks"]["real_server_restored_snapshot_and_roster"] = True

        first.send_chat("before-crash-window", packet_id=chat_packet_id)
        wait_for_response(first, chat_packet_id)
        replayed = wait_for_chat(second, "before-crash-window")
        if (
            replayed.msg.session_generation != notice.msg.session_generation
            or replayed.msg.event_seq != notice.msg.event_seq
        ):
            raise AssertionError("replayed chat identity changed after failover")
        report["checks"]["unapplied_event_side_effect_recovered"] = True

        replayed_move = place_gomoku_stone(
            first, gomoku_board_id, gomoku_packet_id
        )
        if replayed_move.SerializeToString() != first_move_bytes:
            raise AssertionError("journaled gomoku response changed after failover")
        send_gomoku_request(
            second,
            MsgId.GetGomokuOnlineChessboardReq,
            GetGomokuOnlineChessboardReq(id=gomoku_board_id),
            910004,
        )
        board_response = GetGomokuOnlineChessboardRsp.FromString(
            wait_for_gomoku_response(second, MsgId.GetGomokuOnlineChessboardRsp)
        )
        if (
            board_response.status != StatusCode.StatusCode_OK
            or board_response.board_state
            != EGomokuChessBoardStatus.EGomokuChessBoardStatus_Playing
            or board_response.board[7 * 15] != 1
            or board_response.next_player_id != second.player_id
        ):
            raise AssertionError("gomoku board was not restored after failover")
        report["checks"]["completed_request_response_replayed_after_failover"] = True
        report["checks"]["gomoku_active_board_recovered_after_failover"] = True

        first.send_chat("after-crash", packet_id=chat_packet_id + 1)
        wait_for_response(first, chat_packet_id + 1)
        wait_for_chat(second, "after-crash")
        report["checks"]["new_leader_accepts_new_chat"] = True

        report["stale_rejections"] = {
            "roster": expect_rejection(
                lambda: authority.commit_roster(old_credential, b"stale")
            ),
            "snapshot": expect_rejection(
                lambda: authority.commit_snapshot(old_credential, b"stale")
            ),
        }
        report["checks"]["old_game_server_credential_rejected"] = True
        report["ok"] = all(report["checks"].values())
    except Exception as error:
        report["error"] = {"type": type(error).__name__, "message": str(error)}
    finally:
        for bot in bots:
            bot.close()
        for process in servers:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5.0)
        for sidecar in reversed(sidecars):
            try:
                sidecar.stop()
            except Exception as error:
                report["ok"] = False
                report.setdefault("cleanup_errors", []).append(
                    {"name": sidecar.name, "type": type(error).__name__, "message": str(error)}
                )
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    return report


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--client-base-port", type=int, default=24779)
    parser.add_argument("--peer-base-port", type=int, default=25780)
    parser.add_argument("--startup-timeout", type=float, default=30.0)
    parser.add_argument("--failover-timeout", type=float, default=20.0)
    parser.add_argument("--delay-event-applied", type=float, default=30.0)
    parser.add_argument("--output", type=Path)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    report = run_acceptance(args)
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(text, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
