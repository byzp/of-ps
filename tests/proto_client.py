"""Minimal game-protocol client for local integration tests.

只实现测试需要的登录、好友、私聊请求；不依赖客户端资源，也不连接外网。
"""

import socket
import struct
import threading
import time

from cramjam import snappy

from network.msg_id import MsgId
from proto.net_pb2 import PacketHead


class RpcError(AssertionError):
    pass


class ProtoClient:
    def __init__(self, host, port, timeout=8.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(0.2)
        self.timeout = timeout
        self._buf = bytearray()
        self._messages = []
        self._cond = threading.Condition()
        self._closed = False
        self._seq = 1
        self._thread = threading.Thread(target=self._recv_loop, daemon=True)
        self._thread.start()

    def _recv_loop(self):
        while not self._closed:
            try:
                data = self.sock.recv(65536)
                if not data:
                    break
                self._buf.extend(data)
            except socket.timeout:
                continue
            except OSError:
                break
            self._parse_buf()
        self._closed = True
        with self._cond:
            self._cond.notify_all()

    def _parse_buf(self):
        while len(self._buf) >= 2:
            hlen = struct.unpack_from(">H", self._buf, 0)[0]
            if len(self._buf) < 2 + hlen:
                return
            head = PacketHead()
            head.ParseFromString(bytes(self._buf[2 : 2 + hlen]))
            total = 2 + hlen + head.body_len
            if len(self._buf) < total:
                return
            raw = bytes(self._buf[2 + hlen : total])
            del self._buf[:total]
            body = bytes(snappy.decompress_raw(raw)) if head.flag == 1 else raw
            with self._cond:
                self._messages.append((head.msg_id, body))
                self._cond.notify_all()

    def send(self, msg_id, message=None):
        body = message.SerializeToString() if message is not None else b""
        head = PacketHead(
            packet_id=self._seq,
            msg_id=msg_id,
            flag=0,
            body_len=len(body),
            seq_id=self._seq,
        )
        self._seq += 1
        raw_head = head.SerializeToString()
        self.sock.sendall(struct.pack(">H", len(raw_head)) + raw_head + body)

    def wait_for(self, msg_id, cls=None, predicate=None, timeout=None, start=0):
        timeout = self.timeout if timeout is None else timeout
        deadline = time.time() + timeout
        cursor = start
        while True:
            with self._cond:
                while cursor < len(self._messages):
                    got_id, body = self._messages[cursor]
                    cursor += 1
                    if got_id != msg_id:
                        continue
                    msg = cls()
                    msg.ParseFromString(body)
                    if predicate is None or predicate(msg):
                        return msg, cursor
                remain = deadline - time.time()
                if remain <= 0 or self._closed:
                    raise RpcError(
                        f"timeout waiting msg_id={msg_id} cls={getattr(cls, '__name__', cls)}"
                    )
                self._cond.wait(min(remain, 0.2))

    def request(self, msg_id, message, rsp_id, cls, predicate=None, timeout=None):
        with self._cond:
            start = len(self._messages)
        self.send(msg_id, message)
        return self.wait_for(rsp_id, cls, predicate, timeout, start=start)[0]

    def messages(self):
        with self._cond:
            return list(self._messages)

    def mark(self):
        with self._cond:
            return len(self._messages)

    def close(self):
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


def login(client, player_id, nickname=None):
    """Guest login (VERIFY_TOKEN disabled in tests) and finish main-data loading."""
    from proto.net_pb2 import (
        ChangeNickNameReq,
        ChangeNickNameRsp,
        PlayerLoginReq,
        PlayerLoginRsp,
        PlayerMainDataReq,
        PlayerMainDataRsp,
        StatusCode,
        VerifyLoginTokenReq,
        VerifyLoginTokenRsp,
    )

    req = VerifyLoginTokenReq(
        sdk_uid=str(player_id), login_token="", device_uuid=f"test-{player_id}"
    )
    rsp = client.request(
        MsgId.VerifyLoginTokenReq, req, MsgId.VerifyLoginTokenRsp, VerifyLoginTokenRsp
    )
    if rsp.status != StatusCode.StatusCode_OK:
        raise RpcError(f"VerifyLoginToken failed: {rsp.status}")
    rsp = client.request(
        MsgId.PlayerLoginReq, PlayerLoginReq(), MsgId.PlayerLoginRsp, PlayerLoginRsp
    )
    if rsp.status != StatusCode.StatusCode_OK:
        raise RpcError(f"PlayerLogin failed: {rsp.status}")
    rsp = client.request(
        MsgId.PlayerMainDataReq,
        PlayerMainDataReq(),
        MsgId.PlayerMainDataRsp,
        PlayerMainDataRsp,
        timeout=20.0,
    )
    if rsp.status != StatusCode.StatusCode_OK:
        raise RpcError(f"PlayerMainData failed: {rsp.status}")
    if nickname:
        rsp = client.request(
            MsgId.ChangeNickNameReq,
            ChangeNickNameReq(nick_name=nickname),
            MsgId.ChangeNickNameRsp,
            ChangeNickNameRsp,
        )
        if rsp.status != StatusCode.StatusCode_OK:
            raise RpcError(f"ChangeNickName failed: {rsp.status}")
    return rsp
