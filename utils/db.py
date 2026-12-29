"""数据库封装和全部访问接口；表及索引定义见 db_schema。"""

import hashlib
import logging
import os
import pickle
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from functools import wraps

from config import Config
from proto.net_pb2 import (
    Character,
    EEquipType,
    EBagItemTag,
    ItemDetail,
    OutfitHideInfo,
    Quest,
    Achieve,
    QuestStatus,
    StatusCode,
    FriendStatus,
    MailBriefData,
    LifeBaseInfo,
    Chapter,
    MailContentType,
    Vector3,
)
from server import mp_team
from utils import activity_state, item_mgr as items_util, pb_create, refresh, supply_box, tutorial_state
from utils.db_schema import SCHEMA
from utils.res_loader import res

logger = logging.getLogger(__name__)

conn = None
db = None


class _PlayerLockState:
    __slots__ = ("readers", "writer", "depth", "waiters", "waiting_writers", "writer_queue")

    def __init__(self):
        self.readers = {}
        self.writer = None
        self.depth = 0
        self.waiters = 0
        self.waiting_writers = 0
        self.writer_queue = []


class _PlayerLockWaiter:
    """等待期间登记读写者；异常退出也清理登记，不吞异常。"""

    def __init__(self, manager, states=None, player_ids=(), read_only=False):
        self.manager = manager
        self.states = states
        self.player_ids = player_ids
        self.read_only = read_only

    def __enter__(self):
        if self.states is None:
            self.manager.waiting_saves += 1
        else:
            for state in self.states:
                state.waiters += 1
                if not self.read_only:
                    state.waiting_writers += 1
                    state.writer_queue.append(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.states is None:
            self.manager.waiting_saves -= 1
        else:
            for state in self.states:
                state.waiters -= 1
                if not self.read_only:
                    state.waiting_writers -= 1
                    state.writer_queue.remove(self)
            self.manager.discard_idle(self.player_ids)
        self.manager.condition.notify_all()


class _PlayerLockScope:
    def __init__(self, manager, player_ids, read_only=False):
        self.manager = manager
        self.player_ids = player_ids
        self.read_only = read_only

    def __enter__(self):
        self.manager.acquire(self.player_ids, self.read_only)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.manager.release(self.player_ids, self.read_only)


class _AllPlayerLockScope:
    def __init__(self, manager):
        self.manager = manager

    def __enter__(self):
        self.manager.acquire_all()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.manager.release_all()


class _PlayerLockManager:
    """按玩家可重入读写锁，写者按顺序等待；多玩家一次取得，保存独占全体。"""

    def __init__(self):
        self.condition = threading.Condition(threading.RLock())
        self.states = {}
        self.held = {}
        self.waiting_saves = 0
        self.saving_owner = None
        self.saving_depth = 0

    def scope(self, player_ids, read_only=False):
        ids = tuple(sorted({pid for pid in player_ids if pid > 0}))
        return _PlayerLockScope(self, ids, read_only)

    def all(self):
        return _AllPlayerLockScope(self)

    def discard_idle(self, player_ids):
        """调用方持有 condition；读写等待者退出前始终保留同一个锁对象。"""
        for pid in player_ids:
            state = self.states[pid]
            if not state.readers and state.writer is None and not state.waiters:
                del self.states[pid]

    def acquire(self, player_ids, read_only):
        if not player_ids:
            return
        owner = threading.get_ident()
        with self.condition:
            held = self.held.get(owner, {})
            if held and any(pid not in held for pid in player_ids):
                raise RuntimeError("declare all target players in the outer player scope")
            if not read_only and any(
                pid in held and not held[pid][1] for pid in player_ids
            ):
                raise RuntimeError("player read locks cannot be upgraded to write locks")
            states = []
            for pid in player_ids:
                state = self.states.get(pid)
                if state is None:
                    state = self.states[pid] = _PlayerLockState()
                states.append(state)
            with _PlayerLockWaiter(self, states, player_ids, read_only) as waiter:
                while (
                    (self.saving_owner is not None and self.saving_owner != owner)
                    or (self.waiting_saves and not held and self.saving_owner != owner)
                    or any(
                        (state.writer is not None and state.writer != owner)
                        or (not read_only and any(reader != owner for reader in state.readers))
                        # 新写者不能绕过已等待的写者；重入不排队，避免持锁等待自己。
                        or (not read_only and state.writer != owner
                            and state.writer_queue[0] is not waiter)
                        or (read_only and state.waiting_writers and pid not in held)
                        for pid, state in zip(player_ids, states)
                    )
                ):
                    self.condition.wait()
                held = self.held.setdefault(owner, {})
                for pid, state in zip(player_ids, states):
                    counts = held.setdefault(pid, [0, 0])
                    counts[0 if read_only else 1] += 1
                    if read_only:
                        state.readers[owner] = state.readers.get(owner, 0) + 1
                    else:
                        state.writer = owner
                        state.depth += 1

    def release(self, player_ids, read_only):
        if not player_ids:
            return
        owner = threading.get_ident()
        with self.condition:
            held = self.held[owner]
            for pid in reversed(player_ids):
                state = self.states[pid]
                counts = held[pid]
                counts[0 if read_only else 1] -= 1
                if read_only:
                    state.readers[owner] -= 1
                    if not state.readers[owner]:
                        del state.readers[owner]
                else:
                    state.depth -= 1
                    if not state.depth:
                        state.writer = None
                if not any(counts):
                    del held[pid]
            if not held:
                del self.held[owner]
            self.discard_idle(player_ids)
            self.condition.notify_all()

    def acquire_all(self):
        owner = threading.get_ident()
        with self.condition:
            if self.saving_owner == owner:
                self.saving_depth += 1
                return
            if owner in self.held:
                raise RuntimeError("save must run outside a player operation")
            with _PlayerLockWaiter(self):
                # 保存等待现有操作完整退出；期间允许它们重入自己的锁，
                # 但不启动新的操作，故不会漏掉保存快照期间创建的新玩家。
                while self.saving_owner is not None or self.held:
                    self.condition.wait()
                self.saving_owner = owner
                self.saving_depth = 1
                for state in self.states.values():
                    state.writer = owner
                    state.depth = 1

    def release_all(self):
        with self.condition:
            self.saving_depth -= 1
            if not self.saving_depth:
                for state in self.states.values():
                    state.writer = None
                    state.depth = 0
                self.saving_owner = None
                self.discard_idle(tuple(self.states))
                self.condition.notify_all()


_player_locks = _PlayerLockManager()


def player_scope(*player_ids, read_only=False):
    """业务锁先于领域锁和数据库锁取得；所有目标在最外层一次声明。"""
    return _player_locks.scope(player_ids, read_only)


def player_operation(callback):
    """完整执行以 player_id 为首参数的操作，包括其通知入队。"""
    @wraps(callback)
    def execute(player_id, *args, **kwargs):
        with player_scope(player_id):
            return callback(player_id, *args, **kwargs)
    return execute


def operation(callback):
    """组合操作统一交给当前 db_warp 执行；装饰时不绑定连接。"""

    @wraps(callback)
    def execute(*args, **kwargs):
        return db.run(callback, *args, **kwargs)

    return execute


class db_result:
    """已脱离 SQLite 游标的查询结果，保留调用方使用的取值接口。"""

    __slots__ = ("_rows", "_position", "rowcount", "columns")

    def __init__(self, rows, rowcount=-1, columns=()):
        self._rows = rows
        self._position = 0
        self.rowcount = rowcount
        self.columns = columns

    def fetchone(self):
        if self._position >= len(self._rows):
            return None
        row = self._rows[self._position]
        self._position += 1
        return row

    def fetchall(self):
        rows = self._rows[self._position :]
        self._position = len(self._rows)
        return rows


class db_warp:
    __slots__ = ("_conn", "_rw_lock", "_executor", "_ready", "_db_path", "_in_memory", "_mirror")

    def __init__(self, conn, max_workers=16):
        self._conn = conn
        # 保存目标属于已打开的连接，不能被之后的全局配置变更重定向。
        self._db_path = os.path.abspath(Config.DB_PATH)
        self._in_memory = Config.IN_MEMORY
        self._mirror = None
        # 完整载入、建表及内存态恢复成功后才允许保存。
        self._ready = False
        # SIGTERM可能打断同线程数据库操作，组合操作也会调用execute，必须可重入。
        self._rw_lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=max_workers)

    def execute(self, *args, **kwargs):
        with self._rw_lock:
            if self._conn is None:
                raise RuntimeError("database is closed")
            # execute 后的取值和游标释放同样会访问共享连接，必须一并持锁。
            # 不向 handler 暴露原始游标，避免锁外 fetch 与其他线程的 SQL 并发。
            with self._mirror.capture() if self._mirror is not None else nullcontext():
                with closing(self._conn.execute(*args, **kwargs)) as cur:
                    rows = cur.fetchall()
                    rowcount = cur.rowcount
                    columns = tuple(column[0] for column in cur.description) if cur.description else ()
                    return db_result(rows, rowcount, columns)

    def execute_console(self, statement):
        """控制台 SQL 等当前业务操作结束后执行，结果取完即释放全部锁。"""
        with _player_locks.all():
            return self.execute(statement)

    def run(self, operation, *args, **kwargs):
        """统一执行一次组合读改写；不触发 save 或快照，异常原样传播。"""
        with self._rw_lock:
            if self._conn is None:
                raise RuntimeError("database is closed")
            with self._mirror.capture() if self._mirror is not None else nullcontext():
                return operation(*args, **kwargs)

    def execute_values(self, prefix, rows, suffix="", parameters=()):
        """批量 VALUES；只在超出 SQLite 参数上限时拆批，统一持锁执行。"""
        rows = tuple(tuple(row) for row in rows)
        if not rows:
            return db_result([], 0)
        width = len(rows[0])
        if not width or any(len(row) != width for row in rows):
            raise ValueError("batch rows must have the same nonzero width")
        parameters = tuple(parameters)

        def execute_batches():
            batch_size = (
                self._conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
                - len(parameters)
            ) // width
            if batch_size < 1:
                raise ValueError("batch row exceeds SQLite parameter limit")
            group = "(" + ",".join("?" for _ in range(width)) + ")"
            result, affected = [], 0
            for start in range(0, len(rows), batch_size):
                batch = rows[start : start + batch_size]
                values = tuple(value for row in batch for value in row)
                current = self.execute(
                    prefix + ",".join(group for _ in batch) + suffix,
                    parameters + values,
                )
                result.extend(current.fetchall())
                affected += current.rowcount
            return db_result(result, affected)

        return self.run(execute_batches)

    def save(self):
        """仅由显式save或退出调用，先独占全部玩家，再锁库保存。"""
        with _player_locks.all(), self._rw_lock:
            if self._conn is None or not self._ready:
                return
            if self._mirror is not None:
                self._mirror.flush()
                return
            self._conn.commit()
            if self._in_memory:
                disk = sqlite3.connect(self._db_path, check_same_thread=False)
                self._conn.backup(disk)
                disk.commit()
                disk.close()

    def close(self):
        with _player_locks.all(), self._rw_lock:
            if self._conn is None:
                return
            if self._mirror is not None:
                if self._ready:
                    self._mirror.close()
                else:
                    self._mirror.abort()
            else:
                self.save()
            self._conn.close()
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._conn = None
            self._ready = False

    def execute_async(self, *args, **kwargs):
        return self._executor.submit(self.execute, *args, **kwargs)


def exit():
    global db, conn
    current = db
    if current is None:
        return
    current.close()
    if db is current:
        conn = None
        db = None


def save():
    current = db
    if current is not None:
        current.save()


def init():
    # 初始化数据库连接,仅主线程调用,无需加锁
    global db, conn
    if db is not None:
        raise RuntimeError("database is already initialized")
    os.makedirs(os.path.dirname(os.path.abspath(Config.DB_PATH)), exist_ok=True)
    if not os.path.exists(Config.DB_PATH):
        logger.warning("database not exists!")
    # 清理只关闭尚未就绪的连接，不保存；加载或恢复异常继续向上传播。
    with ExitStack() as cleanup:
        if Config.IN_MEMORY:
            with closing(sqlite3.connect(Config.DB_PATH, check_same_thread=False)) as disk:
                loaded = sqlite3.connect(":memory:", check_same_thread=False)
                cleanup.callback(loaded.close)
                disk.backup(loaded)
            loaded.execute("PRAGMA journal_mode = WAL;")
            loaded.execute("PRAGMA synchronous = OFF;")
            loaded.commit()
        else:
            loaded = sqlite3.connect(Config.DB_PATH, check_same_thread=False)
            cleanup.callback(loaded.close)
            loaded.execute("PRAGMA journal_mode = WAL;")
            loaded.commit()

        loaded.execute("PRAGMA foreign_keys = ON;")
        loaded.executescript(SCHEMA)
        current = db_warp(loaded)
        cleanup.callback(exit)
        conn, db = loaded, current
        if Config.IN_MEMORY and Config.IN_MEMORY_ASYNC_WRITE:
            from server.database_mirror import MemoryMirror

            current._mirror = MemoryMirror(
                loaded, current._db_path, SCHEMA,
                Config.IN_MEMORY_WRITE_QUEUE_LIMIT, Config.IN_MEMORY_WRITE_INTERVAL,
            )
        mp_team._restore()
        if current._mirror is not None:
            current._mirror.start()
        current._ready = True
        cleanup.pop_all()


def _quest_trackers(player_id):
    """任务追踪条目始终由资源配置及通用成就计数生成。"""
    return [
        quest.SerializeToString() for quest in activity_state.quest_trackers(player_id)
    ]


@player_operation
def init_player(player_id):
    """初始化新用户数据"""
    cur_time = int(time.time())
    player_name = ""
    player_unlock_data = (
        res.get("PlayerUnlock", {}).get("player_unlock", {}).get("datas", [])
    )
    all_unlock_func_ids = [item["i_d"] for item in player_unlock_data]
    unlock_func_ids = (
        all_unlock_func_ids
        if Config.SKIP_QUESTS
        else list(Config.INITIAL_UNLOCK_FUNCTIONS)
    )
    unlock_funcs = pickle.dumps(unlock_func_ids)

    team = pickle.dumps((101001, 0, 0))

    db.execute(
        """INSERT OR IGNORE INTO players
        (player_id, player_name, register_time, create_time, unlock_functions, team, level, exp, last_login_time)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            player_id,
            player_name,
            cur_time,
            cur_time,
            unlock_funcs,
            team,
            1 if not Config.SKIP_QUESTS else 50,
            0 if not Config.SKIP_QUESTS else items_util.experience(200),
            cur_time * 1000,
        ),
    )
    """
    # 初始化月卡
    db.execute(
        "INSERT OR IGNORE INTO month_card (player_id, over_due_time, reward_days) VALUES (?, ?, ?)",
        (player_id, 1744664399, 3),
    )
    """
    # 初始化花园
    db.execute("INSERT OR IGNORE INTO garden_info (player_id) VALUES (?)", (player_id,))

    # 初始化角色
    add_character(player_id, 101001)

    # 初始化必要物品
    initial_items = (
        {
            10: 150,
            11: 800,
            101: 500,
            102: 200,
            104: 1,
            5012011: 4,  # 鸡蛋拌饭原材料, 主线第一章第八话
            5011001: 6,
            5011018: 5,
        }
        if Config.SKIP_QUESTS
        else dict(Config.NEW_PLAYER_ITEMS)
    )
    if not Config.SKIP_QUESTS:
        from utils import stamina
        from utils.resource_config import global_int

        initial_items.update(stamina.caps(player_id))
        initial_items[global_int("Player_Default_Umbrella_ItemID")] = 1
    items_util.initialize_items(player_id, initial_items)
    _put_many(
        "achieve", ("player_id", "achieve_id"), ("achieve_blob",),
        ((player_id, row["i_d"], Achieve(achieve_id=row["i_d"]).SerializeToString())
         for row in res["Achieve"]["achieve"]["datas"] if row.get("i_d")),
    )
    quests = []

    # 跳过任务
    if Config.SKIP_QUESTS:
        for quest in res["Quest"]["quest"]["datas"]:
            if quest.get("new_type") in (2, 4):
                continue  # 地图事件及兼职由各自的持久化名额生成。
            tmp = Quest()
            tmp.quest_id = quest["i_d"]
            if quest.get("condition_set_group_i_d", 0):
                for condition in res["Quest"]["condition_set_group"]["datas"]:
                    if condition["i_d"] == quest["condition_set_group_i_d"]:
                        for condition_set in condition["quest_condition_set"]:
                            for achieve_condition_id in condition_set[
                                "achieve_condition_i_d"
                            ]:
                                tmp1 = tmp.conditions.add()
                                tmp1.condition_id = achieve_condition_id
                                # for achieve in res["Achieve"]["achieve"]["datas"]:
                                # if achieve["i_d"] == achieve_condition_id:
                                tmp1.status = QuestStatus.QuestStatus_Finish
                        break
            tmp.status = QuestStatus.QuestStatus_Finish
            tmp.bonus_times = 1
            quests.append((player_id, quest["i_d"], tmp.SerializeToString()))
    else:
        # 登录包已包含八个教学任务；正式主线100011仍在离开初始空间后接取。
        for quest_id in Config.INITIAL_QUEST_IDS:
            quest = pb_create.make_Quest(player_id, quest_id)
            quests.append((player_id, quest_id, quest.SerializeToString()))

    _put_many("quests", ("player_id", "quest_id"), ("quest_blob",), quests)

    # 初始化任务章节
    chapters = []
    for chapter in res["Story"]["story_chapter"]["datas"]:
        tmp = Chapter()
        tmp.chapter_id = chapter["i_d"]
        if Config.SKIP_QUESTS:
            for story in chapter["story_list"]:
                tmp.rewarded_story_ids.append(story)
            chapters.append((player_id, chapter["i_d"], tmp.SerializeToString()))
        # 对齐模式: 章节剧情均未领取, 由 ClaimQuestReward 按需创建
    _put_many("chapters", ("player_id", "chapter_id"), ("chapter_blob",), chapters)
    _put_many(
        "life_info", ("player_id", "life_type"), ("life_blob",),
        ((player_id, kind, LifeBaseInfo(life_type=kind, level=1).SerializeToString()) for kind in range(1, 7)),
    )
    _put_many(
        "bless_tree", ("player_id", "def_id"), ("tree_blob",),
        ((player_id, tree["i_d"], pickle.dumps([]))
         for tree in res["BlessingTree"]["blessing_tree_info"]["datas"]),
    )
    # 初始化空间收集物, 没有就是未收集

    # 一封欢迎邮件
    mail = make_welcome_mail()
    set_mail(player_id, mail.mail_id, mail.SerializeToString())
    tutorial_state.complete_all(player_id)


def make_welcome_mail(mail_id=1, items=None):
    """新号与抓包导入共用欢迎邮件文案；调用方可指定初始附件。"""
    mail = MailBriefData()
    mail.mail_id = mail_id
    mail.sender = "aac"
    mail.content_type = MailContentType.MailContentType_TEXT
    mail.send_time = int(time.time())
    mail.title = "of-ps"
    mail.content = 'This project is open source under the AGPL. Repository: <color=#66ccff><b><link="https://github.com/byzp/of-ps">https://github.com/byzp/of-ps</link></b></color>. If you find it useful, please give it a star.\n\n'
    mail.overdue_day = 3650
    for item_id, count in (((108, 1488891),) if items is None else items):
        tmp = mail.items.add()
        tmp.CopyFrom(items_util.base_item(item_id, count))
    return mail


def verify_sdk_user_info(user_id, login_token):
    if not login_token:
        return False
    cur = db.execute(
        "SELECT id, username, user_token FROM users WHERE id = ? AND user_token = ?",
        (
            user_id,
            login_token,
        ),
    )
    row = cur.fetchone()
    if row:
        return True
    return False


def _sdk_login_uid(account):
    """仅将 int32 范围内的 ASCII 十进制输入识别为 UID，超范围保留为账号文本。"""
    if not account.isascii() or not account.isdecimal():
        return None
    digits = account.lstrip("0") or "0"
    if len(digits) < 10 or (len(digits) == 10 and digits <= "2147483647"):
        return int(digits)
    return None


def _sdk_login_targets(account, *, players_only=False):
    """UID 优先，其次登录账号，最后唯一昵称；多条结果代表昵称有歧义。"""
    columns = "p.player_id,COALESCE(u.username,p.player_name),u.password,u.user_token"
    uid = _sdk_login_uid(account)
    if uid is not None:
        rows = db.execute(
            f"SELECT {columns} FROM players p LEFT JOIN users u ON u.id=p.player_id "
            "WHERE p.player_id=?", (uid,),
        ).fetchall()
        if rows:
            return rows
        if not players_only:
            rows = db.execute(
                "SELECT id,username,password,user_token FROM users WHERE id=?", (uid,),
            ).fetchall()
            if rows:
                return rows
    join = "JOIN players p ON p.player_id=u.id" if players_only else ""
    rows = db.execute(
        f"SELECT u.id,u.username,u.password,u.user_token FROM users u {join} WHERE u.username=?",
        (account,),
    ).fetchall()
    if rows:
        return rows
    return db.execute(
        f"SELECT {columns} FROM players p LEFT JOIN users u ON u.id=p.player_id "
        "WHERE p.player_name=? ORDER BY p.player_id LIMIT 2", (account,),
    ).fetchall()


def _available_sdk_username(name, user_id):
    name = name or str(user_id)
    if db.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
        name = f"{name}#{user_id}"
    while db.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
        name += "#"
    return name


def _authenticate_sdk_target(targets, password):
    """返回 (账号, 错误消息)；首次认领空密码，已有密码须匹配，令牌保持稳定。"""
    if not targets:
        return None, "Account does not exist."
    if len(targets) != 1:
        return None, "Player name is ambiguous. Please log in with your UID or account name."
    if not password:
        return None, "Enter a password."
    user_id, username, stored_password, token = targets[0]
    if not 0 < user_id <= 0x7FFFFFFF:
        return None, "Account UID is outside the int32 range. Please repair this account."
    if stored_password and stored_password != password:
        return None, "Incorrect password."
    token = token or secrets.token_hex(16)
    if stored_password is None:
        username = _available_sdk_username(username, user_id)
        db.execute(
            "INSERT INTO users(id,username,password,user_token) VALUES(?,?,?,?)",
            (user_id, username, password, token),
        )
    else:
        db.execute("UPDATE users SET password=?,user_token=? WHERE id=?",
                   (password, token, user_id))
    return {"id": user_id, "username": username, "user_token": token, "is_new": False}, None


def get_sdk_user_info(username, password, *, password_is_md5=False):
    """按 UID/账号/昵称登录或注册；失败返回 None，供原有调用方使用。"""
    return get_sdk_login_result(username, password, password_is_md5=password_is_md5)[0]


@operation
def get_sdk_login_result(username, password, *, password_is_md5=False):
    """返回 (账号, 错误消息)；不存在的 UID 报错，新字符串账号自动注册。"""
    if not username:
        return None, "Enter an account name, UID, or player name."
    if not password or not password.strip():
        return None, "Enter a password."
    if not password_is_md5:
        password = hashlib.md5(password.encode("utf-8")).hexdigest()
    targets = _sdk_login_targets(username)
    if targets:
        return _authenticate_sdk_target(targets, password)
    if _sdk_login_uid(username) is not None:
        return None, "Account does not exist."
    auth_token = secrets.token_hex(16)
    user_id = _next_sdk_user_id()
    db.execute("INSERT INTO users(id,username,password,user_token) VALUES(?,?,?,?)",
               (user_id, username, password, auth_token))
    return {"id": user_id, "username": username, "user_token": auth_token, "is_new": True}, None


def _next_sdk_user_id():
    """网页及 SDK 注册共用 UID 空间，避开尚无账号的导入玩家。"""
    from network.remote_link import claim_local_player_id
    return claim_local_player_id(get_local_identity_ids())


def get_phone_sdk_user_info(phone, password):
    """UID/昵称或手机号按密码登录或注册；失败返回 None。"""
    return get_phone_sdk_login_result(phone, password)[0]


@operation
def get_phone_sdk_login_result(phone, password):
    """验证码作为密码；手机号账号复用普通账号的注册、密码及令牌验证。"""
    if not phone:
        return None, "Enter a phone number, UID, or player name."
    if not password or not password.strip():
        return None, "Enter a password or verification code."
    targets = _sdk_login_targets(phone, players_only=True)
    if targets:
        return _authenticate_sdk_target(targets, hashlib.md5(password.encode("utf-8")).hexdigest())
    if _sdk_login_uid(phone) is not None or len(phone) != 11 or not phone.isascii() or not phone.isdecimal():
        return get_sdk_login_result(phone, password)
    return get_sdk_login_result(f"phone:{phone}", password)


def get_sdk_user_info_by_token(auth_token):
    """按非空 SDK 令牌查询现有账号；无匹配返回 None，不创建或更新用户。"""
    if not auth_token:
        return None
    row = db.execute(
        "SELECT id,username,user_token FROM users WHERE user_token=?", (auth_token,),
    ).fetchone()
    if row is None:
        return None
    return {"id": row[0], "username": row[1], "user_token": row[2], "is_new": False}


def get_user_id(sdk_id):
    return sdk_id


def get_player_id(user_id):
    with player_scope(user_id):
        return _get_player_id(user_id)


def _get_player_id(user_id):
    cur = db.execute("SELECT player_id FROM players WHERE player_id=?;", (user_id,))
    row = cur.fetchone()

    if row is None:
        init_player(user_id)

    return user_id


def get_players_info(player_index, info_name):
    """获取玩家信息"""
    if isinstance(player_index, int):
        cur = db.execute(
            f"SELECT {info_name} FROM players WHERE player_id=?", (player_index,)
        )
    else:
        cur = db.execute(
            f"SELECT {info_name} FROM players WHERE player_name=?", (player_index,)
        )
    row = cur.fetchone()
    if row:
        infos = []
        # 如果是BLOB类型字段，需要反序列化
        blob_fields = ["team", "unlock_functions"]
        info_fields = info_name.split(",")
        for i, info in enumerate(info_fields):
            if info in blob_fields:
                infos.append(pickle.loads(row[i]))
            elif info.strip() == "exp":
                infos.append(items_util.experience(row[i]))
            else:
                infos.append(row[i])
        return infos


def get_unlock_functions(player_id):
    """返回玩家已开启的功能 id 列表。"""
    row = get_players_info(player_id, "unlock_functions")
    if not row or row[0] is None:
        return []
    functions = row[0]
    if not isinstance(functions, (list, tuple, set)):
        raise TypeError("unlock_functions must be a sequence")
    return list(dict.fromkeys(functions))


def has_unlock_function(player_id, function_id):
    """判断玩家是否已开启指定功能。"""
    return function_id in get_unlock_functions(player_id)


def function_unlocked(player_id, function_id):
    """判断功能是否可用；skip 模式保留旧行为，视为全部开放。"""
    return Config.SKIP_QUESTS or has_unlock_function(player_id, function_id)


def require_function(session, rsp, msg_id, packet_id, function_id):
    """检查功能解锁状态并发送统一的未解锁响应。

    返回 True 表示可以继续处理；返回 False 时调用方必须立即 return。
    将门禁放在请求处理最前面，避免新手阶段提前写入功能状态或消耗资源。
    """
    if function_unlocked(session.player_id, function_id):
        return True

    rsp.status = StatusCode.StatusCode_FunctionUnlock
    session.send(msg_id, rsp, packet_id)
    return False


def add_unlock_functions(player_id, function_ids):
    """幂等加入功能并返回本次首次加入的 id。"""
    current = get_unlock_functions(player_id)
    known = set(current)
    added = []
    for function_id in function_ids:
        if not function_id or function_id in known:
            continue
        known.add(function_id)
        current.append(function_id)
        added.append(function_id)
    if added:
        set_players_info(player_id, "unlock_functions", current)
    return added


def get_player_name_exists(player_name):
    """检查数据库中是否已存在相同的玩家昵称"""
    cur = db.execute("SELECT COUNT(*) FROM players WHERE player_name=?", (player_name,))
    row = cur.fetchone()
    return row[0] > 0


def set_players_info(player_id, info_name, value):
    """设置玩家信息"""
    if info_name in ["team", "unlock_functions"]:
        value = pickle.dumps(value)
    elif info_name == "exp":
        value = items_util.experience(value)
    db.execute(
        f"UPDATE players SET {info_name}=? WHERE player_id=?", (value, player_id)
    )


def get_register_time(player_id):
    cur = db.execute(
        "SELECT register_time FROM players WHERE player_id=?", (player_id,)
    )
    row = cur.fetchone()
    return int(row[0] if row else int(time.time()))


def get_analysis_account_id(player_id):
    return str(player_id)


def get_SupplyBox_next_reward_time(player_id):
    return supply_box.next_reward_time(player_id)


def set_SupplyBox_next_reward_time(player_id, next_time):
    set_supply_box_next(player_id, next_time)


def get_garden_info(player_id):
    """返回花园信息；累计赞数只存于 garden_info.like_num，读取不写库。"""
    cur = db.execute(
        "SELECT like_num, access_num, furniture_num, furniture_limit_num, is_open "
        "FROM garden_info WHERE player_id=?",
        (player_id,),
    )
    row = cur.fetchone()
    if row:
        return int(row[0]), row[1], row[2], row[3], bool(row[4])
    return 0, 0, 0, 50000, True


def set_garden_info(
    player_id, like_num, access_num, furniture_num, furniture_limit_num, is_open
):
    db.execute(
        """INSERT INTO garden_info
        (player_id, like_num, access_num, furniture_num, furniture_limit_num, is_open)
        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(player_id) DO UPDATE SET
        like_num=excluded.like_num, access_num=excluded.access_num,
        furniture_num=excluded.furniture_num, furniture_limit_num=excluded.furniture_limit_num,
        is_open=excluded.is_open""",
        (
            player_id,
            like_num,
            access_num,
            furniture_num,
            furniture_limit_num,
            int(is_open),
        ),
    )


def get_stamina_recovery(player_id):
    return dict(_rows("stamina_recovery", ("item_id", "recover_time_ms"),
                      {"player_id": player_id}))


def set_stamina_recovery(player_id, item_id, recover_time_ms):
    _put("stamina_recovery", {"player_id": player_id, "item_id": item_id},
         {"recover_time_ms": recover_time_ms})


def get_characters(player_id, character_id=None) -> list:
    """获取玩家角色信息"""
    chrs = []
    if character_id:
        cur = db.execute(
            "SELECT character_blob FROM characters WHERE player_id=? AND character_id=?",
            (player_id, character_id),
        )
        row = cur.fetchone()
        if row:
            chrs.append(row[0])
        return chrs

    else:
        cur = db.execute(
            "SELECT character_blob FROM characters WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        for row in rows:
            chrs.append(row[0])
        return chrs


def set_character(player_id, character_id, character_blob):
    """更新玩家角色信息"""

    db.execute(
        "INSERT OR REPLACE INTO characters (player_id, character_id, character_blob) VALUES (?, ?, ?)",
        (player_id, character_id, character_blob),
    )


def get_item_detail(player_id, item_id=None, instance_id=None, table=None) -> list:
    """
    获取物品详情
    :param player_id: 玩家ID
    :param item_id: 物品ID（可选）
    :param instance_id: 实例ID（可选）
    :param table: 表名（"items" 或 "items_s"，默认为None表示两个表都查）
    :return: 物品详情列表或单个物品详情
    """
    if item_id:
        cur = db.execute(
            "SELECT item_detail_blob FROM items WHERE player_id=? AND item_id=?",
            (player_id, item_id),
        )
        row = cur.fetchone()
        if row:
            return items_util.normalize_blob(row[0])

    if instance_id:
        cur = db.execute(
            "SELECT item_detail_blob FROM items_s WHERE player_id=? AND instance_id=?",
            (player_id, instance_id),
        )
        row = cur.fetchone()
        if row:
            return items_util.normalize_blob(row[0])

    if table == "items":
        items = []
        cur = db.execute(
            "SELECT item_detail_blob FROM items WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                items.append(items_util.normalize_blob(row[0]))
        return items

    if table == "items_s":
        items = []
        cur = db.execute(
            "SELECT item_detail_blob FROM items_s WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                items.append(items_util.normalize_blob(row[0]))
        return items

    if not item_id and not instance_id:
        items = []
        cur = db.execute(
            "SELECT item_detail_blob FROM items WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                items.append(items_util.normalize_blob(row[0]))

        cur = db.execute(
            "SELECT item_detail_blob FROM items_s WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                items.append(items_util.normalize_blob(row[0]))
        return items


def set_item_detail(player_id, item_detail_blob, item_id=None, instance_id=None):
    # is_new是本次获得的提示，不是背包持久状态；更新/扣除/登录不得重放。
    detail = ItemDetail.FromString(item_detail_blob)
    items_util.normalize(detail)
    which = detail.main_item.WhichOneof("item")
    if (
        detail.main_item.item_id
        and which is not None
        and (which != "base_item" or detail.main_item.base_item.num > 0)
    ):
        try_claim(player_id, "got_ids", detail.main_item.item_id)
    detail.main_item.is_new = False
    item_detail_blob = detail.SerializeToString()
    if item_id:
        db.execute(
            "INSERT OR REPLACE INTO items (player_id, item_id, item_detail_blob) VALUES (?, ?, ?)",
            (player_id, item_id, item_detail_blob),
        )
    if instance_id:
        db.execute(
            "INSERT OR REPLACE INTO items_s (player_id, instance_id, item_detail_blob) VALUES (?, ?, ?)",
            (player_id, instance_id, item_detail_blob),
        )


def del_item_detail(
    player_id,
    instance_id,
):
    db.execute(
        "DELETE FROM items_s WHERE player_id=? AND instance_id=?",
        (
            player_id,
            instance_id,
        ),
    )


def delete_stack_items(player_id, item_ids):
    _delete_many("items", {"player_id": player_id}, ("item_id",),
                 ((item_id,) for item_id in item_ids))


def get_month_card_over_due_time(player_id):
    cur = db.execute(
        "SELECT over_due_time FROM month_card WHERE player_id=?", (player_id,)
    )
    row = cur.fetchone()
    return row[0] if row else 0


def set_month_card_over_due_time(player_id, over_due_time):
    db.execute(
        "INSERT INTO month_card (player_id, over_due_time) VALUES (?, ?) "
        "ON CONFLICT(player_id) DO UPDATE SET over_due_time=excluded.over_due_time",
        (player_id, over_due_time),
    )


def get_month_card_reward_days(player_id):
    cur = db.execute(
        "SELECT reward_days FROM month_card WHERE player_id=?", (player_id,)
    )
    row = cur.fetchone()
    return row[0] if row else 0


def set_month_card_reward_days(player_id, reward_days):
    db.execute(
        "UPDATE month_card SET reward_days=? WHERE player_id=?",
        (reward_days, player_id),
    )


def add_chat_message(player_id, chat_type, message):
    """向公共频道添加消息；公共记录由全服共享。"""
    append_chat_history(chat_type, message)


def get_character_achievement_lst(player_id, chr_id):
    for i in res["Character"]["character_achieve"]["datas"]:
        if i["i_d"] == chr_id:
            return i["achieve_info"]
    return None


@operation
def unlock_character_payment(player_id, character_id, pool_id, period):
    """统一持锁更新最新角色数据和该角色奖励组的购买次数。"""
    character = Character.FromString(get_characters(player_id, character_id)[0])
    character.is_unlock_payment = True
    set_character(player_id, character_id, character.SerializeToString())
    set_shop_purchase_count(player_id, pool_id, period, 1)
    return character


def get_friend_info(player_id, friend_id=None, info_name="*"):
    """获取好友信息"""
    if friend_id is not None:
        cur = db.execute(
            f"SELECT {info_name} FROM friend WHERE player_id=? AND friend_id=?",
            (player_id, friend_id),
        )
        row = cur.fetchone()
        if row:
            return row
        return [None]
    else:
        cur = db.execute(
            f"SELECT {info_name} FROM friend WHERE player_id=?",
            (player_id,),
        )
        friends = []
        rows = cur.fetchall()
        if rows:
            for row in rows:
                friends.append(row)
        return friends


def set_friend_info(player_id, friend_id, info_name, value):
    """设置好友信息"""
    db.execute(
        f"UPDATE friend SET {info_name}=? WHERE player_id=? AND friend_id=?",
        (value, player_id, friend_id),
    )


def init_friend(player_id, friend_id):
    """初始化好友关系"""
    db.execute(
        "INSERT OR IGNORE INTO friend (player_id, friend_id) VALUES (?, ?)",
        (player_id, friend_id),
    )
    db.execute(
        "INSERT OR IGNORE INTO friend (player_id, friend_id) VALUES (?, ?)",
        (friend_id, player_id),
    )


@operation
def accept_friend_request(player_id, friend_id):
    """原子确认收到的申请，双方关系同时变为好友；无申请时返回False。"""
    incoming = get_friend_info(player_id, friend_id, "friend_status")[0]
    outgoing = get_friend_info(friend_id, player_id, "friend_status")[0]
    if incoming != FriendStatus.FriendStatus_APPLY or outgoing == FriendStatus.FriendStatus_BLACK:
        return False
    init_friend(player_id, friend_id)
    set_friend_info(player_id, friend_id, "friend_status", FriendStatus.FriendStatus_FRIEND)
    set_friend_info(friend_id, player_id, "friend_status", FriendStatus.FriendStatus_FRIEND)
    return True


@operation
def request_friend(player_id, friend_id):
    """返回(响应状态, 是否已成为好友)；互相申请直接确认已有申请。"""
    incoming = get_friend_info(player_id, friend_id, "friend_status")[0]
    outgoing = get_friend_info(friend_id, player_id, "friend_status")[0]
    if FriendStatus.FriendStatus_BLACK in (incoming, outgoing):
        return StatusCode.StatusCode_FRIEND_BLACK, False
    if FriendStatus.FriendStatus_FRIEND in (incoming, outgoing):
        return StatusCode.StatusCode_FRIEND_EXIST, False
    if incoming == FriendStatus.FriendStatus_APPLY:
        accepted = accept_friend_request(player_id, friend_id)
        return StatusCode.StatusCode_OK, accepted
    if outgoing == FriendStatus.FriendStatus_APPLY:
        return StatusCode.StatusCode_FRIEND_APPLY_EXIST, False
    init_friend(player_id, friend_id)
    set_friend_info(friend_id, player_id, "friend_status", FriendStatus.FriendStatus_APPLY)
    return StatusCode.StatusCode_OK, False


def del_friend_info(
    player_id,
    friend_id,
):
    """删除好友关系"""
    db.execute(
        "DELETE FROM friend WHERE player_id=? AND friend_id=?",
        (
            player_id,
            friend_id,
        ),
    )


_CROSS_FRIEND_COLUMNS = (
    "player_id",
    "peer_server_uid",
    "peer_player_id",
    "peer_server_label",
    "peer_name",
    "friend_status",
    "alias",
    "friend_tag",
    "friend_intimacy",
    "friend_background",
    "peer_profile",
    "updated_at",
)

_CROSS_FRIEND_WRITABLE = frozenset(
    (
        "peer_server_label",
        "peer_name",
        "friend_status",
        "alias",
        "friend_tag",
        "friend_intimacy",
        "friend_background",
        "peer_profile",
    )
)


def _cross_friend_row(row):
    if row is None:
        return None
    data = dict(zip(_CROSS_FRIEND_COLUMNS, row))
    if isinstance(data.get("peer_profile"), memoryview):
        data["peer_profile"] = bytes(data["peer_profile"])
    return data


def get_cross_friend(player_id, server_uid, peer_id):
    """读取本服玩家对某个跨服玩家的关系；不存在返回 None。"""
    cur = db.execute(
        "SELECT " + ",".join(_CROSS_FRIEND_COLUMNS)
        + " FROM cross_friend WHERE player_id=? AND peer_server_uid=? AND peer_player_id=?",
        (player_id, server_uid, peer_id),
    )
    return _cross_friend_row(cur.fetchone())


def get_cross_friends(player_id):
    """读取本服玩家的全部跨服好友关系行（含各种状态）。"""
    cur = db.execute(
        "SELECT " + ",".join(_CROSS_FRIEND_COLUMNS)
        + " FROM cross_friend WHERE player_id=? ORDER BY peer_server_uid, peer_player_id",
        (player_id,),
    )
    return [_cross_friend_row(row) for row in cur.fetchall()]


@operation
def ensure_cross_friend(
    player_id,
    server_uid,
    peer_id,
    *,
    server_label="",
    peer_name="",
    profile=None,
):
    """创建跨服关系占位并刷新对方资料，不改变已有好友状态和备注。"""
    now = int(time.time())
    db.execute(
        "INSERT INTO cross_friend ("
        "player_id, peer_server_uid, peer_player_id, peer_server_label, peer_name, "
        "friend_status, peer_profile, updated_at"
        ") VALUES (?, ?, ?, ?, ?, 0, ?, ?) "
        "ON CONFLICT(player_id, peer_server_uid, peer_player_id) DO UPDATE SET "
        "peer_server_label=CASE WHEN excluded.peer_server_label<>'' "
        "THEN excluded.peer_server_label ELSE cross_friend.peer_server_label END, "
        "peer_name=CASE WHEN excluded.peer_name<>'' "
        "THEN excluded.peer_name ELSE cross_friend.peer_name END, "
        "peer_profile=COALESCE(excluded.peer_profile, cross_friend.peer_profile), "
        "updated_at=excluded.updated_at",
        (
            player_id,
            server_uid,
            peer_id,
            server_label or "",
            peer_name or "",
            bytes(profile) if profile is not None else None,
            now,
        ),
    )


@operation
def set_cross_friend_info(player_id, server_uid, peer_id, info_name, value):
    """更新跨服好友的单个字段；字段名做白名单校验。"""
    if info_name not in _CROSS_FRIEND_WRITABLE:
        raise ValueError(f"invalid cross_friend column: {info_name}")
    if isinstance(value, memoryview):
        value = bytes(value)
    db.execute(
        f"UPDATE cross_friend SET {info_name}=?, updated_at=? "
        "WHERE player_id=? AND peer_server_uid=? AND peer_player_id=?",
        (value, int(time.time()), player_id, server_uid, peer_id),
    )


def get_achieve(player_id, achieve_id):
    """成就列表"""
    cur = db.execute(
        "SELECT achieve_blob FROM achieve WHERE player_id=? AND achieve_id=?",
        (player_id, achieve_id),
    )
    row = cur.fetchone()
    if row:
        return row[0]
    return None


def set_achieve(player_id, achieve_id, achieve_blob):
    db.execute(
        "INSERT OR REPLACE INTO achieve (player_id, achieve_id, achieve_blob) VALUES (?, ?, ?)",
        (player_id, achieve_id, achieve_blob),
    )


def is_quest_completed(player_id, quest_id):
    """任务是否已完成过(链路2 领取过至少一次)。
    quest_id=0 等异常输入按未完成处理。"""
    if not quest_id:
        return False
    b = get_quest(player_id, quest_id)
    if not b or not isinstance(b, (bytes, bytearray)):
        return False

    q = Quest()
    q.ParseFromString(b)
    return q.complete_count >= 1


def get_quest(player_id=None, quest_id=None):
    if quest_id:
        cur = db.execute(
            "SELECT quest_blob FROM quests WHERE player_id=? AND quest_id=?",
            (player_id, quest_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
        return None
    else:
        quests = []
        cur = db.execute(
            "SELECT quest_blob FROM quests WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                quests.append(row[0])
        return quests


def delete_quest(player_id, quest_id):
    """删除指定任务，供日常任务跨日换组使用。"""
    db.execute(
        "DELETE FROM quests WHERE player_id=? AND quest_id=?", (player_id, quest_id)
    )


def set_quest(player_id, quest_id, quest_blob):
    db.execute(
        "INSERT OR REPLACE INTO quests (player_id, quest_id, quest_blob) VALUES (?, ?, ?)",
        (player_id, quest_id, quest_blob),
    )


def get_chapter(player_id, chapter_id=None):
    if chapter_id:
        cur = db.execute(
            "SELECT chapter_blob FROM chapters WHERE player_id=? AND chapter_id=?",
            (player_id, chapter_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
        return None
    else:
        chapters = []
        cur = db.execute(
            "SELECT chapter_blob FROM chapters WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                chapters.append(row[0])
        return chapters


def set_chapter(player_id, chapter_id, chapter_blob):
    db.execute(
        "INSERT OR REPLACE INTO chapters (player_id, chapter_id, chapter_blob) VALUES (?, ?, ?)",
        (player_id, chapter_id, chapter_blob),
    )


def get_treasure_box(player_id, box_id=None):
    if box_id or box_id == 0:  # 瓶中小径的宝箱为0
        cur = db.execute(
            "SELECT box_blob FROM treasure_box WHERE player_id=? AND box_id=?",
            (player_id, box_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    else:
        boxs = []
        cur = db.execute(
            "SELECT box_blob FROM treasure_box WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                boxs.append(row[0])
        return boxs


def get_treasure_box_records(player_id):
    cur = db.execute(
        "SELECT box_id, box_blob FROM treasure_box WHERE player_id=?",
        (player_id,),
    )
    return cur.fetchall()


def set_treasure_box(player_id, box_id, box_blob):
    db.execute(
        "INSERT OR REPLACE INTO treasure_box (player_id, box_id, box_blob) VALUES (?, ?, ?)",
        (player_id, box_id, box_blob),
    )


def delete_treasure_box(player_id, box_id):
    db.execute(
        "DELETE FROM treasure_box WHERE player_id=? AND box_id=?",
        (player_id, box_id),
    )


def get_life(player_id, life_index=None):
    """指定生活类型返回 protobuf bytes；未指定返回 {life_type: bytes}。"""
    if life_index is not None:
        row = db.execute(
            "SELECT life_blob FROM life_info WHERE player_id=? AND life_type=?",
            (player_id, life_index),
        ).fetchone()
        return row[0] if row else None
    rows = db.execute(
        "SELECT life_type, life_blob FROM life_info WHERE player_id=?", (player_id,)
    ).fetchall()
    return dict(rows)


def set_life(player_id, life_index, life_blob):
    db.execute(
        "INSERT INTO life_info (player_id, life_type, life_blob) VALUES (?, ?, ?) "
        "ON CONFLICT(player_id, life_type) DO UPDATE SET life_blob=excluded.life_blob",
        (player_id, life_index, life_blob),
    )


def get_mail(player_id, mail_id=None):
    if mail_id:
        cur = db.execute(
            "SELECT mail_blob FROM mail WHERE player_id=? AND mail_id=?",
            (player_id, mail_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    else:
        cur = db.execute(
            "SELECT mail_blob FROM mail WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        mails = []
        if rows:
            for row in rows:
                mails.append(row[0])
        return mails


def set_mail(player_id, mail_id, mail_blob):
    db.execute(
        "INSERT OR REPLACE INTO mail (player_id, mail_id, mail_blob) VALUES (?, ?, ?)",
        (player_id, mail_id, mail_blob),
    )


def del_mail(
    player_id,
    mail_id,
):
    db.execute(
        "DELETE FROM mail WHERE player_id=? AND mail_id=?",
        (
            player_id,
            mail_id,
        ),
    )


def get_instance_id(player_id, no_change=False):
    """单条 SQL 分配实例号；no_change 只查看下一号，不写入。"""
    if no_change:
        row = db.execute(
            "SELECT instance_id+1 FROM instance WHERE player_id=?", (player_id,)
        ).fetchone()
        return row[0] if row else 1
    return db.execute(
        "INSERT INTO instance(player_id,instance_id) VALUES(?,1) "
        "ON CONFLICT(player_id) DO UPDATE SET instance_id=instance_id+1 RETURNING instance_id",
        (player_id,),
    ).fetchone()[0]


def get_bless_tree(player_id, def_id=0):
    if def_id:
        cur = db.execute(
            "SELECT tree_blob FROM bless_tree WHERE player_id=? AND def_id=?",
            (player_id, def_id),
        )
        row = cur.fetchone()
        return pickle.loads(row[0]) if row else []
    else:
        cur = db.execute(
            "SELECT def_id,tree_blob FROM bless_tree WHERE player_id=? ",
            (player_id,),
        )
        rows = cur.fetchall()
        trees = {}
        if rows:
            for row in rows:
                trees[row[0]] = pickle.loads(row[1])
        return trees


def set_bless_tree(player_id, def_id, tree_ids: list):
    db.execute(
        "INSERT OR REPLACE INTO bless_tree (player_id, def_id, tree_blob) VALUES (?, ?, ?)",
        (player_id, def_id, pickle.dumps(tree_ids)),
    )


def get_ability_tree(player_id, scene_id=0):
    if scene_id:
        cur = db.execute(
            "SELECT tree_blob FROM ability_tree WHERE player_id=? AND scene_id=?",
            (player_id, scene_id),
        )
        row = cur.fetchone()
        return pickle.loads(row[0]) if row else []
    else:
        cur = db.execute(
            "SELECT scene_id,tree_blob FROM ability_tree WHERE player_id=? ",
            (player_id,),
        )
        rows = cur.fetchall()
        trees = {}
        if rows:
            for row in rows:
                trees[row[0]] = pickle.loads(row[1])
        return trees


def set_ability_tree(player_id, scene_id, tree_ids: list):
    db.execute(
        "INSERT OR REPLACE INTO ability_tree (player_id, scene_id, tree_blob) VALUES (?, ?, ?)",
        (player_id, scene_id, pickle.dumps(tree_ids)),
    )


def set_collection(player_id, item_id, collection_type, item_blob):
    db.execute(
        "INSERT OR REPLACE INTO collections (player_id, item_id, collection_type, item_blob) VALUES (?, ?, ?, ?)",
        (player_id, item_id, collection_type, item_blob),
    )


def get_collection(player_id, item_id=None):
    if item_id:
        cur = db.execute(
            "SELECT collection_type,item_blob FROM collections WHERE player_id=? AND item_id=?",
            (player_id, item_id),
        )
        row = cur.fetchone()
        if row:
            return row
    else:
        cur = db.execute(
            "SELECT collection_type,item_blob FROM collections WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        collections = []
        if rows:
            for row in rows:
                collections.append(row)
        return collections


def add_gacha_record(player_id, gacha_id, item_id):
    db.execute(
        """
        INSERT INTO gacha_record (player_id, gacha_id, item_id, gacha_time)
        VALUES (?, ?, ?, ?)
        """,
        (player_id, gacha_id, item_id, int(time.time())),
    )


def get_gacha_records(player_id, gacha_id, page=1, page_size=5):
    offset = (page - 1) * page_size
    cur = db.execute(
        """
        SELECT item_id, gacha_time
        FROM gacha_record
        WHERE player_id=? AND gacha_id=?
        ORDER BY gacha_time DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (player_id, gacha_id, page_size, offset),
    )
    return cur.fetchall()


def get_total_gacha_num(player_id, gacha_id):
    cur = db.execute(
        "SELECT COUNT(*) FROM gacha_record WHERE player_id=? AND gacha_id=?",
        (player_id, gacha_id),
    )
    return cur.fetchone()[0]


def set_gacha_guarantee(player_id, gacha_id, guarantee):
    db.execute(
        "INSERT INTO gacha_guarantee (player_id, gacha_id, guarantee) VALUES (?, ?, ?) ON CONFLICT(player_id,gacha_id) DO UPDATE SET guarantee=excluded.guarantee",
        (player_id, gacha_id, guarantee),
    )


def get_gacha_guarantee(player_id, gacha_id):
    cur = db.execute(
        "SELECT guarantee FROM gacha_guarantee WHERE player_id=? AND gacha_id=?",
        (player_id, gacha_id),
    )
    row = cur.fetchone()
    if row:
        return row[0]
    else:
        return 0


def set_furniture(scene_id, channel_id, player_id, furniture_id, furniture_detail_blob):
    db.execute(
        "INSERT OR REPLACE INTO furnitures (scene_id, channel_id, player_id, furniture_id, furniture_detail_blob) VALUES (?, ?, ?, ?, ?)",
        (scene_id, channel_id, player_id, furniture_id, furniture_detail_blob),
    )


def get_player_furnitures(player_id):
    """本人在所有场景的实际家具，不包含保存的布置方案。"""
    return db.execute(
        "SELECT * FROM furnitures WHERE player_id=?", (player_id,)
    ).fetchall()


def get_furniture(scene_id, channel_id, player_id=None, furniture_id=None):
    if not player_id and not furniture_id:
        cur = db.execute(
            "SELECT * FROM furnitures WHERE scene_id=? AND channel_id=?",
            (scene_id, channel_id),
        )
        rows = cur.fetchall()
        furnitures = []
        if rows:
            for row in rows:
                furnitures.append(row)
        return furnitures

    else:
        cur = db.execute(
            "SELECT * FROM furnitures WHERE scene_id=? AND channel_id=? AND player_id=? AND furniture_id=?",
            (scene_id, channel_id, player_id, furniture_id),
        )
        row = cur.fetchone()
        if row:
            return row


def del_furniture(scene_id, channel_id, player_id, furniture_id):
    db.execute(
        "DELETE FROM furnitures WHERE scene_id=? AND channel_id=? AND player_id=? AND furniture_id=?",
        (scene_id, channel_id, player_id, furniture_id),
    )


def get_area(player_id, scene_id, area_id=None) -> list:
    if area_id:
        cur = db.execute(
            "SELECT area_blob FROM areas WHERE player_id=? AND scene_id=? AND area_id=?",
            (player_id, scene_id, area_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    else:
        areas = []
        cur = db.execute(
            "SELECT area_blob FROM areas WHERE player_id=? AND scene_id=?",
            (player_id, scene_id),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                areas.append(row[0])
        return areas


def set_area(player_id, scene_id, area_id, area_blob):
    db.execute(
        "INSERT OR REPLACE INTO areas (player_id, scene_id, area_id, area_blob) VALUES (?, ?, ?, ?)",
        (player_id, scene_id, area_id, area_blob),
    )


def get_challenge(player_id, scene_id, challenge_id=None) -> list:
    if challenge_id:
        cur = db.execute(
            "SELECT challenge_blob FROM challenges WHERE player_id=? AND scene_id=? AND challenge_id=?",
            (player_id, scene_id, challenge_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    else:
        challenges = []
        cur = db.execute(
            "SELECT challenge_blob FROM challenges WHERE player_id=? AND scene_id=?",
            (player_id, scene_id),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                challenges.append(row[0])
        return challenges


def set_challenge(player_id, scene_id, challenge_id, challenge_blob):
    db.execute(
        "INSERT OR REPLACE INTO challenges (player_id, scene_id, challenge_id, challenge_blob) VALUES (?, ?, ?, ?)",
        (player_id, scene_id, challenge_id, challenge_blob),
    )


def get_dungeon(player_id, dungeon_id=None) -> list:
    """team在一个字段存储两位角色, 对应上下间"""
    if dungeon_id:
        cur = db.execute(
            "SELECT dungeon_blob FROM dungeons WHERE player_id=? AND dungeon_id=?",
            (player_id, dungeon_id),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    else:
        dungeons = {}
        cur = db.execute(
            "SELECT dungeon_id, dungeon_blob FROM dungeons WHERE player_id=?",
            (player_id,),
        )
        rows = cur.fetchall()
        if rows:
            for row in rows:
                dungeons[row[0]] = row[1]
        return dungeons


def set_dungeon(player_id, dungeon_id, dungeon_blob):
    db.execute(
        "INSERT OR REPLACE INTO dungeons (player_id, dungeon_id, dungeon_blob) VALUES (?, ?, ?)",
        (player_id, dungeon_id, dungeon_blob),
    )


def save_abyss_best_time(player_id, dungeon_id, bonus_type, time_ms):
    """单条 SQL 保留该难度的最短用时，返回本次是否刷新纪录。"""
    return db.execute(
        "INSERT INTO abyss_best_times VALUES(?,?,?,?) "
        "ON CONFLICT(player_id,dungeon_id,bonus_type) DO UPDATE "
        "SET best_time_ms=excluded.best_time_ms "
        "WHERE excluded.best_time_ms<best_time_ms RETURNING best_time_ms",
        (player_id, dungeon_id, bonus_type, time_ms),
    ).fetchone() is not None


def get_abyss_board(dungeon_ids, bonus_type, limit=50, *, max_times=None, require_complete=True):
    """按总用时排名；提供max_times时，未完成关卡按最长时间计入。"""
    ids = tuple(dict.fromkeys(dungeon_ids))
    if not ids:
        return []
    if max_times is not None:
        values = ",".join("(?,?)" for _ in ids)
        params = tuple(value for did in ids for value in (did, max_times[did]))
        having = " HAVING COUNT(*)=?" if require_complete else ""
        return db.execute(
            "WITH expected(dungeon_id,max_time) AS (VALUES " + values + ") "
            "SELECT b.player_id,(SELECT SUM(max_time) FROM expected)"
            "-SUM(e.max_time-MIN(b.best_time_ms,e.max_time)) AS total_time "
            "FROM abyss_best_times b JOIN expected e ON e.dungeon_id=b.dungeon_id "
            "WHERE b.bonus_type=? AND b.best_time_ms>0 GROUP BY b.player_id" + having +
            " ORDER BY total_time,b.player_id LIMIT ?",
            (*params, bonus_type, *((len(ids),) if require_complete else ()), limit),
        ).fetchall()
    return db.execute(
        "SELECT player_id,SUM(best_time_ms) FROM abyss_best_times "
        "WHERE bonus_type=? AND best_time_ms>0 AND dungeon_id IN (" + ",".join("?" for _ in ids) + ") "
        "GROUP BY player_id HAVING COUNT(*)=? "
        "ORDER BY SUM(best_time_ms),player_id LIMIT ?",
        (bonus_type, *ids, len(ids), limit),
    ).fetchall()


def get_abyss_best_times(player_id, dungeon_ids, bonus_type):
    return dict(db.execute_values(
        "SELECT dungeon_id,best_time_ms FROM abyss_best_times WHERE player_id=? AND bonus_type=? "
        "AND best_time_ms>0 AND dungeon_id IN (VALUES ",
        ((did,) for did in dict.fromkeys(dungeon_ids)), ")", (player_id, bonus_type),
    ).fetchall())


def get_player_hide_values(player_ids):
    return dict(db.execute_values(
        "SELECT player_id,hide_value FROM players WHERE player_id IN (VALUES ",
        ((pid,) for pid in dict.fromkeys(player_ids)), ")",
    ).fetchall())


def get_boss_rush_info(player_id, season_id):
    cur = db.execute(
        "SELECT info_blob FROM boss_rush_info WHERE player_id=? AND season_id=?",
        (player_id, season_id),
    )
    row = cur.fetchone()
    if row:
        return row[0]
    return None


def set_boss_rush_info(player_id, season_id, info_blob):
    db.execute(
        "INSERT INTO boss_rush_info (player_id, season_id, info_blob) VALUES (?, ?, ?) ON CONFLICT(player_id,season_id) DO UPDATE SET info_blob=excluded.info_blob",
        (player_id, season_id, info_blob),
    )


def get_boss_rush_season_records(season_id):
    return dict(db.execute(
        "SELECT player_id,info_blob FROM boss_rush_info WHERE season_id=? AND length(info_blob)>0",
        (season_id,),
    ).fetchall())


@operation
def add_character(player_id, character_id, c=None):
    """创建角色；已有角色原样返回，默认衣装不覆盖已有染色。"""
    return _add_character(player_id, character_id, c)


def _add_character(player_id, character_id, c=None):
    owned = get_characters(player_id, character_id)
    if owned:
        if c is None:
            c = Character()
        c.ParseFromString(owned[0])
        return c
    for i in res["Character"]["character"]["datas"]:
        if i["i_d"] == character_id:
            if c == None:
                c = Character()

            c.character_id = i["i_d"]
            c.level = 1
            c.max_level = 20
            c.exp = 0
            c.star = 0
            c.gather_weapon = 0

            t1 = c.equipment_presets.add()
            t1.preset_index = 0
            t1.weapon = 0

            t1.armors.add()
            t1.armors.add().equip_type = EEquipType.EEquipType_Chest
            t1.armors.add().equip_type = EEquipType.EEquipType_Hand
            t1.armors.add().equip_type = EEquipType.EEquipType_Shoes
            t1.posters.add()
            t1.posters.add().poster_index = 1
            t1.posters.add().poster_index = 2

            c.equipment_presets.add().preset_index = 1
            c.equipment_presets.add().preset_index = 2

            outfits = {}
            for preset_index in range(3):
                outfit = c.outfit_presets.add()
                outfit.hat = i.get("hat_i_d") or 0
                outfit.hair = i.get("hair_i_d") or 0
                outfit.clothes = i.get("cloth_i_d") or 0
                outfit.ornament = (i.get("orn_i_d") and i["orn_i_d"][0]) or 0
                outfit.preset_index = preset_index
                outfit.outfit_hide_info.CopyFrom(OutfitHideInfo())
                for outfit_id in (outfit.hat, outfit.hair, outfit.clothes, outfit.ornament):
                    if not outfit_id or outfit_id in outfits:
                        continue
                    item = ItemDetail()
                    item.main_item.item_tag = EBagItemTag.EBagItemTag_Fashion
                    item.main_item.item_id = outfit_id
                    item.main_item.outfit.outfit_id = outfit_id
                    item.main_item.outfit.dye_schemes.add().is_un_lock = True
                    outfits[outfit_id] = item.SerializeToString()
            # 已拥有衣装直接跳过，保留原有染色；三个预设只写一批。
            db.execute_values(
                "INSERT INTO items(player_id,item_id,item_detail_blob) VALUES ",
                ((player_id, oid, blob) for oid, blob in outfits.items()),
                " ON CONFLICT(player_id,item_id) DO NOTHING",
            )
            record_item_acquisitions(player_id, outfits)

            c.character_appearance.badge = 5000
            c.character_appearance.umbrella_id = 4050
            c.character_appearance.insect_net_instance_id = 1004001
            c.character_appearance.logging_axe_instance_id = 1002001
            c.character_appearance.water_bottle_instance_id = 1005001
            c.character_appearance.mining_hammer_instance_id = 1003001
            c.character_appearance.collection_gloves_instance_id = 1001001
            c.character_appearance.fishing_rod_instance_id = 1006001

            spells = i.get("spell_i_ds", [])
            ex_spells = i.get("ex_spell_i_ds", [])

            s = c.character_skill_list.add()
            s.skill_id = spells[0] if len(spells) > 0 else 0
            s.skill_level = 1

            s = c.character_skill_list.add()
            s.skill_id = spells[1] if len(spells) > 1 else 0
            s.skill_level = 1

            s = c.character_skill_list.add()
            s.skill_id = ex_spells[0] if len(ex_spells) > 0 else 0
            s.skill_level = 1

            default_weapon_id = i.get("default_weapon_i_d") or 1101104
            item = pb_create.make_item(default_weapon_id, 1, player_id, equipment_level=1)
            item.main_item.weapon.wearer_id = i["i_d"]
            instance_id = item.main_item.weapon.instance_id
            set_item_detail(
                player_id,
                item.SerializeToString(),
                None,
                instance_id,
            )
            c.equipment_presets[0].weapon = instance_id
            db.execute(
                "INSERT OR IGNORE INTO characters (player_id, character_id, character_blob) VALUES (?, ?, ?)",
                (player_id, i["i_d"], c.SerializeToString()),
            )
            return c


# ============ 领域状态 ============


def get_quest_trackers(player_id):
    return _quest_trackers(player_id)


def _story_chapter_map():
    """story_id -> (chapter_cfg, index) 映射"""
    m = {}
    for chapter in res["Story"]["story_chapter"]["datas"]:
        for sid in chapter.get("story_list", ()):
            m[sid] = chapter
    return m


def is_story_rewarded(player_id, story_id):
    """剧情奖励是否已领取(存在于任一章节的 rewarded_story_ids);
    章节外剧情(1000401~1000414/1000509/1000510 等)存于 0 号桶
    (get_chapter 对 chapter_id=0 走全量列表分支, 需单独扫描)"""
    chapter = _story_chapter_map().get(story_id)
    cid = chapter["i_d"] if chapter else 0
    if cid == 0:
        for b in get_chapter(player_id) or ():
            c = Chapter()
            c.ParseFromString(b)
            if c.chapter_id == 0:
                return story_id in c.rewarded_story_ids
        return False
    blob = get_chapter(player_id, cid)
    if not blob or not isinstance(blob, (bytes, bytearray)):
        return False
    c = Chapter()
    c.ParseFromString(blob)
    return story_id in c.rewarded_story_ids


def add_player_exp(player_id, amount):
    """兼容既有调用，经验道具统一由堆叠物品模块结算。"""
    return items_util.add_player_exp(player_id, amount)


# ============ 统一领奖去重(claimed_rewards 表) ============


def try_claim(player_id, system, key):
    """原子领取: 未领过则记录并返回 True, 已领过返回 False"""
    cur = db.execute(
        "INSERT OR IGNORE INTO claimed_rewards (player_id, system, key, claim_time)"
        " VALUES (?, ?, ?, ?)",
        (player_id, system, str(key), int(time.time())),
    )
    return cur.rowcount > 0


def rollback_claim(player_id, system, key):
    """撤销 try_claim 记录(校验失败时退还领取资格)"""
    cur = db.execute(
        "DELETE FROM claimed_rewards WHERE player_id=? AND system=? AND key=?",
        (player_id, system, str(key)),
    )
    return cur.rowcount > 0


def has_claimed(player_id, system, key):
    cur = db.execute(
        "SELECT 1 FROM claimed_rewards WHERE player_id=? AND system=? AND key=?",
        (player_id, system, str(key)),
    )
    return cur.fetchone() is not None


def get_claimed(player_id, system):
    """返回该系统下已领取的 key 列表(str)"""
    cur = db.execute(
        "SELECT key FROM claimed_rewards WHERE player_id=? AND system=?",
        (player_id, system),
    )
    return [row[0] for row in cur.fetchall()]


def del_claimed(player_id, system, key=None):
    """清除领取记录(每日重置类活动用)"""
    if key is None:
        db.execute(
            "DELETE FROM claimed_rewards WHERE player_id=? AND system=?",
            (player_id, system),
        )
    else:
        db.execute(
            "DELETE FROM claimed_rewards WHERE player_id=? AND system=? AND key=?",
            (player_id, system, str(key)),
        )


# ============ 照片分享(photo_shares 表) ============


def del_photo_share(share_code, player_id):
    """必须提供当前玩家ID并校验归属，返回是否删除。"""
    cur = db.execute(
        "DELETE FROM photo_shares WHERE share_code=? AND player_id=?",
        (share_code, player_id),
    )
    return cur.rowcount > 0


# ============ 兑换码(redeem_codes / redeem_code_uses 表) ============
# rewards 格式: "item_id:num,item_id:num,..."; 由 GM 命令/工具写入码库


def add_redeem_code(code, rewards, max_uses=0, expire_time=0, code_type="redeem"):
    db.execute(
        "INSERT INTO redeem_codes (code, code_type, rewards, max_uses, expire_time)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(code) DO UPDATE SET "
        "code_type=excluded.code_type, rewards=excluded.rewards, "
        "max_uses=excluded.max_uses, expire_time=excluded.expire_time",
        (code, code_type, rewards, max_uses, expire_time),
    )


@operation
def use_redeem_code(player_id, code, code_type=None):
    """原子核销兑换码。

    返回 (status, rewards_str):
    status: 0=成功, 1=码不存在/类型不符, 2=已过期, 3=次数用尽, 4=该玩家已用过
    """
    cur = db.execute(
        "SELECT code_type, rewards, max_uses, used, expire_time FROM redeem_codes WHERE code=?",
        (code,),
    )
    row = cur.fetchone()
    if not row or (code_type is not None and row[0] != code_type):
        return 1, ""
    ctype, rewards, max_uses, used, expire = row
    if expire and time.time() > expire:
        return 2, ""
    if max_uses and used >= max_uses:
        return 3, ""
    cur = db.execute(
        "INSERT OR IGNORE INTO redeem_code_uses (code, player_id, use_time) VALUES (?, ?, ?)",
        (code, player_id, int(time.time())),
    )
    if cur.rowcount == 0:
        return 4, ""
    db.execute("UPDATE redeem_codes SET used=used+1 WHERE code=?", (code,))
    return 0, rewards or ""


# ============ 活动通用: 发奖/扣道具/战令经验/转盘记录 ============


def grant_rewards(player_id, reward_list, rsp_rewards, pack_notice):
    """发放物品并写入回包与 PackNotice。

    reward_list: [(item_id, num), ...]
    rsp_rewards: Rsp 中的 repeated ItemDetail 字段(数量填本次新增量), 可为 None
    pack_notice: PackNotice(items 填发放后的总量)

    委托 utils/item_mgr.py 的统一物品入口。
    """
    items_util.grant_items(
        player_id, reward_list, rsp_items=rsp_rewards, pack_notice=pack_notice
    )


def consume_item(player_id, item_id, num, pack):
    """扣道具, 成功把扣后余量写入 pack 并返回 True。

    委托 utils/item_mgr.py 的统一物品入口。
    """
    return items_util.consume_items(player_id, [(item_id, num)], pack_notice=pack)


def _bp_level_exps(battle_pass_id):
    """该战令各级所需经验列表；表缺失返回 None。"""
    _tab = res.get("BattlePass")
    _tab = _tab.get("battle_pass") if isinstance(_tab, dict) else None
    _tab = _tab.get("datas") if isinstance(_tab, dict) else None
    for bp in _tab if isinstance(_tab, (list, tuple)) else ():
        if bp["i_d"] == activity_state.template_id(battle_pass_id):
            exps = [
                lv["exp"]
                for lv in bp.get("battle_pass_level_ups", ())
            ]
            return exps or None
    return None


def _bp_lv_from_total(battle_pass_id, total):
    exps = _bp_level_exps(battle_pass_id)
    if not exps:
        raise ValueError(f"BattlePass {battle_pass_id}: missing level experience")
    lv, rest = 0, total
    for need in exps:
        if need <= 0:
            raise ValueError(f"BattlePass {battle_pass_id}: level experience must be positive")
        if rest < need:
            break
        rest -= need
        lv += 1
    return lv, rest


def bp_add_exp(player_id, battle_pass_id, exp):
    """增加战令经验(持久化到 battle_pass_progress), 返回 (lv, total_exp, current_exp)"""
    if not _bp_level_exps(battle_pass_id):
        raise ValueError(f"BattlePass {battle_pass_id}: missing level experience")
    total = add_battle_pass_total(player_id, battle_pass_id, exp)
    lv, cur = _bp_lv_from_total(battle_pass_id, total)
    return lv, total, cur


def bp_get_exp(player_id, battle_pass_id):
    """读取战令经验, 返回 (lv, total_exp, current_exp)"""
    total = int(get_battle_pass_total(player_id, battle_pass_id) or 0)
    lv, cur = _bp_lv_from_total(battle_pass_id, total)
    return lv, total, cur


def add_turntable_record(player_id, activity_id, index, item_id, item_num, draw_time):
    """写入一条转盘抽奖记录"""
    db.execute(
        "INSERT INTO turntable_record"
        ' (player_id, activity_id, "index", item_id, item_num, draw_time)'
        " VALUES (?, ?, ?, ?, ?, ?)",
        (player_id, activity_id, index, item_id, item_num, draw_time),
    )


def get_turntable_records(player_id, activity_id, page=1, page_size=10):
    """分页查询转盘抽奖记录(最新在前), 返回 (records, total, total_page)。
    records: [(index, item_id, item_num, draw_time), ...]"""
    cur = db.execute(
        "SELECT COUNT(*) FROM turntable_record WHERE player_id=? AND activity_id=?",
        (player_id, activity_id),
    )
    total = cur.fetchone()[0]
    total_page = (total + page_size - 1) // page_size if page_size else 1
    offset = (page - 1) * page_size
    cur = db.execute(
        'SELECT "index", item_id, item_num, draw_time'
        " FROM turntable_record WHERE player_id=? AND activity_id=?"
        " ORDER BY draw_time DESC, id DESC LIMIT ? OFFSET ?",
        (player_id, activity_id, page_size, offset),
    )
    records = cur.fetchall()
    return records, total, total_page


def get_turntable_used_counts(player_id, activity_id):
    """返回该活动各格已抽次数 {index: count}, 用于 limit_num 校验"""
    cur = db.execute(
        'SELECT "index", COUNT(*) FROM turntable_record'
        ' WHERE player_id=? AND activity_id=? GROUP BY "index"',
        (player_id, activity_id),
    )
    return {row[0]: row[1] for row in cur.fetchall()}


def has_turntable_drawn(player_id, activity_id):
    """是否在该活动抽过奖(用于首抽判定)"""
    cur = db.execute(
        "SELECT 1 FROM turntable_record WHERE player_id=? AND activity_id=? LIMIT 1",
        (player_id, activity_id),
    )
    return cur.fetchone() is not None


# ============ 花园/探索/间隙/方案/点赞持久化 ============


@operation
def give_garden_like(player_id, target_player_id, limit=10):
    """串行更新点赞数据，返回 (剩余次数或None, 总赞数)。主人不存在时返回 (None, None)。"""
    row = db.execute(
        "SELECT 1 FROM players WHERE player_id=?", (target_player_id,)
    ).fetchone()
    if row is None:
        return None, None
    total = get_garden_info(target_player_id)[0]
    left = consume_like(player_id, target_player_id, limit)
    if left is None:
        return None, total
    total += 1
    db.execute(
        "INSERT INTO garden_info (player_id, like_num) VALUES (?, ?) "
        "ON CONFLICT(player_id) DO UPDATE SET like_num=excluded.like_num", (target_player_id, total)
    )
    add_like_record(target_player_id, player_id)
    return left, total


def get_player_ids():
    """全部已知玩家 id(榜单等跨玩家聚合用)"""
    cur = db.execute("SELECT player_id FROM players;")
    return [r[0] for r in cur.fetchall()]


def get_local_identity_ids():
    """本服已占用的账号和玩家 UID；互联别名只在内存中避让。"""
    return [r[0] for r in db.execute("SELECT id FROM users UNION SELECT player_id FROM players").fetchall()]


# ============ 领域状态访问（通过顶层 db 执行） ============


def _rows(table, columns, where):
    return db.execute(
        f"SELECT {','.join(columns)} FROM {table} WHERE "
        + " AND ".join(f"{key}=?" for key in where),
        tuple(where.values()),
    ).fetchall()


def _value(table, column, where, default=None):
    rows = _rows(table, (column,), where)
    return rows[0][0] if rows else default


def _put(table, keys, values):
    data = {**keys, **values}
    update = ",".join(f"{key}=excluded.{key}" for key in values)
    db.execute(
        f"INSERT INTO {table} ({','.join(data)}) VALUES ({','.join('?' for _ in data)}) "
        f"ON CONFLICT ({','.join(keys)}) DO "
        + (f"UPDATE SET {update}" if update else "NOTHING"),
        tuple(data.values()),
    )


def _put_many(table, key_columns, value_columns, rows):
    """按实际领域列批量写入，不做逐行查询或逐行执行。"""
    columns = (*key_columns, *value_columns)
    update = ",".join(f"{column}=excluded.{column}" for column in value_columns)
    return db.execute_values(
        f"INSERT INTO {table} ({','.join(columns)}) VALUES ",
        rows,
        f" ON CONFLICT ({','.join(key_columns)}) DO "
        + (f"UPDATE SET {update}" if update else "NOTHING"),
    )


def _delete_many(table, where, columns, identities):
    """按作用域及目标集合删除；空集合不执行 SQL。"""
    predicate = " AND ".join(f"{key}=?" for key in where)
    return db.execute_values(
        f"DELETE FROM {table} WHERE {predicate} AND ({','.join(columns)}) IN (VALUES ",
        dict.fromkeys(tuple(identity) for identity in identities),
        ")",
        tuple(where.values()),
    )


def _delete(table, where):
    db.execute(
        f"DELETE FROM {table} WHERE " + " AND ".join(f"{key}=?" for key in where),
        tuple(where.values()),
    )


def _add(table, keys, column, amount):
    data = {**keys, column: amount}
    return db.execute(
        f"INSERT INTO {table} ({','.join(data)}) VALUES ({','.join('?' for _ in data)}) "
        f"ON CONFLICT ({','.join(keys)}) DO UPDATE SET {column}={column}+excluded.{column} "
        f"RETURNING {column}",
        tuple(data.values()),
    ).fetchone()[0]


def get_phone_case(player_id):
    return _value("players", "phone_case", {"player_id": player_id}, 0)


def set_phone_case(player_id, value):
    db.execute(
        "UPDATE players SET phone_case=? WHERE player_id=?", (value, player_id)
    )


def get_rename_count(player_id):
    return _value("players", "rename_count", {"player_id": player_id}, 0)


def set_rename_count(player_id, value):
    db.execute(
        "UPDATE players SET rename_count=? WHERE player_id=?", (value, player_id)
    )


def get_ach_login_day(player_id):
    return _value("players", "last_ach_login_day", {"player_id": player_id}, None)


def set_ach_login_day(player_id, value):
    db.execute(
        "UPDATE players SET last_ach_login_day=? WHERE player_id=?", (value, player_id)
    )


def get_supply_box_next(player_id):
    return _value("players", "supply_box_next", {"player_id": player_id}, None)


def set_supply_box_next(player_id, value):
    db.execute(
        "UPDATE players SET supply_box_next=? WHERE player_id=?", (value, player_id)
    )


def get_game_coin_recover_time(player_id):
    return _value("players", "game_coin_recover_ts", {"player_id": player_id}, None)


def set_game_coin_recover_time(player_id, value):
    db.execute(
        "UPDATE players SET game_coin_recover_ts=? WHERE player_id=?",
        (value, player_id),
    )


def get_hot_channel_skip(player_id):
    return _value("players", "hot_channel_skip", {"player_id": player_id}, 0)


def set_hot_channel_skip(player_id, value):
    db.execute(
        "UPDATE players SET hot_channel_skip=? WHERE player_id=?", (value, player_id)
    )


def get_selected_colorant(player_id):
    return _value("players", "selected_colorant", {"player_id": player_id}, 0)


def set_selected_colorant(player_id, value):
    db.execute(
        "UPDATE players SET selected_colorant=? WHERE player_id=?", (value, player_id)
    )


def get_dye_guarantee(player_id):
    return _value("players", "dye_guarantee", {"player_id": player_id}, 0)


def set_dye_guarantee(player_id, value):
    db.execute(
        "UPDATE players SET dye_guarantee=? WHERE player_id=?", (value, player_id)
    )


def next_drop_index(player_id):
    row = db.execute(
        "UPDATE players SET drop_sequence=drop_sequence+1 WHERE player_id=? RETURNING drop_sequence",
        (player_id,),
    ).fetchone()
    return row[0] if row else None


def next_dynamic_chest_index(player_id):
    row = db.execute(
        "UPDATE players SET dynamic_chest_sequence=dynamic_chest_sequence+1 WHERE player_id=? RETURNING dynamic_chest_sequence",
        (player_id,),
    ).fetchone()
    return row[0] if row else None


def get_ability_level(player_id, ability_id):
    return _value(
        "player_abilities",
        "level",
        {"player_id": player_id, "ability_id": ability_id},
        None,
    )


def set_ability_level(player_id, ability_id, value):
    _put(
        "player_abilities",
        {"player_id": player_id, "ability_id": ability_id},
        {"level": value},
    )


def get_archaeology_count(player_id, reward_pool_id):
    return _value(
        "archaeology_progress",
        "count",
        {"player_id": player_id, "reward_pool_id": reward_pool_id},
        0,
    )


def set_archaeology_count(player_id, reward_pool_id, value):
    _put(
        "archaeology_progress",
        {"player_id": player_id, "reward_pool_id": reward_pool_id},
        {"count": value},
    )


def add_archaeology_count(player_id, reward_pool_id, amount=1):
    return _add(
        "archaeology_progress",
        {"player_id": player_id, "reward_pool_id": reward_pool_id},
        "count",
        amount,
    )


def get_scope_count(player_id, metric, scope_id):
    return _value(
        "achievement_scope_counts",
        "count",
        {"player_id": player_id, "metric": metric, "scope_id": scope_id},
        0,
    )


def set_scope_count(player_id, metric, scope_id, value):
    _put(
        "achievement_scope_counts",
        {"player_id": player_id, "metric": metric, "scope_id": scope_id},
        {"count": value},
    )


def add_scope_count(player_id, metric, scope_id, amount=1):
    return _add(
        "achievement_scope_counts",
        {"player_id": player_id, "metric": metric, "scope_id": scope_id},
        "count",
        amount,
    )


def get_activity_baseline(player_id, condition_id, period):
    return _value(
        "activity_counter_baselines",
        "baseline",
        {"player_id": player_id, "condition_id": condition_id, "period": period},
        None,
    )


def set_activity_baseline(player_id, condition_id, period, value):
    _put(
        "activity_counter_baselines",
        {"player_id": player_id, "condition_id": condition_id, "period": period},
        {"baseline": value},
    )


def get_battle_pass_total(player_id, battle_pass_id):
    return _value(
        "battle_pass_progress",
        "total_exp",
        {"player_id": player_id, "battle_pass_id": battle_pass_id},
        0,
    )


def set_battle_pass_total(player_id, battle_pass_id, value):
    _put(
        "battle_pass_progress",
        {"player_id": player_id, "battle_pass_id": battle_pass_id},
        {"total_exp": value},
    )


def add_battle_pass_total(player_id, battle_pass_id, amount=1):
    return _add(
        "battle_pass_progress",
        {"player_id": player_id, "battle_pass_id": battle_pass_id},
        "total_exp",
        amount,
    )


def get_battle_pass_week_exp(player_id, week):
    return _value(
        "battle_pass_weekly", "exp", {"player_id": player_id, "week": week}, 0
    )


def set_battle_pass_week_exp(player_id, week, value):
    _put("battle_pass_weekly", {"player_id": player_id, "week": week}, {"exp": value})


def add_battle_pass_week_exp(player_id, week, amount=1):
    return _add(
        "battle_pass_weekly", {"player_id": player_id, "week": week}, "exp", amount
    )


def get_purchase_count(player_id, resource, day):
    return _value(
        "purchase_counts",
        "count",
        {"player_id": player_id, "resource": resource, "day": day},
        0,
    )


def set_purchase_count(player_id, resource, day, value):
    _put(
        "purchase_counts",
        {"player_id": player_id, "resource": resource, "day": day},
        {"count": value},
    )


def add_purchase_count(player_id, resource, day, amount=1):
    return _add(
        "purchase_counts",
        {"player_id": player_id, "resource": resource, "day": day},
        "count",
        amount,
    )


def get_daily_exchange_count(player_id, day):
    return _value(
        "daily_exchange_counts", "count", {"player_id": player_id, "day": day}, 0
    )


def set_daily_exchange_count(player_id, day, value):
    _put(
        "daily_exchange_counts", {"player_id": player_id, "day": day}, {"count": value}
    )


def add_daily_exchange_count(player_id, day, amount=1):
    return _add(
        "daily_exchange_counts", {"player_id": player_id, "day": day}, "count", amount
    )


def get_gather_count(player_id, collection_type, day):
    return _value(
        "gather_counts",
        "count",
        {"player_id": player_id, "collection_type": collection_type, "day": day},
        0,
    )


def set_gather_count(player_id, collection_type, day, value):
    _put(
        "gather_counts",
        {"player_id": player_id, "collection_type": collection_type, "day": day},
        {"count": value},
    )


def add_gather_count(player_id, collection_type, day, amount=1):
    return _add(
        "gather_counts",
        {"player_id": player_id, "collection_type": collection_type, "day": day},
        "count",
        amount,
    )


def get_shop_purchase_count(player_id, pool_id, period):
    return _value(
        "shop_purchase_counts",
        "count",
        {"player_id": player_id, "pool_id": pool_id, "period": period},
        0,
    )


def set_shop_purchase_count(player_id, pool_id, period, value):
    _put(
        "shop_purchase_counts",
        {"player_id": player_id, "pool_id": pool_id, "period": period},
        {"count": value},
    )


def add_shop_purchase_count(player_id, pool_id, period, amount=1):
    return _add(
        "shop_purchase_counts",
        {"player_id": player_id, "pool_id": pool_id, "period": period},
        "count",
        amount,
    )


def get_intimacy_daily_count(player_id, friend_id, day):
    return _value(
        "intimacy_daily",
        "count",
        {"player_id": player_id, "friend_id": friend_id, "day": day},
        0,
    )


def set_intimacy_daily_count(player_id, friend_id, day, value):
    _put(
        "intimacy_daily",
        {"player_id": player_id, "friend_id": friend_id, "day": day},
        {"count": value},
    )


def add_intimacy_daily_count(player_id, friend_id, day, amount=1):
    return _add(
        "intimacy_daily",
        {"player_id": player_id, "friend_id": friend_id, "day": day},
        "count",
        amount,
    )


def get_life_craft_count(player_id, life_type, item_id):
    return _value(
        "life_craft_counts",
        "count",
        {"player_id": player_id, "life_type": life_type, "item_id": item_id},
        0,
    )


def set_life_craft_count(player_id, life_type, item_id, value):
    _put(
        "life_craft_counts",
        {"player_id": player_id, "life_type": life_type, "item_id": item_id},
        {"count": value},
    )


def add_life_craft_count(player_id, life_type, item_id, amount=1):
    return _add(
        "life_craft_counts",
        {"player_id": player_id, "life_type": life_type, "item_id": item_id},
        "count",
        amount,
    )


def get_archive_entry(player_id, archive_key):
    return _value(
        "archive_entries",
        "archive_value",
        {"player_id": player_id, "archive_key": archive_key},
        None,
    )


def set_archive_entry(player_id, archive_key, value):
    _put(
        "archive_entries",
        {"player_id": player_id, "archive_key": archive_key},
        {"archive_value": value},
    )


def get_activity_wish(player_id, activity_id):
    return _value(
        "activity_wishes",
        "text",
        {"player_id": player_id, "activity_id": activity_id},
        "",
    )


def set_activity_wish(player_id, activity_id, value):
    _put(
        "activity_wishes",
        {"player_id": player_id, "activity_id": activity_id},
        {"text": value},
    )


def get_dynamic_chest(player_id, chest_index):
    return _value(
        "dynamic_chests",
        "box_id",
        {"player_id": player_id, "chest_index": chest_index},
        None,
    )


def set_dynamic_chest(player_id, chest_index, value):
    _put(
        "dynamic_chests",
        {"player_id": player_id, "chest_index": chest_index},
        {"box_id": value},
    )


def get_dungeon_multiple(player_id, dungeon_id):
    return _value(
        "dungeon_preferences",
        "multiple",
        {"player_id": player_id, "dungeon_id": dungeon_id},
        1,
    )


def set_dungeon_multiple(player_id, dungeon_id, value):
    _put(
        "dungeon_preferences",
        {"player_id": player_id, "dungeon_id": dungeon_id},
        {"multiple": value},
    )


def get_gacha_four_count(player_id, gacha_id):
    return _value(
        "gacha_guarantee",
        "four_count",
        {"player_id": player_id, "gacha_id": gacha_id},
        0,
    )


def set_gacha_four_count(player_id, gacha_id, value):
    _put(
        "gacha_guarantee",
        {"player_id": player_id, "gacha_id": gacha_id},
        {"four_count": value},
    )


def get_gacha_up_guaranteed(player_id, gacha_id):
    return _value(
        "gacha_guarantee",
        "up_guaranteed",
        {"player_id": player_id, "gacha_id": gacha_id},
        0,
    )


def set_gacha_up_guaranteed(player_id, gacha_id, value):
    _put(
        "gacha_guarantee",
        {"player_id": player_id, "gacha_id": gacha_id},
        {"up_guaranteed": value},
    )


def get_gacha_chosen_pool(player_id, gacha_id):
    return _value(
        "gacha_selections",
        "chosen_pool",
        {"player_id": player_id, "gacha_id": gacha_id},
        None,
    )


def set_gacha_chosen_pool(player_id, gacha_id, value):
    _put(
        "gacha_selections",
        {"player_id": player_id, "gacha_id": gacha_id},
        {"chosen_pool": value},
    )


def get_month_card_claim_day(player_id):
    return _value("month_card", "last_claim_day", {"player_id": player_id}, None)


def set_month_card_claim_day(player_id, value):
    _put("month_card", {"player_id": player_id}, {"last_claim_day": value})


def get_boss_rush_start(player_id, season_id):
    return _value(
        "boss_rush_info",
        "battle_start_time",
        {"player_id": player_id, "season_id": season_id},
        0,
    )


@operation
def set_boss_rush_start(player_id, season_id, value):
    _put(
        "boss_rush_info",
        {"player_id": player_id, "season_id": season_id},
        {"battle_start_time": value},
    )


def get_boss_rush_battle(player_id, season_id):
    return _value(
        "boss_rush_info",
        "battle_blob",
        {"player_id": player_id, "season_id": season_id},
        None,
    )


@operation
def set_boss_rush_battle(player_id, season_id, value):
    _put(
        "boss_rush_info",
        {"player_id": player_id, "season_id": season_id},
        {"battle_blob": value},
    )


def has_achievement_complete(player_id, achieve_id):
    return bool(
        _rows(
            "achievement_completions",
            ("achieve_id",),
            {"player_id": player_id, "achieve_id": achieve_id},
        )
    )


def mark_achievement_complete(player_id, achieve_id):
    """保留首次达成的秒级时间；重复登记不改变完成时间。"""
    finish_time = int(time.time())
    db.execute(
        "INSERT INTO achievement_completions(player_id,achieve_id,finish_time) VALUES(?,?,?) "
        "ON CONFLICT(player_id,achieve_id) DO NOTHING",
        (player_id, achieve_id, finish_time),
    )
    return finish_time


def get_achievement_finish_times(player_id, achieve_ids):
    return dict(db.execute_values(
        "SELECT achieve_id,finish_time FROM achievement_completions WHERE player_id=? "
        "AND achieve_id IN (VALUES ",
        ((aid,) for aid in dict.fromkeys(achieve_ids)), ")", (player_id,),
    ).fetchall())


def clear_achievement_complete(player_id, achieve_id):
    _delete(
        "achievement_completions", {"player_id": player_id, "achieve_id": achieve_id}
    )


def has_flag_battle(player_id, battle_id):
    return bool(
        _rows(
            "flag_battles",
            ("battle_id",),
            {"player_id": player_id, "battle_id": battle_id},
        )
    )


def mark_flag_battle(player_id, battle_id):
    _put("flag_battles", {"player_id": player_id, "battle_id": battle_id}, {})


def clear_flag_battle(player_id, battle_id):
    _delete("flag_battles", {"player_id": player_id, "battle_id": battle_id})


def get_completed_riddles(player_id):
    return {row[0] for row in _rows(
        "riddle_progress", ("riddle_id",), {"player_id": player_id, "completed": 1}
    )}


def has_riddle_complete(player_id, riddle_id):
    return bool(
        _rows(
            "riddle_progress",
            ("riddle_id",),
            {"player_id": player_id, "riddle_id": riddle_id},
        )
    )


def mark_riddle_complete(player_id, riddle_id):
    _put(
        "riddle_progress",
        {"player_id": player_id, "riddle_id": riddle_id},
        {"completed": 1},
    )


def clear_riddle_complete(player_id, riddle_id):
    _delete("riddle_progress", {"player_id": player_id, "riddle_id": riddle_id})


def get_ability_levels(player_id):
    return dict(
        _rows("player_abilities", ("ability_id", "level"), {"player_id": player_id})
    )


def unlock_abilities(player_id, ability_ids):
    """批量登记新解锁的0级能力，已有等级不覆盖，返回本次新增ID。"""
    return [row[0] for row in db.execute_values(
        "INSERT INTO player_abilities(player_id,ability_id,level) VALUES ",
        ((player_id, aid, 0) for aid in dict.fromkeys(ability_ids)),
        " ON CONFLICT(player_id,ability_id) DO NOTHING RETURNING ability_id",
    ).fetchall()]


def get_stack_items(player_id, item_ids):
    """按模板集合一次读取堆叠物品，避免按每项能力逐条查询库存。"""
    return {item_id: items_util.normalize_blob(blob) for item_id, blob in db.execute_values(
        "SELECT item_id,item_detail_blob FROM items WHERE player_id=? AND item_id IN (VALUES ",
        ((iid,) for iid in dict.fromkeys(item_ids)), ")", parameters=(player_id,),
    ).fetchall()}


def get_archaeology_counts(player_id):
    return dict(
        _rows(
            "archaeology_progress",
            ("reward_pool_id", "count"),
            {"player_id": player_id},
        )
    )


def get_life_craft_counts(player_id, life_type):
    return dict(
        _rows(
            "life_craft_counts",
            ("item_id", "count"),
            {"player_id": player_id, "life_type": life_type},
        )
    )


def get_dynamic_chests(player_id):
    return dict(
        _rows("dynamic_chests", ("chest_index", "box_id"), {"player_id": player_id})
    )


def get_collectibles(player_id, kind):
    return {
        row[0]
        for row in _rows(
            "player_collectibles",
            ("collectible_id",),
            {"player_id": player_id, "kind": kind},
        )
    }


def add_collectible(player_id, kind, collectible_id):
    _put(
        "player_collectibles",
        {"player_id": player_id, "kind": kind, "collectible_id": collectible_id},
        {},
    )


def get_emotion_moon_interactions(player_id, day):
    return {row[0] for row in _rows("emotion_moon_daily", ("moon_id",), {"player_id": player_id, "day": day})}


def mark_emotion_moon_interacted(player_id, day, moon_id):
    _put("emotion_moon_daily", {"player_id": player_id, "day": day, "moon_id": moon_id}, {})


def get_flags(player_id, kind):
    return {
        row[0]
        for row in _rows(
            "player_flags", ("flag_id",), {"player_id": player_id, "kind": kind}
        )
    }


def add_flags(player_id, kind, flag_ids):
    _put_many(
        "player_flags", ("player_id", "kind", "flag_id"), (),
        ((player_id, kind, flag_id) for flag_id in flag_ids),
    )


def get_actions(player_id):
    """学习动作永久保留；旧列名 expire_time 仅保存学习时间，不判断过期。"""
    return dict(db.execute(
        "SELECT action_id,expire_time FROM player_actions WHERE player_id=?",
        (player_id,),
    ).fetchall())


@operation
def learn_action(player_id, action_id):
    """记录不可传授的学习动作；正式获取的动作不再添加学习标记。"""
    if has_claimed(player_id, "action_unlock", action_id):
        return None
    learned_time = int(time.time() * 1000)
    db.execute(
        "INSERT INTO player_actions VALUES(?,?,?) ON CONFLICT(player_id,action_id) DO NOTHING",
        (player_id, action_id, learned_time),
    )
    return get_actions(player_id)[action_id]


@operation
def unlock_action(player_id, action_id):
    """正式获取动作并清除学习标记，返回是否首次正式获取。"""
    is_new = try_claim(player_id, "action_unlock", action_id)
    db.execute(
        "DELETE FROM player_actions WHERE player_id=? AND action_id=?",
        (player_id, action_id),
    )
    return is_new


def record_tutorial(player_id, tutorial_id):
    return _add(
        "player_tutorials",
        {"player_id": player_id, "tutorial_id": tutorial_id},
        "count",
        1,
    )


def complete_tutorials(player_id, tutorial_ids):
    db.execute_values(
        "INSERT INTO player_tutorials(player_id,tutorial_id,count) VALUES ",
        ((player_id, tutorial_id, 1) for tutorial_id in tutorial_ids),
        " ON CONFLICT(player_id,tutorial_id) DO UPDATE SET count=1 WHERE count<1",
    )


def get_tutorial_count(player_id, tutorial_id):
    return _value(
        "player_tutorials",
        "count",
        {"player_id": player_id, "tutorial_id": tutorial_id},
        0,
    )


def get_tutorial_ids(player_id):
    return [row[0] for row in _rows("player_tutorials", ("tutorial_id",), {"player_id": player_id})]


def get_unlocked_world_levels(player_id):
    return [row[0] for row in db.execute(
        "SELECT world_level FROM player_world_levels WHERE player_id=? ORDER BY world_level",
        (player_id,),
    ).fetchall()]


@operation
def unlock_world_level(player_id, world_level):
    """只记录已解锁等级；当前等级由ChangeWorldLevel请求单独切换。"""
    _put("player_world_levels", {"player_id": player_id, "world_level": world_level}, {})


def add_unlocked_world_levels(player_id, levels):
    _put_many(
        "player_world_levels", ("player_id", "world_level"), (),
        ((player_id, level) for level in sorted(set(levels)) if level > 0),
    )


def get_achievement_records(player_id, achieve_ids):
    return dict(db.execute_values(
        "SELECT achieve_id,achieve_blob FROM achieve WHERE player_id=? AND achieve_id IN (VALUES ",
        ((aid,) for aid in dict.fromkeys(achieve_ids)), ")", (player_id,),
    ).fetchall())


def get_gacha_selection(player_id, gacha_id):
    rows = _rows(
        "gacha_selections",
        ("item_id", "optional_pool", "chosen_pool"),
        {"player_id": player_id, "gacha_id": gacha_id},
    )
    if not rows:
        return 0, 0
    item, optional, chosen = rows[0]
    return item, optional if chosen is None else chosen


def set_gacha_optional(player_id, gacha_id, item_id, pool_id):
    _put(
        "gacha_selections",
        {"player_id": player_id, "gacha_id": gacha_id},
        {"item_id": item_id, "optional_pool": pool_id},
    )


def clear_boss_rush_start(player_id, season_id):
    db.execute(
        "UPDATE boss_rush_info SET battle_start_time=0 WHERE player_id=? AND season_id=?",
        (player_id, season_id),
    )


def clear_boss_rush_battle(player_id, season_id):
    db.execute(
        "UPDATE boss_rush_info SET battle_blob=NULL WHERE player_id=? AND season_id=?",
        (player_id, season_id),
    )


def sign_in_activity(player_id, activity_id, day, init_time):
    return db.execute(
        "INSERT INTO activity_sign_ins(player_id,activity_id,last_day,days,init_time) VALUES(?,?,?,1,?) "
        "ON CONFLICT(player_id,activity_id) DO UPDATE SET "
        "days=days+(last_day<>excluded.last_day),last_day=excluded.last_day RETURNING days,init_time",
        (player_id, activity_id, str(day), init_time),
    ).fetchone()


def get_daily_tasks(player_id, day):
    rows = db.execute(
        "SELECT e.quest_id FROM daily_task_groups g LEFT JOIN daily_task_entries e "
        "ON e.player_id=g.player_id AND e.day=g.day "
        "WHERE g.player_id=? AND g.day=? ORDER BY e.slot", (player_id, day),
    ).fetchall()
    if not rows:
        return None
    return [row[0] for row in rows if row[0] is not None]


def get_drop_counts(player_id, day):
    row = db.execute(
        "SELECT kill_count,treasure_count FROM player_drop_counts WHERE player_id=? AND day=?",
        (player_id, day),
    ).fetchone()
    return row if row else (0, 0)


def add_drop_counts(player_id, day, *, kills=0, treasures=0):
    """新游戏日重置；kills累计击杀掉率扣减点数，treasures累计新开箱数。"""
    return db.execute(
        "INSERT INTO player_drop_counts(player_id,day,kill_count,treasure_count) VALUES(?,?,?,?) "
        "ON CONFLICT(player_id) DO UPDATE SET day=excluded.day,"
        "kill_count=CASE WHEN day=excluded.day THEN kill_count ELSE 0 END+excluded.kill_count,"
        "treasure_count=CASE WHEN day=excluded.day THEN treasure_count ELSE 0 END+excluded.treasure_count "
        "RETURNING kill_count,treasure_count",
        (player_id, day, kills, treasures),
    ).fetchone()


def get_map_event_quests(player_id):
    return db.execute(
        "SELECT scene_id,slot,quest_id,day FROM map_event_quests WHERE player_id=? ORDER BY scene_id,slot",
        (player_id,),
    ).fetchall()


def set_map_event_quest(player_id, scene_id, slot, quest_id, day):
    _put("map_event_quests", {"player_id": player_id, "scene_id": scene_id, "slot": slot},
         {"quest_id": quest_id, "day": day})


def delete_map_event_quest(player_id, scene_id, slot):
    _delete("map_event_quests", {"player_id": player_id, "scene_id": scene_id, "slot": slot})


def get_part_time_quests(player_id):
    return db.execute(
        "SELECT slot,quest_id,week FROM part_time_quests WHERE player_id=? ORDER BY slot", (player_id,),
    ).fetchall()


def set_part_time_quest(player_id, slot, quest_id, week):
    _put("part_time_quests", {"player_id": player_id, "slot": slot}, {"quest_id": quest_id, "week": week})


def delete_part_time_quest(player_id, slot):
    _delete("part_time_quests", {"player_id": player_id, "slot": slot})


def get_part_time_bonus_counts(player_id, week):
    return dict(_rows("part_time_bonus_counts", ("multiplier", "count"), {"player_id": player_id, "week": week}))


def add_part_time_bonus_count(player_id, week, multiplier):
    return _add("part_time_bonus_counts", {"player_id": player_id, "week": week, "multiplier": multiplier}, "count", 1)


@operation
def set_daily_tasks(player_id, day, quest_ids):
    keys = {"player_id": player_id, "day": day}
    _put("daily_task_groups", keys, {})
    _delete("daily_task_entries", keys)
    _put_many(
        "daily_task_entries", ("player_id", "day", "slot"), ("quest_id",),
        ((player_id, day, slot, quest_id) for slot, quest_id in enumerate(quest_ids, 1)),
    )


def get_koi_codes(player_id, activity_id):
    return [
        row[0]
        for row in db.execute(
            "SELECT code FROM activity_koi_codes WHERE player_id=? AND activity_id=? ORDER BY position",
            (player_id, activity_id),
        ).fetchall()
    ]


@operation
def set_koi_codes(player_id, activity_id, codes):
    _delete("activity_koi_codes", {"player_id": player_id, "activity_id": activity_id})
    _put_many(
        "activity_koi_codes", ("player_id", "activity_id", "position"), ("code",),
        ((player_id, activity_id, pos, code) for pos, code in enumerate(codes)),
    )


def get_invite_owner(code):
    return _value("invite_bindings", "player_id", {"code": code})


def has_used_invite(player_id):
    return bool(_rows("invite_bindings", ("code",), {"player_id": player_id}))


def bind_invite(player_id, code):
    db.execute(
        "INSERT INTO invite_bindings(player_id,code) VALUES(?,?)", (player_id, code)
    )


def get_dungeon_chest(player_id, dungeon_id, chest_index):
    rows = _rows(
        "dungeon_chests",
        ("multiple", "paid"),
        {"player_id": player_id, "dungeon_id": dungeon_id, "chest_index": chest_index},
    )
    return rows[0] if rows else (1, 0)


def set_dungeon_chest_multiple(player_id, dungeon_id, chest_index, multiple):
    _put(
        "dungeon_chests",
        {"player_id": player_id, "dungeon_id": dungeon_id, "chest_index": chest_index},
        {"multiple": multiple},
    )


def mark_dungeon_chest_paid(player_id, dungeon_id, chest_index):
    _put(
        "dungeon_chests",
        {"player_id": player_id, "dungeon_id": dungeon_id, "chest_index": chest_index},
        {"paid": 1},
    )


def clear_dungeon_chests(player_id, dungeon_id):
    _delete("dungeon_chests", {"player_id": player_id, "dungeon_id": dungeon_id})


def get_garden_password(player_id):
    rows = _rows(
        "garden_info", ("password", "password_expire_time"), {"player_id": player_id}
    )
    return rows[0] if rows else ("", 0)


def set_garden_password(player_id, password, expire_time):
    _put(
        "garden_info",
        {"player_id": player_id},
        {"password": password, "password_expire_time": expire_time},
    )


def consume_like(player_id, target_player_id, limit=10):
    """消耗对指定花园的一次当日点赞额度，用尽返回 None。"""
    if limit <= 0:
        return None
    row = db.execute(
        "INSERT INTO garden_like_daily(player_id,target_player_id,day,used) VALUES(?,?,?,1) "
        "ON CONFLICT(player_id,target_player_id,day) DO UPDATE SET used=used+1 WHERE used<? RETURNING used",
        (player_id, target_player_id, str(refresh.day_index()), limit),
    ).fetchone()
    return limit-row[0] if row else None


def get_like_left(player_id, target_player_id, limit=10):
    """查询对指定花园的当日剩余点赞次数。"""
    return max(
        0,
        limit
        - _value(
            "garden_like_daily",
            "used",
            {
                "player_id": player_id,
                "target_player_id": target_player_id,
                "day": str(refresh.day_index()),
            },
            0,
        ),
    )


def add_like_record(target_player_id, liker_player_id):
    _add(
        "garden_like_records",
        {"player_id": target_player_id, "liker_id": liker_player_id},
        "count",
        1,
    )


def get_like_records(player_id):
    return _rows("garden_like_records", ("liker_id", "count"), {"player_id": player_id})


def get_placements(player_id):
    return {
        f"{fid}:{seat}": cid
        for fid, seat, cid in _rows(
            "garden_placements",
            ("furniture_id", "seat_id", "character_id"),
            {"player_id": player_id},
        )
    }


@operation
def set_placements(player_id, placements):
    rows = []
    for seat, cid in placements.items():
        furniture_id, seat_id = map(int, seat.split(":"))
        rows.append((player_id, furniture_id, seat_id, cid))
    _delete("garden_placements", {"player_id": player_id})
    _put_many(
        "garden_placements", ("player_id", "furniture_id", "seat_id"), ("character_id",), rows,
    )


def _explore_state(table, player_id, idcolumn, identity, collect):
    columns = ("times", "start_time", "is_quick_finish", collect)
    rows = _rows(table, columns, {"player_id": player_id, idcolumn: identity})
    return dict(zip(columns, rows[0] if rows else (0, 0, False, False)))


def get_explore(player_id, explore_id):
    return _explore_state(
        "explores", player_id, "explore_id", explore_id, "collect_reward"
    )


def set_explore(player_id, explore_id, state):
    _put(
        "explores",
        {"player_id": player_id, "explore_id": explore_id},
        {
            k: state.get(k, 0)
            for k in ("times", "start_time", "is_quick_finish", "collect_reward")
        },
    )


def get_all_explores(player_id):
    return {
        str(row[0]): dict(
            zip(("times", "start_time", "is_quick_finish", "collect_reward"), row[1:])
        )
        for row in _rows(
            "explores",
            ("explore_id", "times", "start_time", "is_quick_finish", "collect_reward"),
            {"player_id": player_id},
        )
    }


def get_explore_collections(player_id, explore_id):
    return [
        row[0] for row in _rows(
            "explore_collections", ("item_id",),
            {"player_id": player_id, "explore_id": explore_id},
        )
    ]


def record_explore_item(player_id, explore_id, item_id):
    _put(
        "explore_collections",
        {"player_id": player_id, "explore_id": explore_id, "item_id": item_id},
        {},
    )


def get_activity_explore(player_id, activity_id):
    return _explore_state(
        "activity_explores", player_id, "activity_id", activity_id, "collectable"
    )


def set_activity_explore(player_id, activity_id, state):
    _put(
        "activity_explores",
        {"player_id": player_id, "activity_id": activity_id},
        {
            k: state.get(k, 0)
            for k in ("times", "start_time", "is_quick_finish", "collectable")
        },
    )


@operation
def get_interval(player_id):
    rows = _rows(
        "interval_runs",
        ("interval_id", "finish_time", "create_time"),
        {"player_id": player_id},
    )
    if not rows:
        return None
    state = dict(zip(("interval_id", "finish_time", "create_time"), rows[0]))
    state["member"] = [
        dict(zip(("player_id", "nick_name", "head", "join_time", "is_reward"), row))
        for row in db.execute(
            "SELECT member_id,nick_name,head,join_time,is_reward FROM interval_members WHERE player_id=? ORDER BY position",
            (player_id,),
        ).fetchall()
    ]
    return state


def get_friend_interval_owners(player_id):
    return [row[0] for row in db.execute(
        "SELECT f.friend_id FROM friend f JOIN friend r "
        "ON r.player_id=f.friend_id AND r.friend_id=f.player_id "
        "WHERE f.player_id=? AND f.friend_status=2 AND r.friend_status=2 AND f.friend_id<>? "
        "UNION SELECT player_id FROM interval_members WHERE member_id=? AND player_id<>?",
        (player_id, player_id, player_id, player_id),
    ).fetchall()]


@operation
def set_interval(player_id, state):
    _put(
        "interval_runs", {"player_id": player_id},
        {k: state[k] for k in ("interval_id", "finish_time", "create_time")},
    )
    _delete("interval_members", {"player_id": player_id})
    _put_many(
        "interval_members", ("player_id", "member_id"),
        ("position", "nick_name", "head", "join_time", "is_reward"),
        ((player_id, member["player_id"], pos, member["nick_name"], member["head"],
          member["join_time"], member["is_reward"]) for pos, member in enumerate(state["member"])),
    )


def del_interval(player_id):
    _delete("interval_runs", {"player_id": player_id})


@operation
def get_schemes(player_id):
    result = {}
    rows = db.execute(
        "SELECT s.scheme_id,s.name,f.furniture_id,f.furniture_blob FROM garden_schemes s "
        "LEFT JOIN garden_scheme_furniture f ON f.player_id=s.player_id AND f.scheme_id=s.scheme_id "
        "WHERE s.player_id=? ORDER BY s.scheme_id,f.position", (player_id,),
    ).fetchall()
    for sid, name, fid, blob in rows:
        scheme = result.setdefault(sid, {"name": name, "furnitures": []})
        if fid is not None:
            scheme["furnitures"].append((fid, blob))
    return result


@operation
def set_schemes(player_id, schemes):
    _put_many(
        "garden_schemes", ("player_id", "scheme_id"), ("name",),
        ((player_id, sid, scheme["name"]) for sid, scheme in schemes.items()),
    )
    _delete_many("garden_scheme_furniture", {"player_id": player_id}, ("scheme_id",),
                 ((sid,) for sid in schemes))
    _put_many(
        "garden_scheme_furniture", ("player_id", "scheme_id", "position"),
        ("furniture_id", "furniture_blob"),
        ((player_id, sid, pos, fid, blob) for sid, scheme in schemes.items()
         for pos, (fid, blob) in enumerate(scheme["furnitures"])),
    )


def set_scheme_name(player_id, scheme_id, name):
    _put(
        "garden_schemes",
        {"player_id": player_id, "scheme_id": scheme_id},
        {"name": name},
    )


@operation
def save_scheme_furniture(player_id, scheme_id, furnitures):
    db.execute(
        "INSERT OR IGNORE INTO garden_schemes(player_id,scheme_id,name) VALUES(?,?,?)",
        (player_id, scheme_id, ""),
    )
    _delete("garden_scheme_furniture", {"player_id": player_id, "scheme_id": scheme_id})
    _put_many(
        "garden_scheme_furniture", ("player_id", "scheme_id", "position"),
        ("furniture_id", "furniture_blob"),
        ((player_id, scheme_id, pos, fid, blob) for pos, (fid, blob) in enumerate(furnitures)),
    )


def get_life_skills(player_id, life_type):
    return {
        sid: (level, start)
        for sid, level, start in _rows(
            "life_skills",
            ("skill_id", "level", "start_time"),
            {"player_id": player_id, "life_type": life_type},
        )
    }


def set_life_skills(player_id, life_type, skills):
    _put_many(
        "life_skills", ("player_id", "life_type", "skill_id"), ("level", "start_time"),
        ((player_id, life_type, sid, level, start) for sid, (level, start) in skills.items()),
    )


def get_encounter_states(player_id):
    return {
        eid: (state, box)
        for eid, state, box in _rows(
            "encounters", ("encounter_id", "state", "box_id"), {"player_id": player_id}
        )
    }


def set_encounter_state(player_id, encounter_id, state, box_id=0):
    _put(
        "encounters",
        {"player_id": player_id, "encounter_id": encounter_id},
        {"state": state, "box_id": box_id},
    )


@operation
def get_restaurant_state(player_id, activity_id):
    keys = {"player_id": player_id, "activity_id": activity_id}
    rows = _rows("restaurant_progress", ("dungeon_id", "special_weight"), keys)
    if not rows:
        return None
    runtime_fields = ("customer_version", "refresh_day", "refresh_clears",
                      "refresh_rewards", "login_reward_day")
    runtime = _rows("restaurant_runtime", runtime_fields, keys)
    return {
        **(dict(zip(runtime_fields, runtime[0])) if runtime else {}),
        "dungeon_id": rows[0][0],
        "special_weight": rows[0][1],
        "completed": {
            r[0] for r in _rows("restaurant_completed", ("dungeon_id",), keys)
        },
        "rewarded_quests": {
            r[0] for r in _rows("restaurant_rewards", ("quest_id",), keys)
        },
        "grids": dict(_rows("restaurant_grids", ("grid_id", "food_id"), keys)),
        "customers": {
            r[0]: dict(zip(("food", "remain", "status"), r[1:]))
            for r in _rows(
                "restaurant_customers",
                ("customer_index", "food_id", "remain", "status"),
                keys,
            )
        },
    }


@operation
def set_restaurant_state(player_id, activity_id, state):
    keys = {"player_id": player_id, "activity_id": activity_id}
    # 替换一局完整状态，由外键一次清理所有旧明细。
    _delete("restaurant_progress", keys)
    _put("restaurant_progress", keys, {k: state[k] for k in ("dungeon_id", "special_weight")})
    _put("restaurant_runtime", keys, {
        key: state.get(key, default) for key, default in (
            ("customer_version", 0), ("refresh_day", -1), ("refresh_clears", 0),
            ("refresh_rewards", 0), ("login_reward_day", -1))
    })
    _put_many(
        "restaurant_completed", ("player_id", "activity_id", "dungeon_id"), (),
        ((player_id, activity_id, did) for did in state["completed"]),
    )
    _put_many(
        "restaurant_rewards", ("player_id", "activity_id", "quest_id"), (),
        ((player_id, activity_id, qid) for qid in state["rewarded_quests"]),
    )
    _put_many(
        "restaurant_grids", ("player_id", "activity_id", "grid_id"), ("food_id",),
        ((player_id, activity_id, grid, food) for grid, food in state["grids"].items()),
    )
    _put_many(
        "restaurant_customers", ("player_id", "activity_id", "customer_index"),
        ("food_id", "remain", "status"),
        ((player_id, activity_id, index, customer["food"], customer["remain"], customer["status"])
         for index, customer in state["customers"].items()),
    )


def get_buffs(player_id, kind, now=0):
    return dict(db.execute(
        "SELECT buff_id,end_time FROM player_buffs WHERE player_id=? AND kind=? AND end_time>?",
        (player_id, kind, now),
    ).fetchall())


def extend_buff(player_id, kind, buff_id, end_time):
    db.execute(
        "INSERT INTO player_buffs VALUES(?,?,?,?) ON CONFLICT(player_id,kind,buff_id) DO UPDATE SET end_time=MAX(end_time,excluded.end_time)",
        (player_id, kind, buff_id, end_time),
    )


def expire_buffs(player_id, kind, now):
    db.execute(
        "DELETE FROM player_buffs WHERE player_id=? AND kind=? AND end_time<=?",
        (player_id, kind, now),
    )


def get_scene_campfires(scene_id, channel_id):
    return _rows(
        "scene_campfires",
        ("fire_id", "data_blob"),
        {"scene_id": scene_id, "channel_id": channel_id},
    )


def set_scene_campfire(scene_id, channel_id, fire_id, blob):
    _put(
        "scene_campfires",
        {"scene_id": scene_id, "channel_id": channel_id, "fire_id": fire_id},
        {"data_blob": blob},
    )


def del_scene_campfire(scene_id, channel_id, fire_id):
    _delete(
        "scene_campfires",
        {"scene_id": scene_id, "channel_id": channel_id, "fire_id": fire_id},
    )


def get_scene_moon_spots(scene_id, channel_id):
    return _rows(
        "scene_moon_spots",
        ("instance_id", "data_blob"),
        {"scene_id": scene_id, "channel_id": channel_id},
    )


def set_scene_moon_spot(scene_id, channel_id, instance_id, blob):
    _put(
        "scene_moon_spots",
        {"scene_id": scene_id, "channel_id": channel_id, "instance_id": instance_id},
        {"data_blob": blob},
    )


def del_scene_moon_spot(scene_id, channel_id, instance_id):
    _delete(
        "scene_moon_spots",
        {"scene_id": scene_id, "channel_id": channel_id, "instance_id": instance_id},
    )


def get_private_chat(player_a, player_b):
    low, high = sorted((player_a, player_b))
    columns = ("player_id", "head", "badge", "name", "text", "expression", "send_time", "avatar_frame")
    return [
        dict(zip(columns, row))
        for row in db.execute(
            "SELECT "
            + ",".join(columns)
            + " FROM chat_messages WHERE pair_low=? AND pair_high=? ORDER BY id DESC",
            (low, high),
        ).fetchall()
    ]


def get_chat_history(scene_id, channel_id, chat_channel_id):
    columns = ("player_id", "head", "badge", "name", "text", "expression", "send_time", "avatar_frame")
    streams = [{"type": kind, "msg": []} for kind in range(4)]
    for kind, *row in db.execute(
        "SELECT chat_type," + ",".join(columns) +
        " FROM chat_messages WHERE pair_low=0 AND pair_high=0 AND "
        "((chat_type=0 AND scene_id=? AND channel_id=?) "
        "OR (chat_type=1 AND scene_id=0 AND channel_id=?)) ORDER BY id",
        (scene_id, channel_id, chat_channel_id),
    ).fetchall():
        streams[kind]["msg"].append(dict(zip(columns, row)))
    return streams


@operation
def append_chat_history(chat_type, message, pair_key="", *, scene_id=0, channel_id=0):
    low, high = map(int, pair_key.split(":")) if pair_key else (0, 0)
    data = {
        k: message.get(k, "" if k in ("name", "text") else 0)
        for k in (
            "player_id",
            "head",
            "badge",
            "name",
            "text",
            "expression",
            "send_time",
            "avatar_frame",
        )
    }
    if pair_key:
        scene_id, channel_id = 0, 0
    elif chat_type == 1:
        scene_id = 0
    data = {"chat_type": chat_type, "pair_low": low, "pair_high": high,
            "scene_id": scene_id, "channel_id": channel_id, **data}
    db.execute(
        "INSERT INTO chat_messages ("
        + ",".join(data)
        + ") VALUES ("
        + ",".join("?" for _ in data)
        + ")",
        tuple(data.values()),
    )
    db.execute(
        "DELETE FROM chat_messages WHERE chat_type=? AND pair_low=? AND pair_high=? "
        "AND scene_id=? AND channel_id=? AND id NOT IN "
        "(SELECT id FROM chat_messages WHERE chat_type=? AND pair_low=? AND pair_high=? "
        "AND scene_id=? AND channel_id=? ORDER BY id DESC LIMIT ?)",
        (chat_type, low, high, scene_id, channel_id,
         chat_type, low, high, scene_id, channel_id, Config.CHAT_HISTORY_MAX),
    )


@operation
def get_sandbag_state(player_id, include_history=True):
    rows = _rows("sandbag_progress", ("day", "next_seq"), {"player_id": player_id})
    if not rows:
        return None
    state = {
        "day": rows[0][0],
        "next_seq": rows[0][1],
        "daily_drops": {},
        "life_drops": {},
        "boxes": [],
        "server_claimed": set(),
    }
    for period, index, count in _rows(
        "sandbag_drops", ("period", "pool_index", "count"), {"player_id": player_id}
    ):
        if period == "life":
            state["life_drops"][index] = count
        elif period == state["day"]:
            state["daily_drops"][index] = count
    if not include_history:
        return state
    state["boxes"] = [
        dict(zip(("seq", "pool_id", "create_time", "used"), row))
        for row in _rows(
            "sandbag_chests",
            ("seq", "pool_id", "create_time", "used"),
            {"player_id": player_id},
        )
    ]
    state["server_claimed"] = {
        row[0]
        for row in _rows(
            "sandbag_server_claims", ("reward_id",), {"player_id": player_id}
        )
    }
    return state


@operation
def set_sandbag_state(player_id, state, *, boxes=None, claims=None):
    """导入可写完整快照；攻击请求只追加本次产生的箱子。"""
    _put("sandbag_progress", {"player_id": player_id},
         {"day": state["day"], "next_seq": state["next_seq"]})
    _put_many(
        "sandbag_drops", ("player_id", "period", "pool_index"), ("count",),
        ((player_id, period, index, count)
         for period, counts in (("life", state["life_drops"]), (state["day"], state["daily_drops"]))
         for index, count in counts.items()),
    )
    _put_many(
        "sandbag_chests", ("player_id", "seq"), ("pool_id", "create_time", "used"),
        ((player_id, box["seq"], box["pool_id"], box["create_time"], box["used"])
         for box in (state["boxes"] if boxes is None else boxes)),
    )
    _put_many(
        "sandbag_server_claims", ("player_id", "reward_id"), (),
        ((player_id, rid) for rid in (state["server_claimed"] if claims is None else claims)),
    )


@operation
def save_social_photo(record):
    code = str(record["code"])
    _put(
        "photo_shares",
        {"share_code": code},
        {
            "player_id": record["player_id"],
            "title": record["title"],
            "camera_param": record["camera_param"],
            "create_time": record["upload_time"],
            **{
                k: record[k]
                for k in (
                    "player_name",
                    "head",
                    "tag1",
                    "tag2",
                    "tag3",
                    "is_activity",
                    "activity_id",
                    "dye_download_total",
                    "character_id",
                    "weapon_id",
                )
            },
        },
    )
    for table, field in (("photo_likes", "likes"), ("photo_favorites", "favorites")):
        _delete(table, {"share_code": code})
        _put_many(table, ("share_code", "player_id"), (), ((code, pid) for pid in record[field]))
    if "appearance" in record:
        _put("photo_appearances", {"share_code": code}, {"appearance_blob": record["appearance"]})


def get_photo_appearance(code):
    """返回照片发布时保存的PhotoDetailInfo外观快照。"""
    return _value("photo_appearances", "appearance_blob", {"share_code": str(code)}, None)


def get_photo_dye_downloads(code, player_id):
    return [row[0] for row in db.execute(
        "SELECT outfit_id FROM photo_dye_downloads WHERE share_code=? AND player_id=? ORDER BY outfit_id",
        (str(code), player_id),
    ).fetchall()]


@operation
def record_photo_dye_download(code, player_id, outfit_id):
    _put("photo_dye_downloads", {"share_code": str(code), "player_id": player_id, "outfit_id": outfit_id}, {})
    add_photo_dye_download(code)


def next_photo_code():
    """在upload组合操作内分配分享码，不依赖进程计数器或启动全表加载。"""
    highest = db.execute("SELECT MAX(CAST(share_code AS INTEGER)) FROM photo_shares").fetchone()[0]
    return max(time.time_ns() // 1000, (highest or 0) + 1)


def _photo_select():
    return (
        "SELECT p.share_code,p.player_id,p.title,p.camera_param,p.create_time,p.player_name,p.head,"
        "p.tag1,p.tag2,p.tag3,p.is_activity,p.activity_id,p.dye_download_total,p.character_id,p.weapon_id,"
        "(SELECT COUNT(*) FROM photo_likes l WHERE l.share_code=p.share_code) AS likes_total,"
        "(SELECT COUNT(*) FROM photo_favorites f WHERE f.share_code=p.share_code) AS favorite_total,"
        "EXISTS(SELECT 1 FROM photo_likes l WHERE l.share_code=p.share_code AND l.player_id=?),"
        "EXISTS(SELECT 1 FROM photo_favorites f WHERE f.share_code=p.share_code AND f.player_id=?) "
        "FROM photo_shares p"
    )


def _photo_record(row):
    columns = ("code", "player_id", "title", "camera_param", "upload_time", "player_name", "head",
               "tag1", "tag2", "tag3", "is_activity", "activity_id", "dye_download_total",
               "character_id", "weapon_id", "likes_total", "favorite_total", "likes_status", "favorite_status")
    record = dict(zip(columns, row))
    record["code"] = int(record["code"])
    record["likes_status"] = bool(record["likes_status"])
    record["favorite_status"] = bool(record["favorite_status"])
    return record


def get_photo_share(code, viewer_id):
    row = db.execute(_photo_select() + " WHERE p.share_code=?",
                     (viewer_id, viewer_id, str(code))).fetchone()
    return _photo_record(row) if row else None


def count_photo_shares(player_id):
    return db.execute("SELECT COUNT(*) FROM photo_shares WHERE player_id=?", (player_id,)).fetchone()[0]


@operation
def search_photo_shares(viewer_id, *, owner_id=None, favorite=False, code=None,
                        text=None, activity=False, rank=False, start=0, end=0):
    """筛选、排序、分页均在数据库完成；返回当前页记录及筛选后的总数。"""
    conditions, params = [], []
    if owner_id is not None:
        conditions.append("p.player_id=?")
        params.append(owner_id)
    if favorite:
        conditions.append("EXISTS(SELECT 1 FROM photo_favorites f WHERE f.share_code=p.share_code AND f.player_id=?)")
        params.append(viewer_id)
    if code is not None:
        conditions.append("p.share_code=?")
        params.append(str(code))
    if text is not None:
        conditions.append("(" + " OR ".join(f"instr(p.{field},?)>0" for field in
                                            ("title", "tag1", "tag2", "tag3", "player_name")) + ")")
        params.extend([text] * 5)
        if not text:
            conditions.append("0")
    if activity:
        conditions.append("p.is_activity=1")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    total = db.execute("SELECT COUNT(*) FROM photo_shares p" + where, tuple(params)).fetchone()[0]
    order = " ORDER BY " + ("likes_total DESC," if rank else "") + "p.create_time DESC,p.share_code DESC"
    limit = max(0, end - start) if end else -1
    rows = db.execute(_photo_select() + where + order + " LIMIT ? OFFSET ?",
                      (viewer_id, viewer_id, *params, limit, start)).fetchall()
    return [_photo_record(row) for row in rows], total


def set_photo_upload_grid(player_id, count):
    _put("photo_settings", {"player_id": player_id}, {"extra_upload_grid": count})


def get_photo_upload_grid(player_id):
    return _value("photo_settings", "extra_upload_grid", {"player_id": player_id}, 0)


def add_photo_upload_grid(player_id, count):
    return _add("photo_settings", {"player_id": player_id}, "extra_upload_grid", count)


@operation
def set_express_address(player_id, record):
    _put("express_addresses", {"player_id": player_id},
         {k: record[k] for k in ("name", "phone", "address", "order_no")})
    _delete("express_items", {"player_id": player_id})
    _put_many(
        "express_items", ("player_id", "position"), ("item_id", "num"),
        ((player_id, pos, item, num) for pos, (item, num) in enumerate(record["items"])),
    )


@operation
def get_express_address(player_id):
    rows = _rows("express_addresses", ("name", "phone", "address", "order_no"), {"player_id": player_id})
    if not rows:
        return None
    record = dict(zip(("name", "phone", "address", "order_no"), rows[0]))
    record["items"] = db.execute("SELECT item_id,num FROM express_items WHERE player_id=? ORDER BY position",
                                 (player_id,)).fetchall()
    return record


@operation
def set_wish_list(player_id, wish):
    _delete("wish_lists", {"player_id": player_id})
    _put_many(
        "wish_lists", ("player_id", "shop_id", "grid_id"), ("pool_id", "create_time"),
        ((player_id, r["shop_id"], r["grid_id"], r["pool_id"], r["create_time"]) for r in wish.values()),
    )


def get_wish_list(player_id):
    columns = ("shop_id", "grid_id", "pool_id", "create_time")
    return {(row[0], row[1]): dict(zip(columns, row))
            for row in _rows("wish_lists", columns, {"player_id": player_id})}


def get_wishers(shop_id, grid_id):
    return {row[0] for row in _rows("wish_lists", ("player_id",), {"shop_id": shop_id, "grid_id": grid_id})}


def get_wish_weekly_count(player_id):
    return _value("wish_weekly_counts", "count", {"player_id": player_id, "week": str(refresh.week_index())}, 0)


@operation
def complete_wish_purchase(buyer_id, target_id, shop_id, grid_id):
    delete_wish_entry(target_id, shop_id, grid_id)
    return _add("wish_weekly_counts", {"player_id": buyer_id, "week": str(refresh.week_index())}, "count", 1)


def set_wish_weekly_count(player_id, week, count):
    _put("wish_weekly_counts", {"player_id": player_id, "week": week}, {"count": count})


def set_secondary_password(player_id, record):
    _put(
        "secondary_passwords",
        {"player_id": player_id},
        {"password": record["password"], "is_open": record["open"]},
    )


def get_secondary_password(player_id):
    rows = _rows("secondary_passwords", ("password", "is_open"), {"player_id": player_id})
    return {"password": rows[0][0], "open": bool(rows[0][1])} if rows else {"password": "", "open": False}


@operation
def save_mp_team(team):
    keys = {"team_id": team["team_id"]}
    _put("mp_teams", keys, {k: team[k] for k in (
        "team_name", "leader", "mode_id", "sub_mode_id", "game_mode", "gameplay_id", "max_members")})
    current = tuple(team["members"])
    if current:
        db.execute(
            "DELETE FROM mp_team_members WHERE team_id=? AND player_id NOT IN (" +
            ",".join("?" for _ in current) + ")", (team["team_id"], *current),
        )
    else:
        _delete("mp_team_members", keys)
    _put_many(
        "mp_team_members", ("team_id", "player_id"), ("position", "character_id", "is_ready"),
        ((team["team_id"], pid, pos, member["character_id"], member["is_ready"])
         for pos, (pid, member) in enumerate(team["members"].items())),
    )
    beacon = team["beacon"]
    if beacon is None:
        _delete("mp_beacons", keys)
    else:
        _put("mp_beacons", keys, {
            "position_blob": beacon["position"].SerializeToString(),
            "rotation_blob": beacon["rotation"].SerializeToString(),
            **{k: beacon[k] for k in ("status", "scene_id", "channel_id", "owner_id")},
        })
    room = team["room"]
    if room is None:
        _delete("mp_rooms", keys)  # 房间成员由外键级联清理。
    else:
        _put("mp_rooms", keys, {
            "game_start_time": room["game_start_time"], "started": bool(room.get("started")),
            "ended": bool(room.get("ended")),
        })
        _put_many(
            "mp_room_members", ("team_id", "player_id"), ("is_ready", "exited", "fg_bytes"),
            ((team["team_id"], pid, pid in room["ready"], pid in room["exited"], room["fg_bytes"].get(pid, b""))
             for pid in team["members"]),
        )


def delete_mp_team(team_id):
    _delete("mp_teams", {"team_id": team_id})


@operation
def load_mp_teams():
    columns = ("team_id", "team_name", "leader", "mode_id", "sub_mode_id", "game_mode", "gameplay_id", "max_members")
    result = {}
    for row in db.execute("SELECT " + ",".join(columns) + " FROM mp_teams").fetchall():
        result[row[0]] = {**dict(zip(columns, row)), "members": {}, "beacon": None, "room": None}
    for tid, pid, cid, ready in db.execute(
        "SELECT team_id,player_id,character_id,is_ready FROM mp_team_members ORDER BY team_id,position"
    ).fetchall():
        result[tid]["members"][pid] = {"player_id": pid, "character_id": cid, "is_ready": bool(ready)}
    for tid, status, position, rotation, scene, channel, owner in db.execute(
        "SELECT team_id,status,position_blob,rotation_blob,scene_id,channel_id,owner_id FROM mp_beacons"
    ).fetchall():
        result[tid]["beacon"] = {"status": status, "position": Vector3.FromString(position),
                                 "rotation": Vector3.FromString(rotation), "scene_id": scene,
                                 "channel_id": channel, "owner_id": owner}
    for tid, started_at, started, ended in db.execute(
        "SELECT team_id,game_start_time,started,ended FROM mp_rooms"
    ).fetchall():
        result[tid]["room"] = {"game_start_time": started_at, "started": bool(started), "ended": bool(ended),
                                "ready": set(), "exited": set(), "fg_bytes": {}}
    for tid, pid, ready, exited, data in db.execute(
        "SELECT team_id,player_id,is_ready,exited,fg_bytes FROM mp_room_members"
    ).fetchall():
        room = result[tid]["room"]
        if ready:
            room["ready"].add(pid)
        if exited:
            room["exited"].add(pid)
        if data:
            room["fg_bytes"][pid] = data
    return result


def remove_flags(player_id, kind, flag_ids):
    _delete_many(
        "player_flags", {"player_id": player_id, "kind": kind}, ("flag_id",),
        ((flag_id,) for flag_id in flag_ids),
    )


def get_pending_dye(player_id):
    rows = _rows(
        "outfit_dye_pending",
        ("is_paid", "outfit_id", "scheme_index", "color_blob"),
        {"player_id": player_id},
    )
    return rows[0] if rows else None


def set_pending_dye(player_id, paid, outfit_id, scheme_index, color_blob):
    _put(
        "outfit_dye_pending",
        {"player_id": player_id},
        {
            "is_paid": paid,
            "outfit_id": outfit_id,
            "scheme_index": scheme_index,
            "color_blob": color_blob,
        },
    )


def clear_pending_dye(player_id):
    _delete("outfit_dye_pending", {"player_id": player_id})


# ============ 按实际操作范围读写，不重写整个集合 ============


def get_instance_items(player_id, instance_ids):
    rows = db.execute_values(
        "SELECT instance_id,item_detail_blob FROM items_s WHERE player_id=? AND instance_id IN (VALUES ",
        ((identity,) for identity in dict.fromkeys(instance_ids)), ")", (player_id,),
    ).fetchall()
    return dict(rows)


def delete_instance_items(player_id, instance_ids):
    return _delete_many("items_s", {"player_id": player_id}, ("instance_id",),
                        ((identity,) for identity in instance_ids)).rowcount


def delete_mails(player_id, mail_ids):
    _delete_many("mail", {"player_id": player_id}, ("mail_id",), ((mid,) for mid in mail_ids))


def delete_quests(player_id, quest_ids):
    _delete_many("quests", {"player_id": player_id}, ("quest_id",), ((qid,) for qid in quest_ids))


def clear_achievement_completions(player_id, achieve_ids):
    _delete_many("achievement_completions", {"player_id": player_id}, ("achieve_id",),
                 ((aid,) for aid in achieve_ids))


def delete_treasure_boxes(player_id, box_ids):
    _delete_many("treasure_box", {"player_id": player_id}, ("box_id",),
                 ((str(box_id),) for box_id in box_ids))


def get_scoped_treasure_boxes(player_id, scene_id=0, dungeon_id=0):
    prefix = f"dungeon:{int(dungeon_id)}:" if dungeon_id else f"scene:{int(scene_id)}:"
    return db.execute(
        "SELECT box_id,box_blob FROM treasure_box WHERE player_id=? AND box_id>=? AND box_id<?",
        (player_id, prefix, prefix[:-1] + ";"),
    ).fetchall()


@operation
def reset_dungeon_boxes(player_id, dungeon_id):
    prefix = f"dungeon:{int(dungeon_id)}:"
    db.execute(
        "DELETE FROM treasure_box WHERE player_id=? AND box_id>=? AND box_id<?",
        (player_id, prefix, prefix[:-1] + ";"),
    )
    clear_dungeon_chests(player_id, dungeon_id)


def set_treasure_boxes(player_id, records):
    _put_many("treasure_box", ("player_id", "box_id"), ("box_blob",),
              ((player_id, str(key), blob) for key, blob in records))


def delete_furnitures(scene_id, channel_id, player_id, furniture_ids=None):
    keys = {"scene_id": scene_id, "channel_id": channel_id, "player_id": player_id}
    if furniture_ids is None:
        _delete("furnitures", keys)
    else:
        _delete_many("furnitures", keys, ("furniture_id",), ((fid,) for fid in furniture_ids))


@operation
def replace_furnitures(scene_id, channel_id, player_id, furnitures):
    delete_furnitures(scene_id, channel_id, player_id)
    _put_many(
        "furnitures", ("scene_id", "channel_id", "player_id", "furniture_id"),
        ("furniture_detail_blob",),
        ((scene_id, channel_id, player_id, fid, blob) for fid, blob in furnitures),
    )


def delete_tracked_furnitures(player_id, locations):
    _delete_many("furnitures", {"player_id": player_id},
                 ("scene_id", "channel_id", "furniture_id"), locations)


def delete_scene_campfires(scene_id, channel_id, fire_ids):
    _delete_many("scene_campfires", {"scene_id": scene_id, "channel_id": channel_id},
                 ("fire_id",), ((fid,) for fid in fire_ids))


def delete_scene_moon_spots(scene_id, channel_id, instance_ids):
    _delete_many("scene_moon_spots", {"scene_id": scene_id, "channel_id": channel_id},
                 ("instance_id",), ((identity,) for identity in instance_ids))


def get_scheme_names(player_id):
    return dict(_rows("garden_schemes", ("scheme_id", "name"), {"player_id": player_id}))


def get_scheme(player_id, scheme_id):
    rows = db.execute(
        "SELECT s.name,f.furniture_id,f.furniture_blob FROM garden_schemes s "
        "LEFT JOIN garden_scheme_furniture f ON f.player_id=s.player_id AND f.scheme_id=s.scheme_id "
        "WHERE s.player_id=? AND s.scheme_id=? ORDER BY f.position", (player_id, scheme_id),
    ).fetchall()
    if not rows:
        return None
    return {"name": rows[0][0], "furnitures": [(fid, blob) for _, fid, blob in rows if fid is not None]}


def set_placement(player_id, furniture_id, seat_id, character_id):
    _put("garden_placements", {"player_id": player_id, "furniture_id": furniture_id, "seat_id": seat_id},
         {"character_id": character_id})


def remove_placement(player_id, furniture_id, seat_id):
    _delete("garden_placements", {"player_id": player_id, "furniture_id": furniture_id, "seat_id": seat_id})


def get_life_skill(player_id, life_type, skill_id):
    rows = _rows("life_skills", ("level", "start_time"),
                 {"player_id": player_id, "life_type": life_type, "skill_id": skill_id})
    return rows[0] if rows else (0, 0)


def set_life_skill(player_id, life_type, skill_id, level, start_time):
    _put("life_skills", {"player_id": player_id, "life_type": life_type, "skill_id": skill_id},
         {"level": level, "start_time": start_time})


def extend_global_buff(player_id, buff_id, duration, now):
    return db.execute(
        "INSERT INTO player_buffs(player_id,kind,buff_id,end_time) VALUES(?,'global',?,?) "
        "ON CONFLICT(player_id,kind,buff_id) DO UPDATE SET end_time=MAX(end_time,?)+? RETURNING end_time",
        (player_id, buff_id, now+duration, now, duration),
    ).fetchone()[0]


def update_photo_title(code, title, tag1, tag2):
    db.execute("UPDATE photo_shares SET title=?,tag1=?,tag2=? WHERE share_code=?",
               (title, tag1, tag2, str(code)))


def set_photo_relation(code, player_id, relation, enabled):
    tables = {"likes": "photo_likes", "favorites": "photo_favorites"}
    table = tables[relation]
    keys = {"share_code": str(code), "player_id": player_id}
    if enabled:
        _put(table, keys, {})
    else:
        _delete(table, keys)


def set_photo_activity(code, is_activity, activity_id):
    db.execute("UPDATE photo_shares SET is_activity=?,activity_id=? WHERE share_code=?",
               (is_activity, activity_id, str(code)))


def add_photo_dye_download(code):
    db.execute("UPDATE photo_shares SET dye_download_total=dye_download_total+1 WHERE share_code=?", (str(code),))


def set_wish_entry(player_id, record):
    _put("wish_lists", {"player_id": player_id, "shop_id": record["shop_id"], "grid_id": record["grid_id"]},
         {"pool_id": record["pool_id"], "create_time": record["create_time"]})


def delete_wish_entry(player_id, shop_id, grid_id):
    _delete("wish_lists", {"player_id": player_id, "shop_id": shop_id, "grid_id": grid_id})


def clear_boss_rush_challenge(player_id, season_id):
    db.execute(
        "UPDATE boss_rush_info SET battle_start_time=0,battle_blob=NULL WHERE player_id=? AND season_id=?",
        (player_id, season_id),
    )


def get_quest_records(player_id, quest_ids):
    return dict(db.execute_values(
        "SELECT quest_id,quest_blob FROM quests WHERE player_id=? AND quest_id IN (VALUES ",
        ((qid,) for qid in dict.fromkeys(quest_ids)), ")", (player_id,),
    ).fetchall())


def set_quest_records(player_id, quests):
    _put_many("quests", ("player_id", "quest_id"), ("quest_blob",),
              ((player_id, qid, blob) for qid, blob in quests))


@operation
def reset_achievement_records(player_id, achieve_ids):
    identities = tuple(dict.fromkeys(achieve_ids))
    clear_achievement_completions(player_id, identities)
    _put_many("achieve", ("player_id", "achieve_id"), ("achieve_blob",),
              ((player_id, aid, Achieve(achieve_id=aid).SerializeToString()) for aid in identities))


@operation
def claim_sandbag_server_rewards(player_id, reward_ids, day):
    identities = tuple(dict.fromkeys(reward_ids))
    if not identities:
        return set()
    db.execute("INSERT OR IGNORE INTO sandbag_progress(player_id,day,next_seq) VALUES(?,?,1)", (player_id, day))
    rows = db.execute_values(
        "INSERT INTO sandbag_server_claims(player_id,reward_id) VALUES ",
        ((player_id, rid) for rid in identities),
        " ON CONFLICT(player_id,reward_id) DO NOTHING RETURNING reward_id",
    ).fetchall()
    return {row[0] for row in rows}


def claim_sandbag_chests(player_id, sequences):
    identities = tuple(dict.fromkeys(sequences))
    claimed = dict(db.execute_values(
        "UPDATE sandbag_chests SET used=1 WHERE player_id=? AND used=0 AND seq IN (VALUES ",
        ((seq,) for seq in identities), ") RETURNING seq,pool_id", (player_id,),
    ).fetchall())
    return [claimed[seq] for seq in identities if seq in claimed]


def get_gacha_pity(player_id, gacha_id):
    rows = _rows("gacha_guarantee", ("guarantee", "four_count", "up_guaranteed"),
                 {"player_id": player_id, "gacha_id": gacha_id})
    return rows[0] if rows else (0, 0, 0)


def set_gacha_pity(player_id, gacha_id, five, four, up_guaranteed):
    _put("gacha_guarantee", {"player_id": player_id, "gacha_id": gacha_id},
         {"guarantee": five, "four_count": four, "up_guaranteed": up_guaranteed})


def record_item_acquisitions(player_id, item_ids):
    now = int(time.time())
    db.execute_values(
        "INSERT INTO claimed_rewards(player_id,system,key,claim_time) VALUES ",
        ((player_id, "got_ids", str(item_id), now) for item_id in dict.fromkeys(item_ids) if item_id),
        " ON CONFLICT(player_id,system,key) DO NOTHING",
    )


@operation
def set_item_details(player_id, records, *, instances=False):
    """批量保存库存，同时保留首获历史和 is_new 仅用于通知的语义。"""
    rows, acquired = [], []
    for identity, blob in records:
        detail = ItemDetail.FromString(blob)
        items_util.normalize(detail)
        which = detail.main_item.WhichOneof("item")
        if (detail.main_item.item_id and which is not None
                and (which != "base_item" or detail.main_item.base_item.num > 0)):
            acquired.append(detail.main_item.item_id)
        detail.main_item.is_new = False
        rows.append((player_id, identity, detail.SerializeToString()))
    record_item_acquisitions(player_id, acquired)
    _put_many("items_s" if instances else "items", ("player_id", "instance_id" if instances else "item_id"),
              ("item_detail_blob",), rows)
