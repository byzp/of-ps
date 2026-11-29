"""Real-loopback acceptance tests for tools.network_impairment.

No mocked business link is used: every assertion crosses actual TCP or UDP
sockets bound to 127.0.0.1.  These are single-host functional checks, not
public-network or capacity evidence.
"""

from __future__ import annotations

import socket
import struct
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.network_impairment import (  # noqa: E402
    SCOPE_NOTICE,
    TcpDirectionConfig,
    TcpImpairmentConfig,
    TcpImpairmentProxy,
    UdpImpairmentConfig,
    UdpImpairmentRelay,
)


def _recv_exact(
    sock: socket.socket, size: int, *, ignore_timeout: bool = False
) -> bytes:
    result = bytearray()
    while len(result) < size:
        try:
            chunk = sock.recv(size - len(result))
        except socket.timeout:
            if ignore_timeout:
                continue
            raise
        if not chunk:
            raise ConnectionError("TCP peer closed before the expected byte count")
        result.extend(chunk)
    return bytes(result)


def _frame(payload: bytes) -> bytes:
    return struct.pack("!I", len(payload)) + payload


def _recv_payload(client: socket.socket, expected: bytes) -> None:
    size = struct.unpack("!I", _recv_exact(client, 4))[0]
    assert size == len(expected)
    assert _recv_exact(client, size) == expected


def _reserve_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LoopbackTcpServer:
    def __init__(self, *, raw_bytes: int | None = None) -> None:
        self.raw_bytes = raw_bytes
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.listener.settimeout(0.1)
        self.address = self.listener.getsockname()
        self.stop_event = threading.Event()
        self.received: list[bytes] = []
        self.received_at: list[float] = []
        self.raw_received = bytearray()
        self.raw_done = threading.Event()
        self._clients: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self.thread = threading.Thread(target=self._accept_loop, name="loopback-tcp-server")
        self.thread.start()

    def _accept_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            client.settimeout(0.2)
            with self._lock:
                self._clients.add(client)
            thread = threading.Thread(
                target=self._serve, args=(client,), name="loopback-tcp-client"
            )
            self._threads.append(thread)
            thread.start()

    def _serve(self, client: socket.socket) -> None:
        try:
            if self.raw_bytes is not None:
                while len(self.raw_received) < self.raw_bytes and not self.stop_event.is_set():
                    try:
                        data = client.recv(min(65536, self.raw_bytes - len(self.raw_received)))
                    except socket.timeout:
                        continue
                    if not data:
                        return
                    self.raw_received.extend(data)
                if len(self.raw_received) == self.raw_bytes:
                    self.raw_done.set()
                return
            while not self.stop_event.is_set():
                try:
                    header = _recv_exact(client, 4, ignore_timeout=True)
                except socket.timeout:
                    continue
                size = struct.unpack("!I", header)[0]
                payload = _recv_exact(client, size, ignore_timeout=True)
                with self._lock:
                    self.received.append(payload)
                    self.received_at.append(time.monotonic())
                client.sendall(_frame(payload))
        except (OSError, ConnectionError):
            return
        finally:
            with self._lock:
                self._clients.discard(client)
            try:
                client.close()
            except OSError:
                pass

    def wait_raw(self, timeout: float = 5.0) -> None:
        if not self.raw_done.wait(timeout):
            raise AssertionError("timed out waiting for raw TCP bytes")

    def stop(self) -> None:
        self.stop_event.set()
        try:
            self.listener.close()
        except OSError:
            pass
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        self.thread.join(2)
        for thread in self._threads:
            thread.join(2)


class LoopbackUdpServer:
    def __init__(self, *, echo: bool) -> None:
        self.echo = echo
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.settimeout(0.1)
        self.address = self.socket.getsockname()
        self.stop_event = threading.Event()
        self.received: list[bytes] = []
        self.received_at: list[float] = []
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name="loopback-udp-server")
        self.thread.start()

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                data, address = self.socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                self.received.append(data)
                self.received_at.append(time.monotonic())
            if self.echo:
                try:
                    self.socket.sendto(data, address)
                except OSError:
                    return

    def snapshot(self) -> list[bytes]:
        with self._lock:
            return list(self.received)

    def stop(self) -> None:
        self.stop_event.set()
        try:
            self.socket.close()
        except OSError:
            pass
        self.thread.join(2)


@contextmanager
def _tcp_proxy(server: LoopbackTcpServer, config: TcpImpairmentConfig):
    proxy = TcpImpairmentProxy(server.address, config=config).start()
    try:
        yield proxy
    finally:
        proxy.stop()
        server.stop()


@contextmanager
def _udp_relay(server: LoopbackUdpServer, config: UdpImpairmentConfig):
    relay = UdpImpairmentRelay(server.address, config=config).start()
    try:
        yield relay
    finally:
        relay.stop()
        server.stop()


def _connect(proxy: TcpImpairmentProxy, timeout: float = 3.0) -> socket.socket:
    client = socket.create_connection(proxy.listen_address, timeout=timeout)
    client.settimeout(timeout)
    return client


def _echo_exchange(proxy: TcpImpairmentProxy, frames: list[bytes]) -> list[bytes]:
    client = _connect(proxy)
    failures: list[BaseException] = []

    def send() -> None:
        try:
            for payload in frames:
                client.sendall(_frame(payload))
        except BaseException as exc:
            failures.append(exc)

    sender = threading.Thread(target=send, name="tcp-test-sender")
    sender.start()
    echoed = []
    try:
        for _ in frames:
            size = struct.unpack("!I", _recv_exact(client, 4))[0]
            echoed.append(_recv_exact(client, size))
    finally:
        sender.join(5)
        client.close()
    if failures:
        raise failures[0]
    return echoed


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true before timeout")


def _assert_closed(client: socket.socket) -> None:
    try:
        data = client.recv(1)
    except (ConnectionError, OSError):
        return
    assert data == b""


def test_tcp_bytes_are_lossless_ordered_bidirectional_and_scope_is_explicit():
    server = LoopbackTcpServer()
    frames = [
        struct.pack("!I", index) + bytes((index + offset) % 256 for offset in range(2048))
        for index in range(64)
    ]
    with _tcp_proxy(
        server,
        TcpImpairmentConfig(
            client_to_server=TcpDirectionConfig(delay_seconds=0.002, jitter_seconds=0.001),
            server_to_client=TcpDirectionConfig(delay_seconds=0.003, jitter_seconds=0.001),
            max_queue_size=4,
            seed=17,
        ),
    ) as proxy:
        assert _echo_exchange(proxy, frames) == frames
        stats = proxy.stats()
        assert stats["scope_notice"] == SCOPE_NOTICE
        assert "单机功能证据" in SCOPE_NOTICE
        assert "不代表公网/容量" in SCOPE_NOTICE
        assert "TCP包级丢包需外部后端" in SCOPE_NOTICE
        assert stats["counters"]["client_to_server_bytes_forwarded"] == sum(
            len(_frame(frame)) for frame in frames
        )
        assert stats["counters"]["server_to_client_bytes_forwarded"] == sum(
            len(_frame(frame)) for frame in frames
        )
        assert stats["backpressure_events"] == 0
        assert stats["errors"] == []
        proxy.raise_if_failed()


def test_tcp_fixed_delay_is_one_way_or_bidirectional():
    one_way_server = LoopbackTcpServer()
    with _tcp_proxy(
        one_way_server,
        TcpImpairmentConfig(client_to_server=TcpDirectionConfig(delay_seconds=0.1)),
    ) as proxy:
        client = _connect(proxy)
        try:
            sent_at = time.monotonic()
            client.sendall(_frame(b"delay"))
            _recv_payload(client, b"delay")
            returned_at = time.monotonic()
        finally:
            client.close()
        request_delay = one_way_server.received_at[0] - sent_at
        assert request_delay >= 0.08
        # There is no configured reverse delay; allow ordinary loopback scheduling.
        assert returned_at - one_way_server.received_at[0] < 0.08

    both_server = LoopbackTcpServer()
    with _tcp_proxy(
        both_server,
        TcpImpairmentConfig(
            client_to_server=TcpDirectionConfig(delay_seconds=0.07),
            server_to_client=TcpDirectionConfig(delay_seconds=0.11),
        ),
    ) as proxy:
        client = _connect(proxy)
        try:
            sent_at = time.monotonic()
            client.sendall(_frame(b"both"))
            _recv_payload(client, b"both")
            returned_at = time.monotonic()
        finally:
            client.close()
        assert both_server.received_at[0] - sent_at >= 0.055
        assert returned_at - both_server.received_at[0] >= 0.095
        assert returned_at - sent_at >= 0.16


def test_tcp_1mbps_token_bucket_is_within_fifteen_percent():
    total_bytes = 300_000
    server = LoopbackTcpServer(raw_bytes=total_bytes)
    payload = (bytes(range(256)) * ((total_bytes + 255) // 256))[:total_bytes]
    with _tcp_proxy(
        server,
        TcpImpairmentConfig(bandwidth_bytes_per_second=1_000_000 / 8),
    ) as proxy:
        client = _connect(proxy, timeout=6.0)
        try:
            started = time.monotonic()
            client.sendall(payload)
            server.wait_raw(timeout=6.0)
            elapsed = time.monotonic() - started
        finally:
            client.close()
        measured = total_bytes / elapsed
        expected = 1_000_000 / 8
        assert expected * 0.85 <= measured <= expected * 1.15
        assert proxy.stats()["counters"]["client_to_server_bytes_forwarded"] == total_bytes
        proxy.raise_if_failed()


def test_tcp_partition_closes_streams_blocks_new_forwarding_and_recovers():
    server = LoopbackTcpServer()
    with _tcp_proxy(server, TcpImpairmentConfig(partition_key="blue")) as proxy:
        existing = _connect(proxy)
        existing.sendall(_frame(b"before"))
        _recv_payload(existing, b"before")
        proxy.set_partition(True)
        _assert_closed(existing)
        existing.close()

        before = len(server.received)
        blocked = _connect(proxy)
        try:
            blocked.sendall(b"blocked")
            _assert_closed(blocked)
        finally:
            blocked.close()
        time.sleep(0.25)
        assert len(server.received) == before

        proxy.set_partition(False)
        recovered = _connect(proxy)
        try:
            recovered.sendall(_frame(b"after"))
            _recv_payload(recovered, b"after")
        finally:
            recovered.close()
        counters = proxy.stats()["counters"]
        assert counters["partition_blocked_connections"] >= 1
        assert counters["partition_closed_connections"] >= 1
        assert "tcp_loss" not in counters
        proxy.raise_if_failed()


def test_tcp_partition_can_isolate_one_connection():
    server = LoopbackTcpServer()
    with _tcp_proxy(server, TcpImpairmentConfig()) as proxy:
        first = _connect(proxy)
        second = _connect(proxy)
        try:
            first.sendall(_frame(b"first"))
            second.sendall(_frame(b"second"))
            _recv_payload(first, b"first")
            _recv_payload(second, b"second")
            connection_ids = proxy.connection_ids()
            assert len(connection_ids) == 2
            proxy.set_partition(True, connection_id=connection_ids[0])
            _assert_closed(first)
            second.sendall(_frame(b"still-up"))
            _recv_payload(second, b"still-up")
            proxy.set_partition(False, connection_id=connection_ids[0])
            recovered = _connect(proxy)
            try:
                recovered.sendall(_frame(b"new"))
                _recv_payload(recovered, b"new")
            finally:
                recovered.close()
        finally:
            first.close()
            second.close()
        proxy.raise_if_failed()


def test_tcp_connect_failure_is_reported_and_stop_cleans_threads():
    port = _reserve_tcp_port()
    proxy = TcpImpairmentProxy(("127.0.0.1", port)).start()
    client = _connect(proxy)
    client.close()
    try:
        _wait_until(lambda: bool(proxy.stats()["errors"]))
        with pytest.raises(RuntimeError, match="connect"):
            proxy.raise_if_failed()
    finally:
        proxy.stop()
    stats = proxy.stats()
    assert stats["cleanup_ok"] is True
    assert stats["listening"] is False
    prefix = f"of-tcp-{id(proxy)}-"
    assert not [thread.name for thread in threading.enumerate() if thread.name.startswith(prefix)]


def test_udp_fixed_delay_jitter_counters_config_and_scope():
    server = LoopbackUdpServer(echo=True)
    config = UdpImpairmentConfig(delay_seconds=0.06, jitter_seconds=0.005, seed=9)
    with _udp_relay(server, config) as relay:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(3.0)
            sent_at = time.monotonic()
            client.sendto(b"udp-delay", relay.listen_address)
            assert client.recvfrom(1024)[0] == b"udp-delay"
            elapsed = time.monotonic() - sent_at
        assert elapsed >= 0.11
        _wait_until(lambda: relay.stats()["counters"]["datagrams_forwarded"] == 2)
        stats = relay.stats()
        assert stats["config"] == asdict(config)
        assert stats["scope_notice"] == SCOPE_NOTICE
        assert stats["counters"]["datagrams_received"] == 2
        assert stats["counters"]["datagrams_forwarded"] == 2
        assert stats["counters"]["datagrams_dropped"] == 0
        relay.raise_if_failed()


def _run_udp_loss_sample(seed: int, count: int) -> tuple[list[bytes], dict]:
    server = LoopbackUdpServer(echo=False)
    config = UdpImpairmentConfig(loss_rate=0.2, seed=seed, max_queue_size=32)
    with _udp_relay(server, config) as relay:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(3.0)
            failures: list[BaseException] = []

            def send() -> None:
                try:
                    for index in range(count):
                        client.sendto(struct.pack("!I", index), relay.listen_address)
                        if (index + 1) % 20 == 0:
                            target = index + 1
                            _wait_until(
                                lambda target=target: relay.stats()["counters"][
                                    "datagrams_received"
                                ] >= target
                            )
                except BaseException as exc:
                    failures.append(exc)

            sender = threading.Thread(target=send, name="udp-loss-sender")
            sender.start()
            sender.join(8)
            if sender.is_alive():
                raise AssertionError("UDP loss sender did not finish")
            if failures:
                raise failures[0]
            _wait_until(lambda: relay.stats()["counters"]["datagrams_received"] == count)
            _wait_until(lambda: len(server.snapshot()) >= count - 400, timeout=1.0)
            time.sleep(0.15)
        stats = relay.stats()
        relay.raise_if_failed()
        return server.snapshot(), stats


def test_udp_loss_rate_within_two_points_and_fixed_seed_reproduces():
    received, stats = _run_udp_loss_sample(202611, 2000)
    counters = stats["counters"]
    observed = counters["configured_loss_dropped"] / counters["datagrams_received"]
    assert counters["datagrams_received"] >= 1000
    assert abs(observed - 0.2) <= 0.02
    assert abs(len(received) / 2000 - 0.8) <= 0.02
    assert counters["queue_full_dropped"] == 0

    first, first_stats = _run_udp_loss_sample(77, 1000)
    second, second_stats = _run_udp_loss_sample(77, 1000)
    assert first == second
    assert (
        first_stats["counters"]["configured_loss_dropped"]
        == second_stats["counters"]["configured_loss_dropped"]
    )


def test_udp_reordering_preserves_datagrams_but_changes_order():
    server = LoopbackUdpServer(echo=False)
    count = 64
    config = UdpImpairmentConfig(
        reorder_rate=1.0,
        reorder_window_seconds=0.03,
        seed=1234,
        max_pending_datagrams=128,
    )
    with _udp_relay(server, config) as relay:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(3.0)
            for index in range(count):
                client.sendto(struct.pack("!I", index), relay.listen_address)
                time.sleep(0.002)
        expected = list(range(count))
        _wait_until(lambda: len(server.snapshot()) == count)
        actual = [struct.unpack("!I", data)[0] for data in server.snapshot()]
        assert sorted(actual) == expected
        assert actual != expected
        assert relay.stats()["counters"]["reorder_delay_applied"] == count
        relay.raise_if_failed()


def test_udp_token_bucket_limits_bytes_per_second():
    server = LoopbackUdpServer(echo=False)
    count = 400
    payload = bytes(range(128))
    expected = 1_000_000 / 8
    with _udp_relay(
        server,
        UdpImpairmentConfig(bandwidth_bytes_per_second=expected),
    ) as relay:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(3.0)
            started = time.monotonic()
            for _ in range(count):
                client.sendto(payload, relay.listen_address)
        _wait_until(lambda: len(server.snapshot()) == count)
        elapsed = time.monotonic() - started
        measured = count * len(payload) / elapsed
        assert expected * 0.8 <= measured <= expected * 1.2
        assert relay.stats()["counters"]["bytes_forwarded"] == count * len(payload)
        relay.raise_if_failed()


def test_udp_partition_forwards_zero_then_recovers():
    server = LoopbackUdpServer(echo=True)
    with _udp_relay(server, UdpImpairmentConfig(partition_key="blue", seed=5)) as relay:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(0.1)
            client.sendto(b"before", relay.listen_address)
            assert client.recvfrom(1024)[0] == b"before"
            before = len(server.snapshot())
            relay.set_partition(True)
            for _ in range(40):
                client.sendto(b"partitioned", relay.listen_address)
                time.sleep(0.002)
            time.sleep(0.25)
            assert len(server.snapshot()) == before
            with pytest.raises(socket.timeout):
                client.recvfrom(1024)

            relay.set_partition(False)
            client.settimeout(3.0)
            client.sendto(b"after", relay.listen_address)
            assert client.recvfrom(1024)[0] == b"after"
        counters = relay.stats()["counters"]
        assert counters["partition_dropped"] >= 40
        assert counters["partition_closed_flows"] >= 1
        relay.raise_if_failed()


def test_udp_stop_closes_socket_and_all_worker_threads():
    server = LoopbackUdpServer(echo=True)
    relay = UdpImpairmentRelay(server.address).start()
    address = relay.listen_address
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(2.0)
        client.sendto(b"live", address)
        assert client.recvfrom(1024)[0] == b"live"
    relay.stop()
    server.stop()
    stats = relay.stats()
    assert stats["cleanup_ok"] is True
    assert stats["active_flows"] == 0
    prefix = f"of-udp-{id(relay)}-"
    assert not [thread.name for thread in threading.enumerate() if thread.name.startswith(prefix)]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rebound:
        rebound.bind(address)


def test_configuration_rejects_invalid_impairment_values():
    with pytest.raises(ValueError):
        TcpDirectionConfig(delay_seconds=-1)
    with pytest.raises(ValueError):
        TcpImpairmentConfig(max_queue_size=0)
    with pytest.raises(ValueError):
        UdpImpairmentConfig(loss_rate=1.1)
    with pytest.raises(ValueError):
        UdpImpairmentConfig(reorder_rate=-0.1)
    with pytest.raises(ValueError):
        UdpImpairmentConfig(bandwidth_bytes_per_second=0)
