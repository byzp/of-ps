"""Local end-to-end tests for cross-server friends, profiles, chat and gifts.

Prerequisites:
  * ``protoc net.proto --python_out .`` has generated ``proto/net_pb2.py``.
  * ``resources/data`` (client data tables) and ``resources/swirlnoisetexture``
    are present; they are gitignored upstream assets and are not committed.
  * Server dependencies from requirements-server.txt are installed.
  * The KCP extension (``utils/kcp``) is importable.

No external server/network is contacted: two loopback of-ps instances with
isolated temporary databases are started by ``tests/_server_launcher.py``.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for path in (str(REPO), str(TESTS)):
    if path not in sys.path:
        sys.path.insert(0, path)

from proto_client import ProtoClient, RpcError, login  # noqa: E402


def _resources_ready():
    return (
        (REPO / "proto" / "net_pb2.py").exists()
        and (REPO / "resources" / "data" / "Shop.json").exists()
        and (REPO / "resources" / "data" / "Head.json").exists()
        and (REPO / "resources" / "swirlnoisetexture").is_dir()
    )


def _kcp_ready():
    try:
        import utils.kcp  # noqa: F401
        return True
    except Exception:
        return False


def _free_tcp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until(predicate, timeout=8.0, interval=0.2, description="condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001 - diagnostic only
            last = exc
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {description}: {last!r}")


@unittest.skipUnless(_resources_ready(), "local game resource tables / generated pb2 missing")
@unittest.skipUnless(_kcp_ready(), "utils.kcp extension is not built")
class CrossServerSocialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from proto.net_pb2 import (
            ChatChannelType,
            ChangeChatChannelReq,
            ChangeChatChannelRsp,
            ChangeHeadReq,
            ChangeHeadRsp,
            ChangePhoneBackgroundReq,
            ChangePhoneBackgroundRsp,
            ChangePhoneCaseReq,
            ChangePhoneCaseRsp,
            ChangeSignReq,
            ChangeSignRsp,
            FriendAddReq,
            FriendAddRsp,
            FriendBlackReq,
            FriendBlackRsp,
            FriendDelReq,
            FriendDelRsp,
            FriendHandleNotice,
            FriendHandleReq,
            FriendHandleRsp,
            FriendHandleType,
            FriendListType,
            FriendReq,
            FriendRsp,
            FriendSearchReq,
            FriendSearchRsp,
            OtherPlayerInfoReq,
            OtherPlayerInfoRsp,
            PlayerAppearance,
            PrivateChatMsgRecordReq,
            PrivateChatMsgRecordRsp,
            SendChatMsgReq,
            SendChatMsgRsp,
            UpdatePlayerAppearanceReq,
            UpdatePlayerAppearanceRsp,
            UseItemFriendIntimacyReq,
            UseItemFriendIntimacyRsp,
            WishListBuyNotice,
            WishListBuyReq,
            WishListBuyRsp,
            WishListByFriendIdReq,
            WishListByFriendIdRsp,
            WishListByShopIdReq,
            WishListByShopIdRsp,
            WishListInfo,
            WishListOperateReq,
            WishListOperateRsp,
        )
        from network.msg_id import MsgId
        from proto.net_pb2 import (
            ChatMsgNotice,
            PackNotice,
            StatusCode,
            WishListOperateType,
        )

        cls.MsgId = MsgId
        cls.StatusCode = StatusCode
        cls.proto = {
            name: value
            for name, value in locals().copy().items()
            if name[0].isupper()
        }
        cls.dir = tempfile.mkdtemp(prefix="ofps_cross_friend_")
        cls.proc_a = cls.proc_b = cls.proc_c = None
        cls.ca = cls.cb = cls.cc = None
        cls.ports = {
            "game_a": _free_tcp_port(),
            "game_b": _free_tcp_port(),
            "game_c": _free_tcp_port(),
            "http_a": _free_tcp_port(),
            "http_b": _free_tcp_port(),
            "http_c": _free_tcp_port(),
            "link_a": _free_udp_port(),
            "link_b": _free_udp_port(),
            "link_c": _free_udp_port(),
        }
        cls.log_a = os.path.join(cls.dir, "a.log")
        cls.log_b = os.path.join(cls.dir, "b.log")
        cls.log_c = os.path.join(cls.dir, "c.log")
        launcher = str(TESTS / "_server_launcher.py")
        base = os.environ.copy()
        base.update(
            {
                "OFPS_TEST_GAME_PORT": str(cls.ports["game_a"]),
                "OFPS_TEST_HTTP_PORT": str(cls.ports["http_a"]),
                "OFPS_TEST_LINK_PORT": str(cls.ports["link_a"]),
                "OFPS_TEST_NAME": "aac",
                "OFPS_TEST_UID": "uid-aac-test",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        env_a = dict(
            base,
            OFPS_TEST_DIR=os.path.join(cls.dir, "a"),
            OFPS_TEST_PEER_LINK_PORTS=str(cls.ports["link_b"]),
        )
        env_b = dict(base)
        env_b.update(
            {
                "OFPS_TEST_GAME_PORT": str(cls.ports["game_b"]),
                "OFPS_TEST_HTTP_PORT": str(cls.ports["http_b"]),
                "OFPS_TEST_LINK_PORT": str(cls.ports["link_b"]),
                "OFPS_TEST_PEER_LINK_PORTS": (
                    f"{cls.ports['link_a']},{cls.ports['link_c']}"
                ),
                "OFPS_TEST_NAME": "beef",
                "OFPS_TEST_UID": "uid-beef-test",
                "OFPS_TEST_DIR": os.path.join(cls.dir, "b"),
            }
        )
        env_c = dict(base)
        env_c.update(
            {
                "OFPS_TEST_GAME_PORT": str(cls.ports["game_c"]),
                "OFPS_TEST_HTTP_PORT": str(cls.ports["http_c"]),
                "OFPS_TEST_LINK_PORT": str(cls.ports["link_c"]),
                "OFPS_TEST_PEER_LINK_PORTS": str(cls.ports["link_b"]),
                "OFPS_TEST_NAME": "cider",
                "OFPS_TEST_UID": "uid-cider-test",
                "OFPS_TEST_DIR": os.path.join(cls.dir, "c"),
            }
        )
        # Test fixtures: names plus intimacy gift items and currency.
        seed_a = [
            {
                "player_id": 1001,
                "name": "测试甲",
                "items": [[1501, 10], [1502, 10], [1503, 10]],
            }
        ]
        seed_b = [
            {
                "player_id": 2002,
                "name": "神崎爱实",
                "items": [[1501, 10], [1502, 10], [1503, 10]],
            }
        ]
        seed_c = [{"player_id": 3003, "name": "跨服丙", "items": []}]
        try:
            for env, seed in ((env_a, seed_a), (env_b, seed_b), (env_c, seed_c)):
                seed_env = dict(env)
                seed_env.update(
                    {
                        "OFPS_TEST_SEED_ONLY": "1",
                        "OFPS_TEST_SEED": json.dumps(seed, ensure_ascii=False),
                    }
                )
                result = subprocess.run(
                    [sys.executable, launcher],
                    env=seed_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=120,
                )
                if result.returncode != 0:
                    raise RuntimeError(
                        "seed failed: "
                        + result.stdout.decode("utf-8", errors="replace")[-4000:]
                    )
            cls.proc_a = cls._spawn(env_a, cls.log_a)
            cls.proc_b = cls._spawn(env_b, cls.log_b)
            cls.proc_c = cls._spawn(env_c, cls.log_c)
            cls._wait_port(cls.ports["game_a"], cls.proc_a, cls.log_a)
            cls._wait_port(cls.ports["game_b"], cls.proc_b, cls.log_b)
            cls._wait_port(cls.ports["game_c"], cls.proc_c, cls.log_c)

            cls.ca = ProtoClient("127.0.0.1", cls.ports["game_a"])
            cls.cb = ProtoClient("127.0.0.1", cls.ports["game_b"])
            login(cls.ca, 1001)
            login(cls.cb, 2002)
        except Exception:
            cls._print_logs()
            cls._teardown_processes()
            raise

    @classmethod
    def _spawn(cls, env, log_path):
        log = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, str(TESTS / "_server_launcher.py")],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        proc._test_log = log
        return proc

    @classmethod
    def _wait_port(cls, port, proc, log_path, timeout=40.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"server exited early rc={proc.returncode}\n"
                    + Path(log_path).read_text(encoding="utf-8", errors="replace")[-4000:]
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError(f"port {port} not ready\n"
                           + Path(log_path).read_text(encoding="utf-8", errors="replace")[-4000:])

    @classmethod
    def _print_logs(cls):
        for name, path in (("A", cls.log_a), ("B", cls.log_b), ("C", cls.log_c)):
            if os.path.exists(path):
                text = Path(path).read_text(encoding="utf-8", errors="replace")
                print(f"\n===== server {name} log (tail) =====\n{text[-5000:]}", file=sys.stderr)

    @classmethod
    def _teardown_processes(cls):
        for attr in ("ca", "cb", "cc"):
            client = getattr(cls, attr, None)
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
                setattr(cls, attr, None)
        for attr in ("proc_a", "proc_b", "proc_c"):
            proc = getattr(cls, attr, None)
            if proc is None:
                continue
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            log = getattr(proc, "_test_log", None)
            if log is not None:
                log.close()
            setattr(cls, attr, None)

    @classmethod
    def tearDownClass(cls):
        cls._teardown_processes()
        if os.environ.get("OFPS_TEST_KEEP_DIR") == "1":
            print(f"\n[OFPS_TEST_KEEP_DIR] kept {cls.dir}", file=sys.stderr)
        else:
            shutil.rmtree(cls.dir, ignore_errors=True)

    # ---- small request helpers -------------------------------------------------
    def req(self, client, req_cls_or_id, message, rsp_cls_or_id, rsp_cls, timeout=8.0):
        msg_id = req_cls_or_id
        return client.request(msg_id, message, rsp_cls_or_id, rsp_cls, timeout=timeout)

    def friend_list(self, client, list_type=None):
        from proto.net_pb2 import FriendListType, FriendReq, FriendRsp
        if list_type is None:
            list_type = FriendListType.FriendListType_FRIEND
        return client.request(
            self.MsgId.FriendReq,
            FriendReq(type=list_type),
            self.MsgId.FriendRsp,
            FriendRsp,
        )

    def search(self, client, text):
        from proto.net_pb2 import FriendSearchReq, FriendSearchRsp
        return client.request(
            self.MsgId.FriendSearchReq,
            FriendSearchReq(search_args=text),
            self.MsgId.FriendSearchRsp,
            FriendSearchRsp,
        )

    def other_info(self, client, alias):
        from proto.net_pb2 import OtherPlayerInfoReq, OtherPlayerInfoRsp
        return client.request(
            self.MsgId.OtherPlayerInfoReq,
            OtherPlayerInfoReq(player_id=alias),
            self.MsgId.OtherPlayerInfoRsp,
            OtherPlayerInfoRsp,
        )

    def test_cross_server_friend_full_flow(self):
        from proto.net_pb2 import (
            ChangeChatChannelReq,
            ChangeChatChannelRsp,
            ChangeHeadReq,
            ChangeHeadRsp,
            ChangePhoneBackgroundReq,
            ChangePhoneBackgroundRsp,
            ChangePhoneCaseReq,
            ChangePhoneCaseRsp,
            ChangeSignReq,
            ChangeSignRsp,
            ChatChannelType,
            ChatMsgNotice,
            FriendAddReq,
            FriendAddRsp,
            FriendBlackReq,
            FriendBlackRsp,
            FriendDelReq,
            FriendDelRsp,
            FriendHandleNotice,
            FriendHandleReq,
            FriendHandleRsp,
            FriendHandleType,
            FriendListType,
            FriendStatus,
            OtherPlayerInfoReq,
            OtherPlayerInfoRsp,
            PackNotice,
            PlayerAppearance,
            PlayerBriefInfo,
            PrivateChatMsgRecordReq,
            PrivateChatMsgRecordRsp,
            SendChatMsgReq,
            SendChatMsgRsp,
            StatusCode,
            UpdatePlayerAppearanceReq,
            UpdatePlayerAppearanceRsp,
            UseItemFriendIntimacyReq,
            UseItemFriendIntimacyRsp,
            WishListBuyNotice,
            WishListBuyReq,
            WishListBuyRsp,
            WishListByFriendIdReq,
            WishListByFriendIdRsp,
            WishListByShopIdReq,
            WishListByShopIdRsp,
            WishListInfo,
            WishListOperateReq,
            WishListOperateRsp,
            WishListOperateType,
        )
        A, B, M = self.ca, self.cb, self.MsgId
        OK = StatusCode.StatusCode_OK

        # 1. Remote directory/search sees online B, cross-server friend add + accept.
        search = _wait_until(
            lambda: (r := self.search(A, "神崎爱实"))
            and r.data.player_id
            and r.data.is_online
            and r,
            description="remote player directory",
        )
        self.assertEqual(search.status, OK)
        alias_b = search.data.player_id
        self.assertEqual(search.data.nick_name, "神崎爱实")
        self.assertTrue(search.data.is_online)

        mark_b = B.mark()
        rsp = A.request(
            M.FriendAddReq, FriendAddReq(player_id=alias_b), M.FriendAddRsp, FriendAddRsp
        )
        self.assertEqual(rsp.status, OK)
        apply_notice, _ = B.wait_for(
            M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_b
        )
        self.assertEqual(apply_notice.type, FriendHandleType.FriendHandleType_APPLY)
        self.assertEqual(apply_notice.target_player_id, 1000001)
        alias_a = apply_notice.target_player_id  # B's local alias for A's raw 1001

        # Before acceptance: B sees A in apply list, A does not see B as friend.
        pending = self.friend_list(B, FriendListType.FriendListType_APPLY)
        self.assertEqual(len(pending.info), 1)
        self.assertEqual(pending.info[0].info.player_id, alias_a)
        self.assertEqual(pending.info[0].info.nick_name, "[aac]测试甲")
        self.assertEqual(len(self.friend_list(A).info), 0)

        mark_a = A.mark()
        mark_b = B.mark()
        rsp = B.request(
            M.FriendHandleReq,
            FriendHandleReq(player_id=alias_a, is_agree=True),
            M.FriendHandleRsp,
            FriendHandleRsp,
        )
        self.assertEqual(rsp.status, OK)
        notice_a, _ = A.wait_for(M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_a)
        notice_b, _ = B.wait_for(M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_b)
        self.assertEqual(notice_a.type, FriendHandleType.FriendHandleType_ADD)
        self.assertEqual(notice_a.target_player_id, alias_b)
        self.assertEqual(notice_b.type, FriendHandleType.FriendHandleType_ADD)
        self.assertEqual(notice_b.target_player_id, alias_a)

        # 2. Friend list shows [server]nickname + online state on both sides.
        friends_a = self.friend_list(A)
        self.assertEqual(friends_a.status, OK)
        self.assertEqual(len(friends_a.info), 1)
        self.assertEqual(friends_a.info[0].info.player_id, alias_b)
        self.assertEqual(friends_a.info[0].info.nick_name, "[beef]神崎爱实")
        self.assertTrue(friends_a.info[0].info.is_online)
        friends_b = _wait_until(
            lambda: (r := self.friend_list(B))
            and r.info
            and r.info[0].info.is_online
            and r,
            description="B sees A online",
        )
        self.assertEqual(len(friends_b.info), 1)
        self.assertEqual(friends_b.info[0].info.player_id, alias_a)
        self.assertEqual(friends_b.info[0].info.nick_name, "[aac]测试甲")
        self.assertTrue(friends_b.info[0].info.is_online)

        # 3. Cross-server profile/homepage must match local profile exactly.
        local_b = self.other_info(B, 2002)  # local self view on B
        self.assertEqual(local_b.status, OK)
        remote_b = self.other_info(A, alias_b)
        self.assertEqual(remote_b.status, OK)
        self.assertEqual(remote_b.friend_status, FriendStatus.FriendStatus_FRIEND)
        self.assertTrue(remote_b.other_info.is_online)
        normal_local = PlayerBriefInfo()
        normal_local.CopyFrom(local_b.other_info)
        normal_local.player_id = 0
        normal_remote = PlayerBriefInfo()
        normal_remote.CopyFrom(remote_b.other_info)
        normal_remote.player_id = 0
        self.assertEqual(
            normal_remote.SerializeToString(deterministic=True),
            normal_local.SerializeToString(deterministic=True),
        )

        # B changes sign, head, phone background/case and avatar frame.
        for msg_id, req, rsp_id, rsp_cls in (
            (M.ChangeSignReq, ChangeSignReq(sign="beef签名-v1"), M.ChangeSignRsp, ChangeSignRsp),
            (M.ChangeHeadReq, ChangeHeadReq(head=41102), M.ChangeHeadRsp, ChangeHeadRsp),
            (
                M.ChangePhoneBackgroundReq,
                ChangePhoneBackgroundReq(phone_background=8001),
                M.ChangePhoneBackgroundRsp,
                ChangePhoneBackgroundRsp,
            ),
            (
                M.ChangePhoneCaseReq,
                ChangePhoneCaseReq(phone_case=7001),
                M.ChangePhoneCaseRsp,
                ChangePhoneCaseRsp,
            ),
            (
                M.UpdatePlayerAppearanceReq,
                UpdatePlayerAppearanceReq(appearance=PlayerAppearance(avatar_frame=321)),
                M.UpdatePlayerAppearanceRsp,
                UpdatePlayerAppearanceRsp,
            ),
        ):
            rsp = B.request(msg_id, req, rsp_id, rsp_cls)
            self.assertEqual(rsp.status, OK, f"profile update failed: {msg_id}")
        time.sleep(0.5)
        local_b = self.other_info(B, 2002)
        remote_b = self.other_info(A, alias_b)
        self.assertEqual(remote_b.status, OK)
        self.assertEqual(remote_b.other_info.sign, "beef签名-v1")
        self.assertEqual(remote_b.other_info.head, 41102)
        self.assertEqual(remote_b.other_info.phone_background, 8001)
        self.assertEqual(remote_b.other_info.phone_case, 7001)
        self.assertEqual(remote_b.other_info.avatar_frame, 321)
        normal_local = PlayerBriefInfo()
        normal_local.CopyFrom(local_b.other_info)
        normal_local.player_id = 0
        normal_remote = PlayerBriefInfo()
        normal_remote.CopyFrom(remote_b.other_info)
        normal_remote.player_id = 0
        self.assertEqual(
            normal_remote.SerializeToString(deterministic=True),
            normal_local.SerializeToString(deterministic=True),
        )
        # Friend list also reflects the changed profile.
        brief_after_change = self.friend_list(A).info[0].info
        self.assertEqual(brief_after_change.sign, "beef签名-v1")
        self.assertEqual(brief_after_change.head, 41102)
        self.assertEqual(brief_after_change.avatar_frame, 321)

        # 4. Bidirectional private chat + history on both servers.
        mark_b = B.mark()
        rsp = A.request(
            M.SendChatMsgReq,
            SendChatMsgReq(
                type=ChatChannelType.ChatChannel_Private,
                player_id=alias_b,
                text="你好 beef 的神崎爱实",
            ),
            M.SendChatMsgRsp,
            SendChatMsgRsp,
        )
        self.assertEqual(rsp.status, OK)
        chat_b, _ = B.wait_for(
            M.ChatMsgNotice,
            ChatMsgNotice,
            lambda m: m.type == ChatChannelType.ChatChannel_Private
            and m.msg.text == "你好 beef 的神崎爱实",
            timeout=5,
            start=mark_b,
        )
        self.assertEqual(chat_b.msg.player_id, alias_a)
        self.assertEqual(chat_b.msg.name, "测试甲")

        mark_a = A.mark()
        rsp = B.request(
            M.SendChatMsgReq,
            SendChatMsgReq(
                type=ChatChannelType.ChatChannel_Private,
                player_id=alias_a,
                text="你好 aac",
            ),
            M.SendChatMsgRsp,
            SendChatMsgRsp,
        )
        self.assertEqual(rsp.status, OK)
        chat_a, _ = A.wait_for(
            M.ChatMsgNotice,
            ChatMsgNotice,
            lambda m: m.type == ChatChannelType.ChatChannel_Private
            and m.msg.text == "你好 aac",
            timeout=5,
            start=mark_a,
        )
        self.assertEqual(chat_a.msg.player_id, alias_b)
        self.assertEqual(chat_a.msg.name, "神崎爱实")

        hist_a = A.request(
            M.PrivateChatMsgRecordReq,
            PrivateChatMsgRecordReq(target_player_id=alias_b),
            M.PrivateChatMsgRecordRsp,
            PrivateChatMsgRecordRsp,
        )
        hist_b = B.request(
            M.PrivateChatMsgRecordReq,
            PrivateChatMsgRecordReq(target_player_id=alias_a),
            M.PrivateChatMsgRecordRsp,
            PrivateChatMsgRecordRsp,
        )
        self.assertEqual(hist_a.status, OK)
        self.assertEqual([m.text for m in hist_a.msg_record], ["你好 aac", "你好 beef 的神崎爱实"])
        self.assertEqual([m.player_id for m in hist_a.msg_record], [alias_b, 1001])
        self.assertEqual(hist_b.status, OK)
        self.assertEqual([m.text for m in hist_b.msg_record], ["你好 aac", "你好 beef 的神崎爱实"])
        self.assertEqual([m.player_id for m in hist_b.msg_record], [2002, alias_a])

        # 5. Intimacy gifts update both sides' friend rows.
        rsp = A.request(
            M.UseItemFriendIntimacyReq,
            UseItemFriendIntimacyReq(item_id=1501, friend_id=alias_b),
            M.UseItemFriendIntimacyRsp,
            UseItemFriendIntimacyRsp,
        )
        self.assertEqual(rsp.status, OK)
        self.assertEqual(rsp.intimacy, 5)
        self.assertEqual(self.friend_list(A).info[0].friend_intimacy, 5)
        self.assertEqual(self.friend_list(B).info[0].friend_intimacy, 5)
        rsp = B.request(
            M.UseItemFriendIntimacyReq,
            UseItemFriendIntimacyReq(item_id=1502, friend_id=alias_a),
            M.UseItemFriendIntimacyRsp,
            UseItemFriendIntimacyRsp,
        )
        self.assertEqual(rsp.status, OK)
        self.assertEqual(rsp.intimacy, 15)
        self.assertEqual(self.friend_list(A).info[0].friend_intimacy, 15)
        self.assertEqual(self.friend_list(B).info[0].friend_intimacy, 15)

        # 6. Wish list across servers: add, view by friend/shop, buy gift.
        rsp = B.request(
            M.WishListOperateReq,
            WishListOperateReq(
                operate_type=WishListOperateType.WishListOperateType_Add,
                shop_id=500,
                grid_id=3,
            ),
            M.WishListOperateRsp,
            WishListOperateRsp,
        )
        self.assertEqual(rsp.status, OK)
        self.assertEqual(rsp.pool_id, 503)
        wish_by_friend = A.request(
            M.WishListByFriendIdReq,
            WishListByFriendIdReq(player_id=alias_b),
            M.WishListByFriendIdRsp,
            WishListByFriendIdRsp,
        )
        self.assertEqual(wish_by_friend.status, OK)
        self.assertEqual(wish_by_friend.player_id, alias_b)
        self.assertEqual(
            [(w.shop_id, w.grid_id, w.pool_id) for w in wish_by_friend.wish_list],
            [(500, 3, 503)],
        )
        wish_by_shop = A.request(
            M.WishListByShopIdReq,
            WishListByShopIdReq(shop_id=500, grid_id=3),
            M.WishListByShopIdRsp,
            WishListByShopIdRsp,
        )
        self.assertEqual(wish_by_shop.status, OK)
        self.assertEqual(len(wish_by_shop.info), 1)
        self.assertEqual(wish_by_shop.info[0].info.player_id, alias_b)
        self.assertEqual(wish_by_shop.info[0].info.nick_name, "[beef]神崎爱实")
        self.assertEqual(wish_by_shop.info[0].friend_intimacy, 15)

        mark_b = B.mark()
        rsp = A.request(
            M.WishListBuyReq,
            WishListBuyReq(
                player_id=alias_b,
                info=WishListInfo(shop_id=500, grid_id=3, pool_id=503),
            ),
            M.WishListBuyRsp,
            WishListBuyRsp,
        )
        self.assertEqual(rsp.status, OK)
        self.assertEqual(rsp.player_id, alias_b)
        self.assertEqual(rsp.week_send_count, 1)
        notice_b, _ = B.wait_for(
            M.WishListBuyNotice, WishListBuyNotice, timeout=5, start=mark_b
        )
        self.assertEqual(notice_b.status, OK)
        self.assertEqual(notice_b.shop_id, 500)
        self.assertEqual(notice_b.grids.grid_id, 3)
        self.assertEqual(notice_b.grids.pool_id, 503)
        pack_b, _ = B.wait_for(
            M.PackNotice,
            PackNotice,
            lambda m: any(i.main_item.item_id == 107 for i in m.items),
            timeout=5,
            start=mark_b,
        )
        reward = next(i for i in pack_b.items if i.main_item.item_id == 107)
        self.assertEqual(reward.main_item.base_item.num, 3)

        # Wish list entry is consumed on B; A sees empty remote list/shop list.
        empty_wish = A.request(
            M.WishListByFriendIdReq,
            WishListByFriendIdReq(player_id=alias_b),
            M.WishListByFriendIdRsp,
            WishListByFriendIdRsp,
        )
        self.assertEqual(empty_wish.status, OK)
        self.assertEqual(len(empty_wish.wish_list), 0)
        self.assertEqual(len(self.friend_list(B).info), 1)  # friendship unaffected
        self.assertEqual(self.friend_list(B).info[0].info.player_id, alias_a)

        # 7. Offline status + offline private message stored on target server.
        B.close()
        self.cb = None
        offline_list = _wait_until(
            lambda: (r := self.friend_list(A)) and not r.info[0].info.is_online and r,
            timeout=8,
            description="friend offline status",
        )
        self.assertFalse(offline_list.info[0].info.is_online)
        self.assertEqual(offline_list.info[0].info.nick_name, "[beef]神崎爱实")
        rsp = A.request(
            M.SendChatMsgReq,
            SendChatMsgReq(
                type=ChatChannelType.ChatChannel_Private,
                player_id=alias_b,
                text="离线留言：明天见",
            ),
            M.SendChatMsgRsp,
            SendChatMsgRsp,
        )
        self.assertEqual(rsp.status, OK)

        # Reconnect B: same alias and online status returns; offline message is in history.
        B = ProtoClient("127.0.0.1", self.ports["game_b"])
        self.cb = B
        login(B, 2002)
        online_list = _wait_until(
            lambda: (r := self.friend_list(A)) and r.info[0].info.is_online and r,
            timeout=8,
            description="friend back online",
        )
        self.assertEqual(online_list.info[0].info.player_id, alias_b)
        self.assertEqual(online_list.info[0].info.nick_name, "[beef]神崎爱实")
        friends_b = self.friend_list(B)
        self.assertEqual(friends_b.info[0].info.player_id, alias_a)
        self.assertEqual(friends_b.info[0].info.nick_name, "[aac]测试甲")
        self.assertTrue(friends_b.info[0].info.is_online)
        hist_after = B.request(
            M.PrivateChatMsgRecordReq,
            PrivateChatMsgRecordReq(target_player_id=alias_a),
            M.PrivateChatMsgRecordRsp,
            PrivateChatMsgRecordRsp,
        )
        self.assertEqual(hist_after.status, OK)
        self.assertIn("离线留言：明天见", [m.text for m in hist_after.msg_record])

        # 8. Delete friend notifies both sides, then blacklist blocks remote add.
        mark_a = A.mark()
        mark_b = B.mark()
        rsp = A.request(
            M.FriendDelReq,
            FriendDelReq(player_id=alias_b),
            M.FriendDelRsp,
            FriendDelRsp,
        )
        self.assertEqual(rsp.status, OK)
        del_a, _ = A.wait_for(M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_a)
        del_b, _ = B.wait_for(M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_b)
        self.assertEqual(del_a.type, FriendHandleType.FriendHandleType_DEL)
        self.assertEqual(del_a.target_player_id, alias_b)
        self.assertEqual(del_b.type, FriendHandleType.FriendHandleType_DEL)
        self.assertEqual(del_b.target_player_id, alias_a)
        self.assertEqual(len(self.friend_list(A).info), 0)
        self.assertEqual(len(self.friend_list(B).info), 0)
        rsp = A.request(
            M.SendChatMsgReq,
            SendChatMsgReq(
                type=ChatChannelType.ChatChannel_Private,
                player_id=alias_b,
                text="删除后不应发送",
            ),
            M.SendChatMsgRsp,
            SendChatMsgRsp,
        )
        self.assertNotEqual(rsp.status, OK)
        rsp = A.request(
            M.FriendBlackReq,
            FriendBlackReq(player_id=alias_b, is_remove=False),
            M.FriendBlackRsp,
            FriendBlackRsp,
        )
        self.assertEqual(rsp.status, OK)
        rsp = B.request(
            M.FriendAddReq, FriendAddReq(player_id=alias_a), M.FriendAddRsp, FriendAddRsp
        )
        self.assertEqual(rsp.status, StatusCode.StatusCode_FRIEND_BLACK)
        rsp = A.request(
            M.FriendBlackReq,
            FriendBlackReq(player_id=alias_b, is_remove=True),
            M.FriendBlackRsp,
            FriendBlackRsp,
        )
        self.assertEqual(rsp.status, OK)
        rsp = B.request(
            M.FriendAddReq, FriendAddReq(player_id=alias_a), M.FriendAddRsp, FriendAddRsp
        )
        self.assertEqual(rsp.status, OK)

    def test_multihop_friend_profile_and_chat(self):
        """A and C are only connected through relay B; social RPC must traverse."""
        from proto.net_pb2 import (
            ChangeSignReq,
            ChangeSignRsp,
            ChatChannelType,
            ChatMsgNotice,
            FriendAddReq,
            FriendAddRsp,
            FriendHandleNotice,
            FriendHandleReq,
            FriendHandleRsp,
            FriendHandleType,
            OtherPlayerInfoReq,
            OtherPlayerInfoRsp,
            PlayerBriefInfo,
            SendChatMsgReq,
            SendChatMsgRsp,
            StatusCode,
        )

        A, M = self.ca, self.MsgId
        OK = StatusCode.StatusCode_OK
        C = ProtoClient("127.0.0.1", self.ports["game_c"])
        self.cc = C
        login(C, 3003)

        search = _wait_until(
            lambda: (r := self.search(A, "跨服丙"))
            and r.data.player_id
            and r.data.is_online
            and r,
            timeout=10,
            description="multi-hop remote directory",
        )
        alias_c = search.data.player_id
        self.assertEqual(search.data.nick_name, "跨服丙")

        mark_c = C.mark()
        rsp = A.request(
            M.FriendAddReq, FriendAddReq(player_id=alias_c), M.FriendAddRsp, FriendAddRsp
        )
        self.assertEqual(rsp.status, OK)
        apply_c, _ = C.wait_for(
            M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_c
        )
        self.assertEqual(apply_c.type, FriendHandleType.FriendHandleType_APPLY)
        alias_a_on_c = apply_c.target_player_id

        mark_a = A.mark()
        mark_c = C.mark()
        rsp = C.request(
            M.FriendHandleReq,
            FriendHandleReq(player_id=alias_a_on_c, is_agree=True),
            M.FriendHandleRsp,
            FriendHandleRsp,
        )
        self.assertEqual(rsp.status, OK)
        notice_a, _ = A.wait_for(
            M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_a
        )
        notice_c, _ = C.wait_for(
            M.FriendHandleNotice, FriendHandleNotice, timeout=5, start=mark_c
        )
        self.assertEqual(notice_a.type, FriendHandleType.FriendHandleType_ADD)
        self.assertEqual(notice_a.target_player_id, alias_c)
        self.assertEqual(notice_c.type, FriendHandleType.FriendHandleType_ADD)
        self.assertEqual(notice_c.target_player_id, alias_a_on_c)

        entry_a = next(
            (x for x in self.friend_list(A).info if x.info.player_id == alias_c), None
        )
        self.assertIsNotNone(entry_a)
        self.assertEqual(entry_a.info.nick_name, "[cider]跨服丙")
        self.assertTrue(entry_a.info.is_online)
        entry_c = _wait_until(
            lambda: next(
                (
                    x
                    for x in self.friend_list(C).info
                    if x.info.player_id == alias_a_on_c and x.info.is_online
                ),
                None,
            ),
            description="C sees relayed A online",
        )
        self.assertIsNotNone(entry_c)
        self.assertEqual(entry_c.info.nick_name, "[aac]测试甲")
        self.assertTrue(entry_c.info.is_online)

        local_c = self.other_info(C, 3003)
        remote_c = self.other_info(A, alias_c)
        self.assertEqual(remote_c.status, OK)
        self.assertTrue(remote_c.other_info.is_online)
        left = PlayerBriefInfo()
        left.CopyFrom(local_c.other_info)
        left.player_id = 0
        right = PlayerBriefInfo()
        right.CopyFrom(remote_c.other_info)
        right.player_id = 0
        self.assertEqual(
            right.SerializeToString(deterministic=True),
            left.SerializeToString(deterministic=True),
        )

        rsp = C.request(
            M.ChangeSignReq, ChangeSignReq(sign="cider签名"), M.ChangeSignRsp, ChangeSignRsp
        )
        self.assertEqual(rsp.status, OK)
        time.sleep(0.3)
        remote_c = self.other_info(A, alias_c)
        self.assertEqual(remote_c.status, OK)
        self.assertEqual(remote_c.other_info.sign, "cider签名")

        # Two relay hops (A -> B -> C) for both directions of private chat.
        mark_c = C.mark()
        rsp = A.request(
            M.SendChatMsgReq,
            SendChatMsgReq(
                type=ChatChannelType.ChatChannel_Private,
                player_id=alias_c,
                text="多跳私聊 A到C",
            ),
            M.SendChatMsgRsp,
            SendChatMsgRsp,
        )
        self.assertEqual(rsp.status, OK)
        chat_c, _ = C.wait_for(
            M.ChatMsgNotice,
            ChatMsgNotice,
            lambda m: m.type == ChatChannelType.ChatChannel_Private
            and m.msg.text == "多跳私聊 A到C",
            timeout=5,
            start=mark_c,
        )
        self.assertEqual(chat_c.msg.player_id, alias_a_on_c)
        self.assertEqual(chat_c.msg.name, "测试甲")

        mark_a = A.mark()
        rsp = C.request(
            M.SendChatMsgReq,
            SendChatMsgReq(
                type=ChatChannelType.ChatChannel_Private,
                player_id=alias_a_on_c,
                text="多跳私聊 C到A",
            ),
            M.SendChatMsgRsp,
            SendChatMsgRsp,
        )
        self.assertEqual(rsp.status, OK)
        chat_a, _ = A.wait_for(
            M.ChatMsgNotice,
            ChatMsgNotice,
            lambda m: m.type == ChatChannelType.ChatChannel_Private
            and m.msg.text == "多跳私聊 C到A",
            timeout=5,
            start=mark_a,
        )
        self.assertEqual(chat_a.msg.player_id, alias_c)
        self.assertEqual(chat_a.msg.name, "跨服丙")


if __name__ == "__main__":
    unittest.main()
