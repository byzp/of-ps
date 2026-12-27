"""内存库变更捕获与单线程写盘；磁盘连接不承担业务查询。"""

from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import closing, contextmanager
import logging
import pickle
import queue
import re
import sqlite3
import threading
import time


logger = logging.getLogger(__name__)


def _identifier(value):
    return '"' + value.replace('"', '""') + '"'


class DiskWriter:
    """无界 FIFO；limit 仅用于告警，失败通过 Future 返回给主库。"""

    def __init__(self, path, schema, limit, interval):
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("IN_MEMORY_WRITE_QUEUE_LIMIT must be a positive integer")
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 0 < interval <= 60:
            raise ValueError("IN_MEMORY_WRITE_INTERVAL must be in (0, 60]")
        self.path = path
        self.schema = schema
        self.limit = limit
        self.interval = interval
        self.queue = queue.Queue()
        self.ready = Future()
        self.finished = Future()
        self.thread = None
        self.stopping = False
        self.last_warning = None

    def check(self):
        if self.finished.done():
            self.finished.result()
            raise RuntimeError("database writer is closed")
        if self.stopping:
            raise RuntimeError("database writer is closing")

    def submit(self, changes):
        self.check()
        self.queue.put(("write", changes))
        size = self.queue.qsize()
        now = time.monotonic()
        if size >= self.limit and (
            self.last_warning is None or now - self.last_warning >= 60
        ):
            self.last_warning = now
            logger.warning(
                "database write queue has %d batches (warning limit %d); writes continue",
                size, self.limit,
            )

    def start(self):
        self.thread = threading.Thread(
            target=self._run, name="database-writer", daemon=True,
        )
        self.thread.start()
        self.ready.result()

    def flush(self):
        self.check()
        completion = Future()
        self.queue.put(("flush", completion))
        self._wait(completion)

    def _wait(self, completion):
        # 出错可能发生在命令入队前后；同时观察线程结果，不能永久等待屏障。
        done, _ = wait((completion, self.finished), return_when=FIRST_COMPLETED)
        if completion not in done:
            self.finished.result()
            raise RuntimeError("database writer stopped before completing a command")
        completion.result()

    def stop(self):
        if self.thread is None:
            return
        if not self.stopping:
            self.stopping = True
            self.queue.put(("stop", None))
        self.thread.join()

    def close(self):
        self.stop()
        if self.thread is None:
            return
        self.finished.result()

    def _apply(self, disk, changes):
        if not disk.in_transaction:
            disk.execute("BEGIN IMMEDIATE")
        for kind, commands in changes:
            if kind == "reset":
                drops, statements = commands
                for statement in drops:
                    disk.execute(statement)
                for statement, parameters in statements:
                    disk.execute(statement, parameters)
            else:
                for statement, parameters in commands:
                    disk.execute(statement, parameters)

    def _run(self):
        try:
            with closing(sqlite3.connect(self.path)) as disk:
                # 源库已验证外键，并记录级联后的实际行变更；这里不重复执行级联。
                disk.execute("PRAGMA foreign_keys=OFF")
                disk.execute("PRAGMA journal_mode=WAL")
                disk.execute("PRAGMA synchronous=FULL")
                disk.executescript("BEGIN IMMEDIATE;\n" + self.schema + "\nCOMMIT;")
                self.ready.set_result(None)
                deadline = time.monotonic() + self.interval
                while True:
                    timeout = max(0, deadline - time.monotonic())
                    try:
                        kind, value = self.queue.get(timeout=timeout)
                    except queue.Empty:
                        disk.commit()
                        deadline = time.monotonic() + self.interval
                        continue
                    if kind == "write":
                        self._apply(disk, value)
                    else:
                        disk.commit()
                        if kind == "stop":
                            break
                        value.set_result(None)
                    if time.monotonic() >= deadline:
                        disk.commit()
                        deadline = time.monotonic() + self.interval
        except BaseException as error:
            logger.exception("database writer failed; pending changes were not saved")
            if not self.ready.done():
                self.ready.set_exception(error)
            self.finished.set_exception(error)
        else:
            self.finished.set_result(None)


class MemoryMirror:
    """临时触发器记录最终行值，避免在磁盘上重新计算随机数、时间或自增 ID。"""

    _SCHEMA_ACTIONS = frozenset((
        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_ALTER_TABLE,
    ))
    _UNSUPPORTED_ACTIONS = frozenset((
        sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DROP_VTABLE,
    ))

    def __init__(self, connection, path, schema, limit, interval):
        self.connection = connection
        self.writer = DiskWriter(path, schema, limit, interval)
        self.depth = 0
        self.pending = []
        self.internal = False
        self.schema_dirty = False
        self.tables = {}
        self.triggers = []
        self.objects = ()
        self.sequence = ()
        if connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='trigger' LIMIT 1"
        ).fetchone():
            raise ValueError("asynchronous memory mode does not support persistent SQL triggers")
        # 本模式每条 SQL 自动提交到内存；跨语句业务操作由 db.run 收集成写盘批次。
        connection.isolation_level = None
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA recursive_triggers=ON")
        connection.create_function("_ofps_pack_row", -1, lambda *values: pickle.dumps(values))
        connection.execute(
            "CREATE TEMP TABLE _ofps_write_log (table_name TEXT, kind TEXT, data BLOB)"
        )
        self._install()
        self.sequence = self._sequences()
        self.total_changes = connection.total_changes
        connection.set_authorizer(self._authorize)

    def _authorize(self, action, first, second, database, origin):
        if self.internal:
            return sqlite3.SQLITE_OK
        if database == "temp" and first and first.startswith("_ofps_"):
            if action == sqlite3.SQLITE_DROP_TEMP_TRIGGER and self.schema_dirty and first in self.triggers:
                return sqlite3.SQLITE_OK
            if action != sqlite3.SQLITE_READ and origin not in self.triggers:
                return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_ALTER_TABLE and first == "temp" and second.startswith("_ofps_"):
            return sqlite3.SQLITE_DENY
        if action in self._UNSUPPORTED_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA and second is not None:
            # 这些设置可移除捕获触发器或更改替换写入的捕获语义。
            if first.lower() in (
                "recursive_triggers", "temp_store", "writable_schema", "schema_version",
                "user_version", "application_id",
            ):
                return sqlite3.SQLITE_DENY
        if action in self._SCHEMA_ACTIONS and (database == "main" or first == "main"):
            self.schema_dirty = True
        return sqlite3.SQLITE_OK

    def _objects(self):
        return tuple(self.connection.execute(
            "SELECT type,name FROM sqlite_schema "
            "WHERE type IN ('table','view','trigger') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'trigger' THEN 0 WHEN 'view' THEN 1 ELSE 2 END,name"
        ))

    def _install(self):
        connection = self.connection
        for name in self.triggers:
            connection.execute("DROP TRIGGER IF EXISTS temp." + _identifier(name))
        self.triggers.clear()
        self.tables.clear()
        self.objects = self._objects()
        for kind, table in self.objects:
            if kind != "table":
                continue
            quoted = _identifier(table)
            info = tuple(connection.execute(
                "PRAGMA main.table_xinfo(" + quoted + ")"
            ))
            columns = tuple(row[1] for row in info if row[6] == 0)
            rowid = next((name for name in ("rowid", "_rowid_", "oid")
                          if name not in {column.lower() for column in columns}), None)
            sql = connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (table,),
            ).fetchone()[0]
            without_rowid = re.search(r"\)\s*WITHOUT\s+ROWID(?:\s*,\s*STRICT)?\s*$", sql, re.I) is not None
            if rowid is None and not without_rowid:
                raise ValueError("asynchronous memory mode needs an unshadowed rowid: " + table)
            if without_rowid:
                keys = tuple(row[1] for row in sorted(info, key=lambda row: row[5]) if row[5])
                fields = columns
            else:
                keys = (rowid,)
                fields = (rowid,) + columns
            insert = "INSERT OR REPLACE INTO " + quoted + " (" + ",".join(
                _identifier(column) for column in fields
            ) + ") VALUES (" + ",".join("?" for _ in fields) + ")"
            delete = "DELETE FROM " + quoted + " WHERE " + " AND ".join(
                _identifier(key) + " IS ?" for key in keys
            )
            self.tables[table] = (insert, delete, len(keys), fields)
            for event in ("INSERT", "UPDATE", "DELETE"):
                name = "_ofps_capture_" + str(len(self.triggers))
                if event == "DELETE":
                    values = ",".join("OLD." + _identifier(key) for key in keys)
                else:
                    values = ",".join("NEW." + _identifier(column) for column in fields)
                    if event == "UPDATE":
                        values = ",".join("OLD." + _identifier(key) for key in keys) + "," + values
                connection.execute(
                    "CREATE TEMP TRIGGER " + _identifier(name) + " AFTER " + event
                    + " ON main." + quoted + " BEGIN INSERT INTO _ofps_write_log VALUES ("
                    + "'" + table.replace("'", "''") + "','" + event + "',"
                    + "_ofps_pack_row(" + values + ")); END"
                )
                self.triggers.append(name)
        self.has_sequence = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'"
        ).fetchone() is not None

    def _sequences(self):
        if not self.has_sequence:
            return ()
        return tuple(self.connection.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name"))

    def _snapshot(self):
        """控制台 DDL 后复制精确行值及隐藏 rowid，不能用会重排行号的 iterdump。"""
        schema = tuple(self.connection.execute(
            "SELECT type,name,sql FROM sqlite_schema "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ))
        commands = [(sql, ()) for kind, _, sql in schema if kind == "table"]
        for table, (insert, _, _, fields) in self.tables.items():
            query = "SELECT " + ",".join(_identifier(field) for field in fields)
            query += " FROM " + _identifier(table)
            commands.extend((insert, row) for row in self.connection.execute(query))
        if self.has_sequence:
            commands.append(("DELETE FROM sqlite_sequence", ()))
            commands.extend(("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", row)
                            for row in self._sequences())
        commands.extend((sql, ()) for kind, _, sql in schema if kind != "table")
        return tuple(commands)

    def _collect(self):
        connection = self.connection
        if self.schema_dirty:
            objects = tuple(dict.fromkeys(self.objects + self._objects()))
            drops = tuple("DROP " + kind.upper() + " IF EXISTS " + _identifier(name)
                          for kind, name in objects)
            connection.execute("DELETE FROM temp._ofps_write_log")
            self._install()
            # 控制台 DDL 很少见；以真实内存快照重建，支持 CREATE TABLE AS SELECT 等语句。
            self.pending.append(("reset", (drops, self._snapshot())))
            self.schema_dirty = False
            self.sequence = self._sequences()
        else:
            commands = []
            if connection.total_changes != self.total_changes:
                for table, kind, data in connection.execute(
                    "SELECT table_name,kind,data FROM temp._ofps_write_log ORDER BY rowid"
                ):
                    values = pickle.loads(data)
                    insert, delete, width, _ = self.tables[table]
                    if kind in ("DELETE", "UPDATE"):
                        commands.append((delete, values[:width]))
                    if kind != "DELETE":
                        commands.append((insert, values[width:] if kind == "UPDATE" else values))
                connection.execute("DELETE FROM temp._ofps_write_log")
            # INSERT OR IGNORE 也可能推进自增序列，且不增加 total_changes。
            sequence = self._sequences()
            if sequence != self.sequence:
                commands.append(("DELETE FROM sqlite_sequence", ()))
                commands.extend(("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", row)
                                for row in sequence)
                self.sequence = sequence
            if commands:
                self.pending.append(("sql", tuple(commands)))
        self.total_changes = connection.total_changes

    @contextmanager
    def capture(self):
        self.writer.check()
        self.depth += 1
        try:
            yield
        finally:
            self.internal = True
            try:
                self._collect()
            finally:
                self.internal = False
                self.depth -= 1
            if not self.depth and self.pending:
                changes, self.pending = tuple(self.pending), []
                self.writer.submit(changes)

    def start(self):
        self.writer.start()

    def flush(self):
        self.writer.flush()

    def close(self):
        if self.writer.thread is not None:
            self.writer.close()
        self.connection.set_authorizer(None)

    def abort(self):
        """初始化错误正在向上传播：终止线程，不覆盖原始错误、不回写内存。"""
        self.writer.stop()
        self.connection.set_authorizer(None)
