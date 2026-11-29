"""Validate stale-host SQLite writes with two real processes and real etcd."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server.etcd_authority import AuthorityError, ChannelAuthority, EtcdClient
from server.etcd_sidecar import EtcdSidecar
from tools.etcd_resource_baseline import _cluster_config

SCOPE_NOTICE = (
    "单节点 etcd 与三个共享 SQLite 的真实工作进程验收；"
    "不代表跨物理节点文件系统、公网链路或真实游戏客户端容量。"
)

WORKER_CODE = r'''
import json
import sys
import uuid
sys.path.insert(0, sys.argv[1])
from config import Config
Config.DB_PATH = sys.argv[2]
Config.IN_MEMORY = False
Config.LOBBY_ETCD_ENDPOINT = sys.argv[3]
Config.LOBBY_ETCD_EXECUTABLE = ""
Config.LOBBY_CHANNEL_ID = "public"
Config.LOBBY_CONFIG_GENERATION = 1
Config.LOBBY_LEASE_SECONDS = 2.0
Config.LOBBY_HOST_ID = sys.argv[4]
import utils.db as db
from server.etcd_authority import AuthorityError, ChannelAuthority, EtcdClient

db.init()
client = EtcdClient(Config.LOBBY_ETCD_ENDPOINT)
authority = ChannelAuthority(client, lease_seconds=2.0)
credential = authority.acquire("public", Config.LOBBY_HOST_ID, 1)
try:
    credential = authority.commit_noop(credential)
except Exception:
    authority.release(credential)
    raise
incarnation = uuid.uuid4().hex
print(json.dumps({"stage": "activating", "host_id": Config.LOBBY_HOST_ID}), flush=True)
db.activate_authority("public", 1, Config.LOBBY_HOST_ID, incarnation, credential.app_term)
db.initialize_schema()
db.db.execute(
    "INSERT INTO players(player_id, player_name) VALUES (1, ?) "
    "ON CONFLICT(player_id) DO UPDATE SET player_name=excluded.player_name",
    (Config.LOBBY_HOST_ID,),
)
db.set_kv(1, "fencing", "owner", Config.LOBBY_HOST_ID.encode())
print(json.dumps({
    "ready": True,
    "host_id": Config.LOBBY_HOST_ID,
    "term": credential.app_term,
    "lease_id": credential.lease_id,
}), flush=True)

for line in sys.stdin:
    command = json.loads(line)
    try:
        operation = command["op"]
        if operation == "write_kv":
            db.set_kv(1, "fencing", command["key"], command["value"].encode())
        elif operation == "write_direct":
            db.conn.execute(
                "UPDATE players SET player_name=? WHERE player_id=1",
                (command["value"],),
            )
        elif operation == "activate":
            db.activate_authority(
                "public",
                1,
                command["host_id"],
                command["incarnation"],
                command["term"],
            )
        else:
            raise ValueError("unknown operation")
        print(json.dumps({"ok": True, "op": operation}), flush=True)
    except Exception as error:
        print(json.dumps({
            "ok": False,
            "op": command.get("op"),
            "error": type(error).__name__,
            "message": str(error),
        }), flush=True)
'''


def start_worker(python, repo_root, data_root, host_id, endpoint, log_path):
    kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "bufsize": 1,
        "cwd": repo_root,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    with open(log_path, "wb") as log:
        kwargs["stderr"] = log
        return subprocess.Popen(
            [
                python,
                "-c",
                WORKER_CODE,
                str(repo_root),
                str(data_root / "player.db"),
                endpoint,
                host_id,
            ],
            **kwargs,
        )


def read_json_line(process, timeout=15.0):
    import queue
    import threading

    result = queue.Queue()

    def read():
        try:
            result.put(process.stdout.readline())
        except Exception as error:
            result.put(error)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError("worker response timed out")
    value = result.get_nowait()
    if isinstance(value, Exception):
        raise value
    if not value:
        raise RuntimeError(f"worker exited with code {process.poll()}")
    return json.loads(value)


def wait_for_activation_stage(process, timeout=15.0):
    value = read_json_line(process, timeout=timeout)
    if value.get("stage") != "activating":
        raise RuntimeError(f"worker did not reach activation stage: {value}")
    return value


def command(process, **value):
    process.stdin.write(json.dumps(value) + "\n")
    process.stdin.flush()
    return read_json_line(process)


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        process.stdin.close()
        process.wait(timeout=5.0)
    except Exception:
        process.kill()
        process.wait(timeout=5.0)


def run_acceptance(args):
    report = {
        "schema_version": 1,
        "ok": False,
        "scope_notice": SCOPE_NOTICE,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "checks": {},
    }
    sidecars = []
    workers = []
    prior_writer = None
    try:
        executable = Path(args.executable).expanduser().resolve()
        if not executable.is_file():
            raise FileNotFoundError(f"etcd executable not found: {executable}")
        data_root = Path(args.data_dir).expanduser().resolve()
        data_root.mkdir(parents=True, exist_ok=True)
        configs = _cluster_config(
            "single", data_root / "etcd", args.client_base_port, args.peer_base_port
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
        report["checks"]["single_etcd_member_healthy"] = True

        endpoint = configs[0]["client_url"]
        host_a = start_worker(
            sys.executable,
            REPO_ROOT,
            data_root,
            "host-a",
            endpoint,
            data_root / "host-a.log",
        )
        workers.append(host_a)
        wait_for_activation_stage(host_a)
        ready_a = read_json_line(host_a)
        if not ready_a.get("ready") or ready_a["term"] != 1:
            raise AssertionError(f"host-a failed to activate: {ready_a}")
        host_a_duplicate = start_worker(
            sys.executable,
            REPO_ROOT,
            data_root,
            "host-a",
            endpoint,
            data_root / "host-a-duplicate.log",
        )
        workers.append(host_a_duplicate)
        ready_duplicate = None
        try:
            wait_for_activation_stage(host_a_duplicate)
            ready_duplicate = read_json_line(host_a_duplicate)
        except RuntimeError as error:
            report["duplicate_start_error"] = str(error)
        if ready_duplicate is None:
            report["checks"]["same_host_duplicate_rejected_before_db_activation"] = True
            revocation_lease_id = ready_a["lease_id"]
        else:
            if not ready_duplicate.get("ready") or ready_duplicate["term"] != 1:
                raise AssertionError(f"duplicate host-a failed to activate: {ready_duplicate}")
            duplicate_stale = command(
                host_a, op="write_kv", key="duplicate-stale", value="bad"
            )
            if (
                duplicate_stale.get("ok") is not False
                or duplicate_stale.get("error") != "IntegrityError"
            ):
                raise AssertionError("duplicate host identity did not invalidate old context")
            report["checks"]["same_host_new_incarnation_fenced_old_process"] = True
            report["duplicate_identity_rejection"] = duplicate_stale
            revocation_lease_id = ready_duplicate["lease_id"]

        prior_writer = sqlite3.connect(
            data_root / "player.db", isolation_level=None, check_same_thread=False
        )
        prior_writer.execute("BEGIN IMMEDIATE")
        prior_writer.execute(
            "INSERT INTO player_kv(player_id, ns, k, v) VALUES (1, 'fencing', 'pre_fence', ?)",
            (b"prior-authorized",),
        )

        client = EtcdClient(configs[0]["client_url"])
        try:
            client.revoke(revocation_lease_id)
        except AuthorityError as error:
            if "requested lease not found" not in str(error):
                raise
        commit_errors = []
        commit_states = []
        lock_timing = {}

        def commit_prior_write():
            try:
                lock_timing["commit_started_at"] = time.monotonic()
                prior_writer.commit()
                lock_timing["commit_finished_at"] = time.monotonic()
                commit_states.append(
                    prior_writer.execute(
                        "SELECT v FROM player_kv WHERE player_id=1 AND ns='fencing' AND k='pre_fence'"
                    ).fetchone()
                )
            except Exception as error:
                commit_errors.append(str(error))

        host_b = start_worker(
            sys.executable,
            REPO_ROOT,
            data_root,
            "host-b",
            endpoint,
            data_root / "host-b.log",
        )
        workers.append(host_b)
        wait_for_activation_stage(host_b)
        lock_timing["activation_stage_at"] = time.monotonic()
        committer = threading.Timer(0.5, commit_prior_write)
        committer.start()
        ready_b = read_json_line(host_b)
        lock_timing["ready_at"] = time.monotonic()
        if not ready_b.get("ready") or ready_b["term"] != 2:
            raise AssertionError(f"host-b failed to activate: {ready_b}")
        committer.join(timeout=5.0)
        prior_writer.close()
        if commit_errors:
            raise AssertionError(f"prior write commit failed: {commit_errors}")
        if lock_timing["activation_stage_at"] >= lock_timing["commit_started_at"]:
            raise AssertionError("host-b did not reach activation before prior writer commit")
        report["lock_wait_timing"] = lock_timing
        report["prior_writer_after_commit"] = [
            row[0].decode() if row else None for row in commit_states
        ]
        report["terms"] = {
            "host_a": ready_a["term"],
            "host_a_duplicate": ready_duplicate["term"] if ready_duplicate else None,
            "host_b": ready_b["term"],
        }
        report["checks"]["new_host_advanced_sqlite_fence"] = True
        report["checks"]["fence_activation_waited_for_prior_writer"] = True

        stale_results = {
            "kv": command(host_a, op="write_kv", key="stale", value="bad"),
            "direct": command(host_a, op="write_direct", value="stale-direct"),
            "downgrade": command(
                host_a,
                op="activate",
                host_id="host-a",
                incarnation="c" * 32,
                term=1,
            ),
        }
        report["stale_results"] = stale_results
        if not all(
            result.get("ok") is False
            and result.get("error") in ("IntegrityError", "RuntimeError")
            for result in stale_results.values()
        ):
            raise AssertionError("stale host was not fully fenced")
        if "stale database authority" not in stale_results["kv"]["message"]:
            raise AssertionError("stale KV write failed for the wrong reason")
        if "stale database authority" not in stale_results["direct"]["message"]:
            raise AssertionError("stale direct write failed for the wrong reason")
        if "cannot move backwards" not in stale_results["downgrade"]["message"]:
            raise AssertionError("fence downgrade failed for the wrong reason")
        report["checks"]["stale_host_kv_and_direct_writes_rejected"] = True
        report["checks"]["stale_host_cannot_downgrade_fence"] = True

        fresh_result = command(host_b, op="write_kv", key="fresh", value="ok")
        if not fresh_result.get("ok"):
            raise AssertionError(f"new host write failed: {fresh_result}")
        report["checks"]["new_host_can_continue_writing"] = True

        connection = sqlite3.connect(data_root / "player.db")
        try:
            marker = connection.execute(
                "SELECT v FROM player_kv WHERE player_id=1 AND ns='fencing' AND k='owner'"
            ).fetchone()
            stale = connection.execute(
                "SELECT v FROM player_kv WHERE player_id=1 AND ns='fencing' AND k='stale'"
            ).fetchone()
            pre_fence = connection.execute(
                "SELECT v FROM player_kv WHERE player_id=1 AND ns='fencing' AND k='pre_fence'"
            ).fetchone()
            fresh = connection.execute(
                "SELECT v FROM player_kv WHERE player_id=1 AND ns='fencing' AND k='fresh'"
            ).fetchone()
            player_name = connection.execute(
                "SELECT player_name FROM players WHERE player_id=1"
            ).fetchone()
            fence = connection.execute(
                "SELECT host_id, epoch FROM ofps_db_authority WHERE singleton=1"
            ).fetchone()
        finally:
            connection.close()
        report["database"] = {
            "owner": marker[0].decode() if marker else None,
            "stale": stale[0].decode() if stale else None,
            "pre_fence": pre_fence[0].decode() if pre_fence else None,
            "fresh": fresh[0].decode() if fresh else None,
            "player_name": player_name[0] if player_name else None,
            "fence": list(fence) if fence else None,
        }
        if report["database"] != {
            "owner": "host-b",
            "stale": None,
            "pre_fence": "prior-authorized",
            "fresh": "ok",
            "player_name": "host-b",
            "fence": ["host-b", 2],
        }:
            raise AssertionError("database state does not match fenced host")
        report["checks"]["database_state_unchanged_by_stale_host"] = True
        report["ok"] = all(report["checks"].values())
    except Exception as error:
        report["error"] = {"type": type(error).__name__, "message": str(error)}
    finally:
        if prior_writer is not None:
            try:
                prior_writer.close()
            except Exception as error:
                report["ok"] = False
                report.setdefault("cleanup_errors", []).append(str(error))
        for process in workers:
            try:
                stop_process(process)
            except Exception as error:
                report["ok"] = False
                report.setdefault("cleanup_errors", []).append(str(error))
        for sidecar in reversed(sidecars):
            try:
                sidecar.stop()
            except Exception as error:
                report["ok"] = False
                report.setdefault("cleanup_errors", []).append(str(error))
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    return report


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--client-base-port", type=int, default=24779)
    parser.add_argument("--peer-base-port", type=int, default=25780)
    parser.add_argument("--startup-timeout", type=float, default=30.0)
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
