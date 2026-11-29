"""Hidden-desktop real-client worker for protocol-level acceptance."""

import argparse
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

RUNTIME = Path(r"C:\OverFieldLab\runtime\OverFieldLauncher-CN-v1.3.0")
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import frida
import taptap_private_runner as runner
from client_identity import CORE_FILES, file_digest, is_reparse_point, read_ready_marker
from profile_manager import _purge_runtime_caches, write_json
from service_runner import ProcessCleanupError, process_record, terminate_process_tree


def validate_core_cache(client):
    client = Path(client).resolve()
    if is_reparse_point(client):
        raise ValueError("Refusing a linked private-client root")
    marker = client / "client-ready.json"
    recorded = read_ready_marker(marker)
    source = Path(recorded["source"])
    for name in CORE_FILES:
        expected = recorded["files"].get(name)
        if not expected or file_digest(source / name) != expected:
            raise ValueError(f"Private client source changed: {name}")
        if file_digest(client / name) != expected:
            raise ValueError(f"Private client copy changed: {name}")
    return recorded


def agent_source(config):
    source = runner.agent_source(config)
    extra = Path(__file__).with_name("real_client_agent.js").read_text(encoding="utf-8")
    marker = "  installed=true;"
    if marker not in source:
        raise RuntimeError("QuickSDK agent insertion point is unavailable")
    source = source.replace(marker, extra + "\n" + marker, 1)
    return source.replace("message:String(e)", "message:String(e),stack:e.stack")


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_ulong),
        ("dwY", ctypes.c_ulong),
        ("dwXSize", ctypes.c_ulong),
        ("dwYSize", ctypes.c_ulong),
        ("dwXCountChars", ctypes.c_ulong),
        ("dwYCountChars", ctypes.c_ulong),
        ("dwFillAttribute", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("wShowWindow", ctypes.c_ushort),
        ("cbReserved2", ctypes.c_ushort),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_ulong),
        ("dwThreadId", ctypes.c_ulong),
    ]


user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.CreateDesktopW.argtypes = [
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_void_p,
    ctypes.c_ulong,
    ctypes.c_ulong,
    ctypes.c_void_p,
]
user32.CreateDesktopW.restype = ctypes.c_void_p
user32.CloseDesktop.argtypes = [ctypes.c_void_p]
user32.CloseDesktop.restype = ctypes.c_bool

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateProcessW.argtypes = [
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.c_ulong,
    ctypes.c_void_p,
    ctypes.c_wchar_p,
    ctypes.POINTER(STARTUPINFOW),
    ctypes.POINTER(PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = ctypes.c_int
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = ctypes.c_int
kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
kernel32.ResumeThread.restype = ctypes.c_ulong


def spawn_hidden(argv, cwd):
    desktop_name = f"OFPS_REAL_E2E_{os.getpid()}_{time.time_ns()}"
    desktop = user32.CreateDesktopW(desktop_name, None, None, 0, 0x10000000, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    startup = STARTUPINFOW()
    startup.cb = ctypes.sizeof(STARTUPINFOW)
    startup.lpDesktop = desktop_name
    process = PROCESS_INFORMATION()
    command_line = subprocess.list2cmdline([str(item) for item in argv])
    if not kernel32.CreateProcessW(
        None,
        command_line,
        None,
        None,
        False,
        0x00000004,
        None,
        str(cwd),
        ctypes.byref(startup),
        ctypes.byref(process),
    ):
        error = ctypes.WinError(ctypes.get_last_error())
        user32.CloseDesktop(desktop)
        raise error
    kernel32.CloseHandle(process.hProcess)
    return process.dwProcessId, process.hThread, desktop


def emit(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def process_exists(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError as error:
        if getattr(error, "winerror", None) in (3, 87):
            return False
        raise


def run(args):
    config = runner.validated_config(args.client, args.host, args.port, args.uid)
    config["reconnect"] = bool(args.reconnect)
    config["forceLogin"] = bool(args.force_login)
    client = Path(args.client).resolve()
    profile = client.parent
    validate_core_cache(client)
    if args.fresh_cache:
        _purge_runtime_caches(client)
    log_path = runner._private_output(args.log, profile)
    result_path = runner._private_output(args.result_path, profile) if args.result_path else None
    pid_path = runner._private_output(args.pid_path, profile) if args.pid_path else None
    log_path.parent.mkdir(parents=True, exist_ok=True)

    device = frida.get_local_device()
    executable = client / "launcher.exe"
    player_log = runner._private_output(log_path.with_name("Player.log"), profile)
    pid, thread, desktop = spawn_hidden(
        [str(executable), "-logFile", str(player_log)], client
    )
    record = None
    session = None
    script = None
    done = threading.Event()
    ready = threading.Event()
    failures = []
    commands = queue.Queue()

    def message(payload, data):
        event = payload.get("payload", {}) if payload.get("type") == "send" else {
            "event": "adapter-error",
            "message": payload.get("description", "Agent error"),
        }
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        if event.get("event") == "adapter-ready":
            ready.set()
        if event.get("event") == "adapter-error":
            failures.append(event)
            done.set()

    def read_commands():
        for line in sys.stdin:
            commands.put(line.strip())
        commands.put(None)

    try:
        record = process_record(pid, executable)
        if pid_path:
            write_json(pid_path, record)
        session = device.attach(pid)
        session.on("detached", lambda *_: done.set())
        script = session.create_script(agent_source(config))
        script.on("message", message)
        script.load()
        kernel32.ResumeThread(thread)
        kernel32.CloseHandle(thread)
        thread = None

        deadline = time.monotonic() + 50.0
        while not ready.is_set() and not done.is_set() and time.monotonic() < deadline:
            done.wait(0.1)
        if not ready.is_set() or failures:
            raise RuntimeError(f"real client adapter failed: {failures}")
        if result_path:
            write_json(result_path, dict(record, adapter="quicksdk-local", ready=True))
        emit({"event": "worker-ready", "pid": pid, "uid": args.uid})

        reader = threading.Thread(target=read_commands, daemon=True)
        reader.start()
        while not done.is_set():
            try:
                line = commands.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            try:
                command = json.loads(line)
                name = command["op"]
                if name == "quit":
                    result = script.exports_sync.quit()
                    done.wait(10.0)
                elif name == "status":
                    result = script.exports_sync.status()
                else:
                    raise ValueError("unknown operation")
                emit({"ok": True, "op": name, "result": result})
            except Exception as error:
                emit({"ok": False, "op": command.get("op") if 'command' in locals() else None,
                      "error": type(error).__name__, "message": str(error)})
        if failures:
            raise RuntimeError(f"real client adapter reported an error: {failures}")
    finally:
        if thread is not None:
            kernel32.CloseHandle(thread)
        cleanup_errors = []
        if record is not None and process_exists(record["pid"]):
            try:
                terminate_process_tree(record)
            except Exception as error:
                if process_exists(record["pid"]):
                    cleanup_errors.append(str(error))
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass
        user32.CloseDesktop(desktop)
        if pid_path and not is_reparse_point(pid_path):
            pid_path.unlink(missing_ok=True)
        if cleanup_errors:
            raise ProcessCleanupError("real client cleanup failed: " + "; ".join(cleanup_errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=21000)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--reconnect", action="store_true")
    parser.add_argument("--fresh-cache", action="store_true")
    parser.add_argument("--force-login", action="store_true")
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--result-path", type=Path)
    parser.add_argument("--pid-path", type=Path)
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
