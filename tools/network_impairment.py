"""Real loopback-capable TCP/UDP network impairment primitives.

TCP is a lossless, ordered byte-stream proxy.  Partitioning a TCP connection
closes that connection and rejects new streams; it is *not* TCP packet loss.
UDP relays preserve datagram boundaries and can delay, reorder, drop, rate
limit, or partition each client flow.

All scheduling deadlines use ``time.monotonic``.  Queues and UDP pending
heaps are bounded.  Background failures are retained in ``stats()['errors']``
and can be surfaced with ``raise_if_failed()``.
"""

from __future__ import annotations

import heapq
import math
import queue
import random
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any


SCOPE_NOTICE = (
    "单机功能证据，不代表公网/容量；TCP包级丢包需外部后端。"
)

# perf_counter is monotonic and high-resolution on Windows, where
# _CLOCK() may advance only once per 15.6 ms scheduler tick.
_CLOCK = time.perf_counter


def _nonnegative(name: str, value: float) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return value


def _positive(name: str, value: float) -> float:
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def _probability(name: str, value: float) -> float:
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return value


def _queue_size(name: str, value: int) -> int:
    value = int(value)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _address(value: tuple[str, int], name: str) -> tuple[str, int]:
    if not isinstance(value, tuple) or len(value) != 2:
        raise ValueError(f"{name} must be a (host, port) tuple")
    host, port = value
    if not isinstance(host, str) or not host:
        raise ValueError(f"{name} host must be a non-empty string")
    port = int(port)
    if not 0 <= port <= 65535:
        raise ValueError(f"{name} port must be between 0 and 65535")
    return host, port


def _close_socket(sock: socket.socket | None, *, stream: bool) -> None:
    if sock is None:
        return
    if stream:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        sock.close()
    except OSError:
        pass


def _interruptible_wait(
    deadline: float,
    primary: threading.Event,
    secondary: threading.Event | None = None,
) -> bool:
    """Wait until a monotonic deadline, returning False when interrupted."""
    while True:
        if primary.is_set() or (secondary is not None and secondary.is_set()):
            return False
        remaining = deadline - _CLOCK()
        if remaining <= 0:
            return True
        if sys.platform == "win32":
            if remaining <= 0.02:
                # Windows' timed lock waits round short delays up to a scheduler
                # tick (often 15.6 ms), which otherwise makes small token waits
                # severely under-run the configured byte rate.  Spin only for
                # the short final interval.
                while _CLOCK() < deadline:
                    if primary.is_set() or (secondary is not None and secondary.is_set()):
                        return False
                return True
            # Leave a short final interval for the high-resolution clock so a
            # coarse Windows wait cannot overshoot the configured deadline.
            primary.wait(min(remaining - 0.02, 0.05))
        else:
            wait_for = remaining if secondary is None else min(remaining, 0.05)
            primary.wait(wait_for)


class _TokenBucket:
    """A byte token bucket with virtual-time reservations and zero default burst."""

    def __init__(self, rate: float | None, burst_bytes: float = 0.0) -> None:
        self.rate = rate
        self.capacity = float(burst_bytes)
        self._tokens = self.capacity
        self._updated = _CLOCK()
        self._lock = threading.Lock()
        self.reserved_bytes = 0

    def wait_for(
        self,
        size: int,
        stop_event: threading.Event,
        secondary: threading.Event | None = None,
    ) -> bool:
        if self.rate is None:
            return not stop_event.is_set()
        size = int(size)
        if size <= 0:
            return not stop_event.is_set()
        with self._lock:
            now = _CLOCK()
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now
            if self._tokens >= size:
                self._tokens -= size
                self.reserved_bytes += size
                return not stop_event.is_set()
            delay = (size - self._tokens) / self.rate
            self._tokens = 0.0
            # Reserve the future tokens now so concurrent senders cannot all
            # consume the same credit.  A chunk larger than the burst is allowed
            # and waits for its full byte cost.
            self._updated = now + delay
            self.reserved_bytes += size
        return _interruptible_wait(now + delay, stop_event, secondary)


class _FailureMixin:
    def _init_failures(
        self,
        callback: Callable[[str], None] | None,
        *,
        max_errors: int = 100,
    ) -> None:
        self._error_callback = callback
        self._error_lock = threading.Lock()
        self._errors: list[dict[str, Any]] = []
        self._max_errors = max_errors
        self._last_error: str | None = None
        self._backpressure_events = 0

    def _append_error_locked(self, where: str, message: str) -> None:
        self._last_error = f"{where}: {message}"
        self._errors.append(
            {"at_monotonic": _CLOCK(), "where": where, "error": message}
        )
        if len(self._errors) > self._max_errors:
            del self._errors[: len(self._errors) - self._max_errors]

    def _record_error(self, where: str, exc: BaseException | str) -> None:
        message = str(exc) if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
        with self._error_lock:
            self._append_error_locked(where, message)
        if self._error_callback is not None:
            try:
                self._error_callback(self._last_error)
            except Exception as callback_exc:  # A reporter must not kill a worker.
                with self._error_lock:
                    self._append_error_locked(
                        "error_callback", f"{type(callback_exc).__name__}: {callback_exc}"
                    )

    def _record_backpressure(self, where: str, message: str) -> None:
        with self._error_lock:
            self._backpressure_events += 1
            self._last_error = f"{where}: {message}"

    def _failure_snapshot(self) -> tuple[list[dict[str, Any]], str | None, int]:
        with self._error_lock:
            return list(self._errors), self._last_error, self._backpressure_events

    def raise_if_failed(self) -> None:
        errors, _, _ = self._failure_snapshot()
        if errors:
            first = errors[0]
            raise RuntimeError(
                f"network impairment failure in {first['where']}: {first['error']}"
            )


@dataclass(frozen=True)
class TcpDirectionConfig:
    delay_seconds: float = 0.0
    jitter_seconds: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "delay_seconds", _nonnegative("delay_seconds", self.delay_seconds))
        object.__setattr__(self, "jitter_seconds", _nonnegative("jitter_seconds", self.jitter_seconds))


@dataclass(frozen=True)
class TcpImpairmentConfig:
    client_to_server: TcpDirectionConfig = TcpDirectionConfig()
    server_to_client: TcpDirectionConfig = TcpDirectionConfig()
    bandwidth_bytes_per_second: float | None = None
    bucket_burst_bytes: float = 0.0
    partition_key: str = "default"
    max_queue_size: int = 64
    recv_size: int = 65536
    connect_timeout_seconds: float = 5.0
    seed: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.client_to_server, TcpDirectionConfig):
            raise TypeError("client_to_server must be TcpDirectionConfig")
        if not isinstance(self.server_to_client, TcpDirectionConfig):
            raise TypeError("server_to_client must be TcpDirectionConfig")
        if self.bandwidth_bytes_per_second is not None:
            _positive("bandwidth_bytes_per_second", self.bandwidth_bytes_per_second)
        object.__setattr__(
            self, "bucket_burst_bytes", _nonnegative("bucket_burst_bytes", self.bucket_burst_bytes)
        )
        if not isinstance(self.partition_key, str) or not self.partition_key:
            raise ValueError("partition_key must be a non-empty string")
        object.__setattr__(self, "max_queue_size", _queue_size("max_queue_size", self.max_queue_size))
        object.__setattr__(self, "recv_size", _queue_size("recv_size", self.recv_size))
        object.__setattr__(
            self,
            "connect_timeout_seconds",
            _positive("connect_timeout_seconds", self.connect_timeout_seconds),
        )


@dataclass
class _TcpChunk:
    data: bytes
    due: float


class _TcpConnection:
    def __init__(
        self,
        owner: TcpImpairmentProxy,
        connection_id: int,
        client_socket: socket.socket,
        client_address: tuple[str, int],
    ) -> None:
        self.owner = owner
        self.connection_id = connection_id
        self.client_socket = client_socket
        self.client_address = client_address
        self.remote_socket: socket.socket | None = None
        self.closed = threading.Event()
        self.finished = threading.Event()
        self._threads: list[threading.Thread] = []
        self._threads_lock = threading.Lock()
        self._remaining_threads = 0
        self._finish_lock = threading.Lock()
        self._force_partitioned = False
        self.bucket = _TokenBucket(
            owner.config.bandwidth_bytes_per_second,
            owner.config.bucket_burst_bytes,
        )
        self._rng_lock = threading.Lock()
        self._rng = random.Random(owner.config.seed)

    def _effective_delay(self, direction: TcpDirectionConfig) -> float:
        with self._rng_lock:
            jitter = self._rng.uniform(-direction.jitter_seconds, direction.jitter_seconds)
        return max(0.0, direction.delay_seconds + jitter)

    def _enqueue(self, direction: str, item: _TcpChunk | None) -> bool:
        q = self._queues[direction]
        while not self.closed.is_set() and not self.owner._stop_event.is_set():
            try:
                q.put(item, timeout=0.05)
                return True
            except queue.Full:
                self.owner._increment("queue_dropped_chunks")
                self.owner._record_backpressure(
                    f"tcp connection {self.connection_id} {direction}",
                    "bounded queue full; chunk not forwarded",
                )
        return False

    def _reader(self, direction: str, source: socket.socket) -> None:
        impairment = (
            self.owner.config.client_to_server
            if direction == "client_to_server"
            else self.owner.config.server_to_client
        )
        recv_size = self.owner.config.recv_size
        rate = self.owner.config.bandwidth_bytes_per_second
        if rate is not None:
            # Keep per-chunk token waiting near 50 ms at low rates while
            # retaining ordinary large reads on an unlimited link.
            recv_size = min(recv_size, max(1, int(rate * 0.05)))
        try:
            while not self.closed.is_set() and not self.owner._stop_event.is_set():
                try:
                    data = source.recv(recv_size)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if not self.closed.is_set() and not self.owner._stop_event.is_set():
                        self.owner._record_error(
                            f"tcp connection {self.connection_id} recv {direction}", exc
                        )
                    self.close()
                    return
                if not data:
                    return
                self.owner._increment(f"{direction}_bytes_received", len(data))
                self.owner._increment(f"{direction}_chunks_received")
                due = _CLOCK() + self._effective_delay(impairment)
                if not self._enqueue(direction, _TcpChunk(data, due)):
                    return
        finally:
            # A peer may close while this reader is still trying to enqueue.
            # The sentinel is harmless if the writer has already stopped.
            if not self.closed.is_set():
                self._enqueue(direction, None)

    def _send_all(self, direction: str, destination: socket.socket, data: bytes) -> bool:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            if self.closed.is_set() or self.owner._stop_event.is_set():
                return False
            try:
                sent = destination.send(view[offset:])
            except socket.timeout:
                continue
            except OSError as exc:
                if not self.closed.is_set() and not self.owner._stop_event.is_set():
                    self.owner._record_error(
                        f"tcp connection {self.connection_id} send {direction}", exc
                    )
                return False
            if sent <= 0:
                self.owner._record_error(
                    f"tcp connection {self.connection_id} send {direction}",
                    "socket send returned zero bytes",
                )
                return False
            offset += sent
        return True

    def _writer(self, direction: str, destination: socket.socket) -> None:
        graceful = False
        try:
            while not self.closed.is_set() and not self.owner._stop_event.is_set():
                try:
                    item = self._queues[direction].get(timeout=0.05)
                except queue.Empty:
                    continue
                if item is None:
                    graceful = True
                    break
                if self.owner._connection_blocked(self.connection_id):
                    self.owner._increment("partition_dropped_chunks")
                    break
                if not _interruptible_wait(item.due, self.closed):
                    break
                if self.owner._connection_blocked(self.connection_id):
                    self.owner._increment("partition_dropped_chunks")
                    break
                if not self.bucket.wait_for(len(item.data), self.closed):
                    break
                if self.owner._connection_blocked(self.connection_id):
                    self.owner._increment("partition_dropped_chunks")
                    break
                if not self._send_all(direction, destination, item.data):
                    break
                self.owner._increment(f"{direction}_bytes_forwarded", len(item.data))
                self.owner._increment(f"{direction}_chunks_forwarded")
        finally:
            if graceful and not self.closed.is_set():
                try:
                    destination.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            else:
                self.close()

    def _thread_entry(self, name: str, target: Callable[[], None]) -> None:
        try:
            target()
        except Exception as exc:
            self.owner._record_error(
                f"tcp connection {self.connection_id} {name}", exc
            )
            self.close()
        finally:
            with self._finish_lock:
                self._remaining_threads -= 1
                if self._remaining_threads == 0:
                    self.finished.set()

    def start(self) -> None:
        self.client_socket.settimeout(0.2)
        remote = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        remote.settimeout(self.owner.config.connect_timeout_seconds)
        self.remote_socket = remote
        try:
            remote.connect(self.owner.target_address)
            remote.settimeout(0.2)
        except OSError:
            _close_socket(remote, stream=True)
            self.remote_socket = None
            self.finished.set()
            raise
        self._queues = {
            "client_to_server": queue.Queue(maxsize=self.owner.config.max_queue_size),
            "server_to_client": queue.Queue(maxsize=self.owner.config.max_queue_size),
        }
        jobs = (
            ("c2s-reader", lambda: self._reader("client_to_server", self.client_socket)),
            ("s2c-reader", lambda: self._reader("server_to_client", remote)),
            ("c2s-writer", lambda: self._writer("client_to_server", remote)),
            ("s2c-writer", lambda: self._writer("server_to_client", self.client_socket)),
        )
        with self._threads_lock:
            self._remaining_threads = len(jobs)
            for suffix, target in jobs:
                thread = threading.Thread(
                    target=self._thread_entry,
                    args=(suffix, target),
                    name=f"of-tcp-{self.owner._instance_id}-{self.connection_id}-{suffix}",
                )
                self._threads.append(thread)
            for thread in self._threads:
                thread.start()

    def close(self) -> None:
        if self.closed.is_set():
            return
        self.closed.set()
        _close_socket(self.client_socket, stream=True)
        _close_socket(self.remote_socket, stream=True)
        for q in getattr(self, "_queues", {}).values():
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def join(self, timeout: float) -> bool:
        deadline = _CLOCK() + max(0.0, timeout)
        with self._threads_lock:
            threads = list(self._threads)
        for thread in threads:
            if thread is threading.current_thread():
                continue
            remaining = deadline - _CLOCK()
            if remaining <= 0:
                break
            thread.join(remaining)
        return all(not thread.is_alive() for thread in threads)


class TcpImpairmentProxy(_FailureMixin):
    """Lossless, ordered, bidirectional TCP byte-stream proxy.

    ``bandwidth_bytes_per_second`` is shared by both directions of each
    connection.  ``set_partition`` closes matching existing connections and
    rejects new streams until resumed; it does not emulate TCP packet loss.
    """

    def __init__(
        self,
        target_address: tuple[str, int],
        *,
        listen_address: tuple[str, int] = ("127.0.0.1", 0),
        config: TcpImpairmentConfig | None = None,
        error_callback: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.target_address = _address(target_address, "target_address")
        self._requested_listen_address = _address(listen_address, "listen_address")
        self.config = config if config is not None else TcpImpairmentConfig()
        if not isinstance(self.config, TcpImpairmentConfig):
            raise TypeError("config must be TcpImpairmentConfig")
        self._init_failures(error_callback)
        self._instance_id = id(self)
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._listener: socket.socket | None = None
        self._listen_address: tuple[str, int] | None = None
        self._accept_thread: threading.Thread | None = None
        self._connections: dict[int, _TcpConnection] = {}
        self._next_connection_id = 1
        self._blocked_keys: set[str] = set()
        self._started = False
        self._stopped = False
        self._cleanup_ok = True
        self._counters = {
            "connections_accepted": 0,
            "connections_connected": 0,
            "partition_blocked_connections": 0,
            "partition_closed_connections": 0,
            "partition_dropped_chunks": 0,
            "queue_dropped_chunks": 0,
            "connect_errors": 0,
        }
        for direction in ("client_to_server", "server_to_client"):
            self._counters[f"{direction}_bytes_received"] = 0
            self._counters[f"{direction}_bytes_forwarded"] = 0
            self._counters[f"{direction}_chunks_received"] = 0
            self._counters[f"{direction}_chunks_forwarded"] = 0

    @property
    def listen_address(self) -> tuple[str, int]:
        with self._lock:
            if self._listen_address is None:
                raise RuntimeError("proxy has not been started")
            return self._listen_address

    @property
    def stopped(self) -> bool:
        return self._stopped

    def start(self) -> TcpImpairmentProxy:
        with self._lock:
            if self._started:
                return self
            if self._stopped:
                raise RuntimeError("a stopped proxy cannot be restarted")
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(self._requested_listen_address)
                listener.listen(128)
                listener.settimeout(0.2)
            except OSError:
                _close_socket(listener, stream=True)
                raise
            self._listener = listener
            self._listen_address = listener.getsockname()
            self._started = True
            thread = threading.Thread(
                target=self._accept_loop,
                name=f"of-tcp-{self._instance_id}-accept",
            )
            self._accept_thread = thread
            thread.start()
        return self

    def __enter__(self) -> TcpImpairmentProxy:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _increment(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[name] += amount

    def _connection_blocked(self, connection_id: int) -> bool:
        with self._lock:
            connection = self._connections.get(connection_id)
            return bool(
                self._stop_event.is_set()
                or self.config.partition_key in self._blocked_keys
                or (connection is not None and connection._force_partitioned)
            )

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                client, address = self._listener.accept()
            except socket.timeout:
                self._reap_finished()
                continue
            except OSError as exc:
                if not self._stop_event.is_set():
                    self._record_error("tcp accept", exc)
                break
            with self._lock:
                if self._stop_event.is_set():
                    _close_socket(client, stream=True)
                    break
                connection_id = self._next_connection_id
                self._next_connection_id += 1
                connection = _TcpConnection(self, connection_id, client, address)
                self._connections[connection_id] = connection
                self._counters["connections_accepted"] += 1
                blocked = (
                    self.config.partition_key in self._blocked_keys
                    or connection._force_partitioned
                )
            if blocked:
                self._increment("partition_blocked_connections")
                connection.close()
                with self._lock:
                    self._connections.pop(connection_id, None)
                continue
            try:
                connection.start()
                self._increment("connections_connected")
            except Exception as exc:
                self._increment("connect_errors")
                self._record_error(f"tcp connection {connection_id} connect", exc)
                connection.close()
                with self._lock:
                    self._connections.pop(connection_id, None)
            self._reap_finished()

    def _reap_finished(self) -> None:
        with self._lock:
            finished = [
                connection_id
                for connection_id, connection in self._connections.items()
                if connection.finished.is_set()
            ]
            for connection_id in finished:
                self._connections.pop(connection_id, None)

    def connection_ids(self) -> list[int]:
        with self._lock:
            return sorted(self._connections)

    def set_partition(
        self,
        enabled: bool,
        *,
        partition_key: str | None = None,
        connection_id: int | None = None,
    ) -> None:
        """Partition a named group or one connection; close matching live streams."""
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be bool")
        key = self.config.partition_key if partition_key is None else partition_key
        if key != self.config.partition_key:
            raise ValueError(f"unknown partition_key {key!r}")
        closing: list[_TcpConnection] = []
        with self._lock:
            if connection_id is None:
                if enabled:
                    self._blocked_keys.add(key)
                else:
                    self._blocked_keys.discard(key)
                closing = [
                    connection
                    for connection in self._connections.values()
                    if connection._force_partitioned is False
                ] if enabled else []
            else:
                connection = self._connections.get(connection_id)
                if connection is None:
                    raise KeyError(f"unknown connection_id {connection_id}")
                connection._force_partitioned = enabled
                closing = [connection] if enabled else []
            self._counters["partition_closed_connections"] += len(closing)
        for connection in closing:
            connection.close()

    def stop(self, timeout: float = 5.0) -> None:
        timeout = _nonnegative("timeout", timeout)
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_event.set()
            listener = self._listener
            connections = list(self._connections.values())
            self._connections.clear()
        _close_socket(listener, stream=True)
        for connection in connections:
            connection.close()
        deadline = _CLOCK() + timeout
        accept_thread = self._accept_thread
        if accept_thread is not None and accept_thread is not threading.current_thread():
            accept_thread.join(max(0.0, deadline - _CLOCK()))
            if accept_thread.is_alive():
                self._cleanup_ok = False
                self._record_error("tcp stop", "accept thread did not stop before timeout")
        for connection in connections:
            if not connection.join(max(0.0, deadline - _CLOCK())):
                self._cleanup_ok = False
                self._record_error(
                    "tcp stop", f"connection {connection.connection_id} threads did not stop"
                )

    def stats(self) -> dict[str, Any]:
        errors, last_error, backpressure = self._failure_snapshot()
        with self._lock:
            counters = dict(self._counters)
            active = len(self._connections)
            partitioned = sorted(self._blocked_keys)
            per_connection = sorted(
                connection.connection_id
                for connection in self._connections.values()
                if connection._force_partitioned
            )
            listening = self._listener is not None and not self._stopped
        return {
            "protocol": "tcp",
            "scope_notice": SCOPE_NOTICE,
            "config": asdict(self.config),
            "counters": counters,
            "active_connections": active,
            "partitioned_keys": partitioned,
            "partitioned_connection_ids": per_connection,
            "listening": listening,
            "stopped": self._stopped,
            "cleanup_ok": self._cleanup_ok,
            "backpressure_events": backpressure,
            "last_error": last_error,
            "errors": errors,
        }

    def get_stats(self) -> dict[str, Any]:
        return self.stats()


@dataclass(frozen=True)
class UdpImpairmentConfig:
    delay_seconds: float = 0.0
    jitter_seconds: float = 0.0
    loss_rate: float = 0.0
    reorder_rate: float = 0.0
    reorder_window_seconds: float = 0.01
    bandwidth_bytes_per_second: float | None = None
    bucket_burst_bytes: float = 0.0
    seed: int | None = None
    partition_key: str = "default"
    max_queue_size: int = 256
    max_pending_datagrams: int = 256
    max_flows: int = 256
    idle_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "delay_seconds", _nonnegative("delay_seconds", self.delay_seconds))
        object.__setattr__(self, "jitter_seconds", _nonnegative("jitter_seconds", self.jitter_seconds))
        object.__setattr__(self, "loss_rate", _probability("loss_rate", self.loss_rate))
        object.__setattr__(self, "reorder_rate", _probability("reorder_rate", self.reorder_rate))
        object.__setattr__(
            self,
            "reorder_window_seconds",
            _nonnegative("reorder_window_seconds", self.reorder_window_seconds),
        )
        if self.bandwidth_bytes_per_second is not None:
            _positive("bandwidth_bytes_per_second", self.bandwidth_bytes_per_second)
        object.__setattr__(
            self, "bucket_burst_bytes", _nonnegative("bucket_burst_bytes", self.bucket_burst_bytes)
        )
        if not isinstance(self.partition_key, str) or not self.partition_key:
            raise ValueError("partition_key must be a non-empty string")
        for name in ("max_queue_size", "max_pending_datagrams", "max_flows"):
            object.__setattr__(self, name, _queue_size(name, getattr(self, name)))
        object.__setattr__(
            self, "idle_timeout_seconds", _positive("idle_timeout_seconds", self.idle_timeout_seconds)
        )


@dataclass
class _UdpDatagram:
    flow: _UdpFlow
    direction: str
    data: bytes
    due: float
    sequence: int


class _UdpFlow:
    def __init__(
        self,
        owner: UdpImpairmentRelay,
        flow_id: int,
        client_address: tuple[str, int],
        remote_socket: socket.socket,
    ) -> None:
        self.owner = owner
        self.flow_id = flow_id
        self.client_address = client_address
        self.remote_socket = remote_socket
        self.closed = threading.Event()
        self.finished = threading.Event()
        self.last_activity = _CLOCK()
        self.bucket = _TokenBucket(
            owner.config.bandwidth_bytes_per_second,
            owner.config.bucket_burst_bytes,
        )
        self.thread = threading.Thread(
            target=self._backend_loop,
            name=f"of-udp-{owner._instance_id}-flow-{flow_id}-backend",
        )

    def touch(self) -> None:
        self.last_activity = _CLOCK()

    def close(self) -> None:
        if self.closed.is_set():
            return
        self.closed.set()
        _close_socket(self.remote_socket, stream=False)

    def _backend_loop(self) -> None:
        self.remote_socket.settimeout(0.2)
        try:
            while not self.closed.is_set() and not self.owner._stop_event.is_set():
                try:
                    data, _ = self.remote_socket.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if not self.closed.is_set() and not self.owner._stop_event.is_set():
                        self.owner._record_error(f"udp flow {self.flow_id} backend recv", exc)
                    self.close()
                    return
                self.owner._increment("datagrams_received")
                self.owner._increment("bytes_received", len(data))
                self.touch()
                self.owner._schedule("server_to_client", data, self)
        except Exception as exc:
            self.owner._record_error(f"udp flow {self.flow_id} backend worker", exc)
            self.close()
        finally:
            self.finished.set()


class _UdpScheduler:
    """One ordered-by-deadline worker with bounded ingress and pending storage."""

    def __init__(self, owner: UdpImpairmentRelay, direction: str) -> None:
        self.owner = owner
        self.direction = direction
        self.ingress: queue.Queue[_UdpDatagram] = queue.Queue(
            maxsize=owner.config.max_queue_size
        )
        self.pending: list[tuple[float, int, _UdpDatagram]] = []
        self.condition = threading.Condition()
        self.sequence = 0
        self.thread = threading.Thread(
            target=self._run,
            name=f"of-udp-{owner._instance_id}-{direction}-scheduler",
        )

    def start(self) -> None:
        self.thread.start()

    def submit(self, item: _UdpDatagram) -> bool:
        while not self.owner._stop_event.is_set():
            try:
                self.ingress.put(item, timeout=0.05)
                with self.condition:
                    self.condition.notify_all()
                return True
            except queue.Full:
                self.owner._drop("queue_full")
                self.owner._record_backpressure(
                    f"udp {self.direction} scheduler",
                    "bounded ingress queue full; datagram dropped",
                )
        return False

    def _drain_ingress_locked(self) -> None:
        capacity = self.owner.config.max_pending_datagrams - len(self.pending)
        while capacity > 0:
            try:
                item = self.ingress.get_nowait()
            except queue.Empty:
                break
            heapq.heappush(self.pending, (item.due, item.sequence, item))
            capacity -= 1

    def _run(self) -> None:
        try:
            while not self.owner._stop_event.is_set():
                with self.condition:
                    self._drain_ingress_locked()
                    if not self.pending:
                        self.condition.wait(0.1)
                        continue
                    due = self.pending[0][0]
                    remaining = due - _CLOCK()
                    if remaining > 0:
                        self.condition.wait(min(remaining, 0.1))
                        continue
                    _, _, item = heapq.heappop(self.pending)
                self.owner._forward(item)
        except Exception as exc:
            self.owner._record_error(f"udp {self.direction} scheduler", exc)
        finally:
            with self.condition:
                remaining = list(self.pending)
                self.pending.clear()
            while True:
                try:
                    remaining.append(self.ingress.get_nowait())
                except queue.Empty:
                    break
            for _, _, item in remaining:
                self.owner._drop("shutdown")

    def discard_flows(self, flow_ids: set[int], reason: str) -> int:
        discarded: list[_UdpDatagram] = []
        with self.condition:
            kept = []
            for entry in self.pending:
                if entry[2].flow.flow_id in flow_ids:
                    discarded.append(entry[2])
                else:
                    kept.append(entry)
            self.pending = kept
            heapq.heapify(self.pending)
            # Ingress items are deliberately left in place.  _forward checks
            # the partition/closed-flow state before any socket send, so they
            # cannot leak through a partition and no concurrent requeue is
            # needed here.
            self.condition.notify_all()
        for item in discarded:
            self.owner._drop(reason)
        return len(discarded)

    def join(self, timeout: float) -> bool:
        self.thread.join(max(0.0, timeout))
        return not self.thread.is_alive()


class UdpImpairmentRelay(_FailureMixin):
    """Real UDP relay with per-client backend sockets and deterministic seeding.

    Delay, jitter, loss, and reordering apply independently to each direction.
    Reorder adds 0..``reorder_window_seconds`` to the selected datagram's
    normal delay.  Bandwidth is shared by both directions of each client flow.
    """

    def __init__(
        self,
        target_address: tuple[str, int],
        *,
        listen_address: tuple[str, int] = ("127.0.0.1", 0),
        config: UdpImpairmentConfig | None = None,
        error_callback: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.target_address = _address(target_address, "target_address")
        self._requested_listen_address = _address(listen_address, "listen_address")
        self.config = config if config is not None else UdpImpairmentConfig()
        if not isinstance(self.config, UdpImpairmentConfig):
            raise TypeError("config must be UdpImpairmentConfig")
        self._init_failures(error_callback)
        self._instance_id = id(self)
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._client_socket: socket.socket | None = None
        self._listen_address: tuple[str, int] | None = None
        self._flows: dict[tuple[str, int], _UdpFlow] = {}
        self._all_flows: set[_UdpFlow] = set()
        self._next_flow_id = 1
        self._blocked_keys: set[str] = set()
        self._partitioned_clients: set[tuple[str, int]] = set()
        self._threads: list[threading.Thread] = []
        self._schedulers: list[_UdpScheduler] = []
        self._rng_lock = threading.Lock()
        self._rngs = {
            "client_to_server": random.Random(self.config.seed),
            "server_to_client": random.Random(self.config.seed),
        }
        self._started = False
        self._stopped = False
        self._cleanup_ok = True
        self._counters = {
            "datagrams_received": 0,
            "datagrams_forwarded": 0,
            "datagrams_dropped": 0,
            "bytes_received": 0,
            "bytes_forwarded": 0,
            "configured_loss_dropped": 0,
            "partition_dropped": 0,
            "queue_full_dropped": 0,
            "closed_flow_dropped": 0,
            "shutdown_dropped": 0,
            "flow_limit_dropped": 0,
            "reorder_delay_applied": 0,
            "partition_closed_flows": 0,
            "flows_created": 0,
            "idle_flows_closed": 0,
            "send_errors": 0,
        }

    @property
    def listen_address(self) -> tuple[str, int]:
        with self._lock:
            if self._listen_address is None:
                raise RuntimeError("relay has not been started")
            return self._listen_address

    @property
    def stopped(self) -> bool:
        return self._stopped

    def start(self) -> UdpImpairmentRelay:
        with self._lock:
            if self._started:
                return self
            if self._stopped:
                raise RuntimeError("a stopped relay cannot be restarted")
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.bind(self._requested_listen_address)
                sock.settimeout(0.2)
            except OSError:
                _close_socket(sock, stream=False)
                raise
            self._client_socket = sock
            self._listen_address = sock.getsockname()
            self._schedulers = [
                _UdpScheduler(self, "client_to_server"),
                _UdpScheduler(self, "server_to_client"),
            ]
            receiver = threading.Thread(
                target=self._client_thread_entry,
                name=f"of-udp-{self._instance_id}-client-receiver",
            )
            self._threads = [receiver]
            self._started = True
            try:
                for scheduler in self._schedulers:
                    scheduler.start()
                receiver.start()
            except Exception:
                self._stop_event.set()
                _close_socket(sock, stream=False)
                raise
        return self

    def __enter__(self) -> UdpImpairmentRelay:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _increment(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[name] += amount

    def _drop(self, reason: str) -> None:
        with self._lock:
            self._counters["datagrams_dropped"] += 1
            self._counters[f"{reason}_dropped"] += 1

    def _client_blocked(self, client_address: tuple[str, int]) -> bool:
        with self._lock:
            return bool(
                self._stop_event.is_set()
                or self.config.partition_key in self._blocked_keys
                or client_address in self._partitioned_clients
            )

    def _flow_blocked(self, flow: _UdpFlow) -> bool:
        return self._client_blocked(flow.client_address) or flow.closed.is_set()

    def _new_flow(self, client_address: tuple[str, int]) -> _UdpFlow | None:
        with self._lock:
            if self._stop_event.is_set() or self._client_blocked(client_address):
                return None
            existing = self._flows.get(client_address)
            if existing is not None and not existing.closed.is_set():
                return existing
            if len(self._flows) >= self.config.max_flows:
                self._counters["flow_limit_dropped"] += 1
                self._counters["datagrams_dropped"] += 1
                self._record_backpressure("udp flow table", "maximum flow count reached")
                return None
            remote = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                remote.bind(("0.0.0.0", 0))
                remote.connect(self.target_address)
                remote.settimeout(0.2)
            except OSError as exc:
                _close_socket(remote, stream=False)
                self._record_error("udp backend socket create", exc)
                with self._lock:
                    self._counters["datagrams_dropped"] += 1
                    self._counters["closed_flow_dropped"] += 1
                return None
            flow = _UdpFlow(self, self._next_flow_id, client_address, remote)
            self._next_flow_id += 1
            self._flows[client_address] = flow
            self._all_flows.add(flow)
            self._counters["flows_created"] += 1
            flow.thread.start()
            return flow

    def _client_thread_entry(self) -> None:
        try:
            self._client_loop()
        except Exception as exc:
            self._record_error("udp client receiver", exc)

    def _client_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                self._all_flows = {
                    flow for flow in self._all_flows if not flow.finished.is_set()
                }
            try:
                data, client_address = self._client_socket.recvfrom(65535)
            except socket.timeout:
                self._reap_idle_flows()
                continue
            except OSError as exc:
                if not self._stop_event.is_set():
                    self._record_error("udp client recv", exc)
                return
            self._increment("datagrams_received")
            self._increment("bytes_received", len(data))
            if self._client_blocked(client_address):
                self._drop("partition")
                continue
            flow = self._new_flow(client_address)
            if flow is None:
                # _new_flow records flow-limit/socket failures explicitly.
                if self._client_blocked(client_address):
                    self._drop("partition")
                continue
            flow.touch()
            self._schedule("client_to_server", data, flow)

    def _reap_idle_flows(self) -> None:
        now = _CLOCK()
        closing: list[_UdpFlow] = []
        with self._lock:
            self._all_flows = {
                flow for flow in self._all_flows if not flow.finished.is_set()
            }
            for address, flow in list(self._flows.items()):
                if now - flow.last_activity >= self.config.idle_timeout_seconds:
                    self._flows.pop(address, None)
                    self._counters["idle_flows_closed"] += 1
                    closing.append(flow)
        ids = {flow.flow_id for flow in closing}
        for flow in closing:
            flow.close()
        if ids:
            for scheduler in self._schedulers:
                scheduler.discard_flows(ids, "closed_flow")

    def _schedule(self, direction: str, data: bytes, flow: _UdpFlow) -> None:
        with self._rng_lock:
            rng = self._rngs[direction]
            if rng.random() < self.config.loss_rate:
                self._drop("configured_loss")
                return
            delay = self.config.delay_seconds + rng.uniform(
                -self.config.jitter_seconds, self.config.jitter_seconds
            )
            if rng.random() < self.config.reorder_rate:
                delay += rng.uniform(0.0, self.config.reorder_window_seconds)
                self._increment("reorder_delay_applied")
        scheduler = (
            self._schedulers[0] if direction == "client_to_server" else self._schedulers[1]
        )
        with scheduler.condition:
            scheduler.sequence += 1
            sequence = scheduler.sequence
        item = _UdpDatagram(
            flow=flow,
            direction=direction,
            data=data,
            due=_CLOCK() + max(0.0, delay),
            sequence=sequence,
        )
        scheduler.submit(item)

    def _forward(self, item: _UdpDatagram) -> None:
        if self._stop_event.is_set():
            self._drop("shutdown")
            return
        if self._client_blocked(item.flow.client_address):
            self._drop("partition")
            return
        if item.flow.closed.is_set():
            self._drop("closed_flow")
            return
        if not _interruptible_wait(item.due, self._stop_event, item.flow.closed):
            if self._stop_event.is_set():
                self._drop("shutdown")
            elif self._client_blocked(item.flow.client_address):
                self._drop("partition")
            else:
                self._drop("closed_flow")
            return
        if self._client_blocked(item.flow.client_address):
            self._drop("partition")
            return
        if item.flow.closed.is_set():
            self._drop("closed_flow")
            return
        if not item.flow.bucket.wait_for(len(item.data), self._stop_event, item.flow.closed):
            if self._stop_event.is_set():
                self._drop("shutdown")
            elif self._client_blocked(item.flow.client_address):
                self._drop("partition")
            else:
                self._drop("closed_flow")
            return
        if self._client_blocked(item.flow.client_address):
            self._drop("partition")
            return
        try:
            if item.direction == "client_to_server":
                sent = item.flow.remote_socket.send(item.data)
            else:
                sent = self._client_socket.sendto(item.data, item.flow.client_address)
        except OSError as exc:
            if not self._stop_event.is_set() and not item.flow.closed.is_set():
                self._increment("send_errors")
                self._record_error(f"udp send {item.direction}", exc)
            self._drop("closed_flow")
            return
        if sent != len(item.data):
            self._increment("send_errors")
            self._record_error(
                f"udp send {item.direction}",
                f"short UDP send: {sent} of {len(item.data)} bytes",
            )
            self._drop("closed_flow")
            return
        item.flow.touch()
        self._increment("datagrams_forwarded")
        self._increment("bytes_forwarded", len(item.data))

    def flow_ids(self) -> list[int]:
        with self._lock:
            return sorted(flow.flow_id for flow in self._flows.values())

    def set_partition(
        self,
        enabled: bool,
        *,
        partition_key: str | None = None,
        client_address: tuple[str, int] | None = None,
    ) -> None:
        """Drop a partition's datagrams and close its existing UDP flows."""
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be bool")
        key = self.config.partition_key if partition_key is None else partition_key
        if key != self.config.partition_key:
            raise ValueError(f"unknown partition_key {key!r}")
        address = _address(client_address, "client_address") if client_address is not None else None
        closing: list[_UdpFlow] = []
        with self._lock:
            if address is None:
                if enabled:
                    self._blocked_keys.add(key)
                else:
                    self._blocked_keys.discard(key)
                closing = list(self._flows.values()) if enabled else []
            elif enabled:
                self._partitioned_clients.add(address)
                flow = self._flows.get(address)
                closing = [flow] if flow is not None else []
            else:
                self._partitioned_clients.discard(address)
            for flow in closing:
                self._flows.pop(flow.client_address, None)
            self._counters["partition_closed_flows"] += len(closing)
        ids = {flow.flow_id for flow in closing}
        for flow in closing:
            flow.close()
        if ids:
            for scheduler in self._schedulers:
                scheduler.discard_flows(ids, "partition")

    def stop(self, timeout: float = 5.0) -> None:
        timeout = _nonnegative("timeout", timeout)
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_event.set()
            sock = self._client_socket
            flows = list(self._all_flows)
            self._flows.clear()
            self._all_flows.clear()
            threads = list(self._threads)
            schedulers = list(self._schedulers)
        _close_socket(sock, stream=False)
        for flow in flows:
            flow.close()
        for scheduler in schedulers:
            with scheduler.condition:
                scheduler.condition.notify_all()
        deadline = _CLOCK() + timeout
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - _CLOCK()))
                if thread.is_alive():
                    self._cleanup_ok = False
                    self._record_error("udp stop", f"{thread.name} did not stop")
        for scheduler in schedulers:
            if not scheduler.join(max(0.0, deadline - _CLOCK())):
                self._cleanup_ok = False
                self._record_error("udp stop", f"{scheduler.thread.name} did not stop")
        for flow in flows:
            if flow.thread is not threading.current_thread():
                flow.thread.join(max(0.0, deadline - _CLOCK()))
                if flow.thread.is_alive():
                    self._cleanup_ok = False
                    self._record_error("udp stop", f"flow {flow.flow_id} did not stop")

    def stats(self) -> dict[str, Any]:
        errors, last_error, backpressure = self._failure_snapshot()
        with self._lock:
            counters = dict(self._counters)
            active_flows = len(self._flows)
            partitioned_keys = sorted(self._blocked_keys)
            partitioned_clients = sorted(self._partitioned_clients)
            listening = self._client_socket is not None and not self._stopped
        return {
            "protocol": "udp",
            "scope_notice": SCOPE_NOTICE,
            "config": asdict(self.config),
            "counters": counters,
            "active_flows": active_flows,
            "partitioned_keys": partitioned_keys,
            "partitioned_clients": [list(address) for address in partitioned_clients],
            "listening": listening,
            "stopped": self._stopped,
            "cleanup_ok": self._cleanup_ok,
            "backpressure_events": backpressure,
            "last_error": last_error,
            "errors": errors,
        }

    def get_stats(self) -> dict[str, Any]:
        return self.stats()
