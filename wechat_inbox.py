"""收件箱存储：监控抓到、过了组过滤的消息，加上已读、收藏、所属组、投递结果，以及给菜单栏 app 拉的事件。

SQLite 单文件（config 同级的 inbox.db，权限 600），仅本机自用。每次操作新开一个连接（WAL 模式，别的线程、
别的进程读不被写堵住），写操作再套一把锁，同一时刻只有一个线程在写。收到的记录已经是对外记录
（wechat_records.public 的结果，没有下划线开头的内部字段），原样存、原样给回；已读、收藏、所属组放在表里，
不混进记录。字段说明见 docs/message-json.md。
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import weakref

EVENT_KINDS = ("message", "error")
EVENT_DAYS = 7  # 事件只留 7 天，app 早就拉走了
VIEWS = ("unread", "all", "starred")
TIME_FMT = "%Y-%m-%d %H:%M:%S"  # 事件的时间，和投递结果里的时间同一种写法
BATCH = 500  # IN (...) 一次最多放几个，别超过 SQLite 的变量个数上限
MANUAL = "manual"  # 手动发送的投递结果记在这个组下：不属于哪个监控组，看任何组都带上
# 投递状态：queued 排进了发件流、sent 发出、taken 被拉取口取走、failed 搁置（或旧投递失败）。
# 旧版写的行（和没带 state 的结果）是空的，给出去时按 ok 补成 sent / failed
STATES = ("queued", "sent", "taken", "failed")
CORRUPT = (11, 26)  # SQLITE_CORRUPT、SQLITE_NOTADB：库本身坏了（扩展错误码取低 8 位比）

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, ts INTEGER NOT NULL, chat_id TEXT NOT NULL, record TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0, starred INTEGER NOT NULL DEFAULT 0, added REAL NOT NULL);
CREATE INDEX IF NOT EXISTS messages_ts ON messages (ts, id);
CREATE INDEX IF NOT EXISTS messages_chat_ts ON messages (chat_id, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS messages_read ON messages (read, id);
CREATE INDEX IF NOT EXISTS messages_unread_ts ON messages (ts DESC, id DESC) WHERE read = 0;
CREATE INDEX IF NOT EXISTS messages_starred_ts ON messages (ts DESC, id DESC) WHERE starred = 1;
CREATE INDEX IF NOT EXISTS messages_yb_ts ON messages (ts DESC, id DESC) WHERE instr(record, '"yuanbao"') > 0;
CREATE TABLE IF NOT EXISTS memberships (
    msg_id TEXT NOT NULL, group_id TEXT NOT NULL, PRIMARY KEY (msg_id, group_id));
CREATE INDEX IF NOT EXISTS memberships_group ON memberships (group_id, msg_id);
CREATE TABLE IF NOT EXISTS deliveries (
    msg_id TEXT NOT NULL, group_id TEXT NOT NULL, dest_id TEXT NOT NULL, dest_name TEXT NOT NULL,
    ok INTEGER NOT NULL, detail TEXT NOT NULL, time TEXT NOT NULL, state TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (msg_id, group_id, dest_id));
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, group_id TEXT NOT NULL, msg_id TEXT NOT NULL,
    text TEXT NOT NULL, time TEXT NOT NULL, quiet INTEGER NOT NULL DEFAULT 0);
"""

_INSTANCES: weakref.WeakSet[Inbox] = weakref.WeakSet()


def _add_state(db) -> None:
    """旧版建的库 deliveries 没有 state 列：补上（老行是空的）。"""
    if "state" not in {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}:
        db.execute("ALTER TABLE deliveries ADD COLUMN state TEXT NOT NULL DEFAULT ''")


def _chunks(items: list):
    for i in range(0, len(items), BATCH):
        part = items[i:i + BATCH]
        yield part, ",".join("?" * len(part))


class Inbox:
    """inbox.db 的读写。`path` 是公开的：监控引擎写库失败的那条路径靠换掉它来测。

    打开时出事不挡控制台起来，`recovered` 是给日志的一句话，没出事是空字符串：
    - 库本身坏了（不是 SQLite 文件、损坏）：坏的连同 -wal、-shm 改名成 inbox.db.broken-<年月日-时分秒> 留着，新建一个空的；
    - 别的毛病（只读、磁盘满、被别的连接锁住、没权限）：库没坏，不挪走，照原样用着，读得出来的照样读，写的时候再报错。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._conn_lock = threading.Lock()
        self._tls = threading.local()
        self._conns: dict[int, tuple[tuple, sqlite3.Connection]] = {}
        self._has_state_col = False
        self.version = 0  # 每写一次库加 1（含标已读、收藏）
        self.rev = 0  # 只数「库里多了消息」：收进新消息、已有的消息第一次进某个组；标已读、标未读、收藏、清理都不动它
        self.recovered = ""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for other in list(_INSTANCES):
            if other is not self and Path(other.path) == self.path:
                other.close()
        _INSTANCES.add(self)
        try:
            self._open()
        except (sqlite3.DatabaseError, OSError) as e:
            self.close()
            if getattr(e, "sqlite_errorcode", 0) & 0xFF in CORRUPT:
                broken = self.path.with_name(self.path.name + ".broken-" + time.strftime("%Y%m%d-%H%M%S"))
                for suffix in ("", "-wal", "-shm"):
                    old = self.path.with_name(self.path.name + suffix)
                    if old.exists():
                        os.replace(old, broken.with_name(broken.name + suffix))
                self._open()
                self.recovered = "监控记录数据库坏了（%s），已改名为 %s 留着，新建了一个空的" % (e, broken.name)
            else:
                self.recovered = "监控记录数据库现在写不进去（%s），没动它，先照原样用着" % (getattr(e, "strerror", None) or e)
            print(self.recovered, file=sys.stderr)

    def close(self) -> None:
        """关掉当前实例各线程缓存的持久连接。若磁盘上的 -wal 已被外部删掉，不再把旧连接里的未落盘页刷回主库。"""
        with self._conn_lock:
            items = list(self._conns.values())
            self._conns.clear()
        self._tls = threading.local()
        no_ckpt = not self.path.with_name(self.path.name + "-wal").exists()
        for _, conn in items:
            try:
                if no_ckpt and hasattr(conn, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
                    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                conn.close()
            except sqlite3.Error:
                pass

    def _open(self) -> None:
        if not self.path.exists():  # 先按 600 建出空文件，WAL 的附属文件才不会比它宽松
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._db(write=True) as db:
            db.executescript(SCHEMA)
            _add_state(db)
            self._has_state_col = True
        with self._db() as db:
            try:
                db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
        os.chmod(self.path, 0o600)

    def _file_ident(self, target: Path) -> tuple | None:
        try:
            st = os.stat(target)
            return (str(target), st.st_dev, st.st_ino, id(sqlite3.connect))
        except OSError:
            return None

    def _drop_thread_conn(self) -> None:
        tid = threading.get_ident()
        entry = getattr(self._tls, "entry", None)
        self._tls.entry = None
        with self._conn_lock:
            popped = self._conns.pop(tid, None)
        for item in (entry, popped):
            if item is not None:
                try:
                    item[1].close()
                except sqlite3.Error:
                    pass

    def _get_conn(self) -> sqlite3.Connection:
        target = Path(self.path)
        ident = self._file_ident(target)
        entry = getattr(self._tls, "entry", None)
        if entry is not None:
            if ident is not None and entry[0] == ident:
                return entry[1]
            self._drop_thread_conn()
        conn = sqlite3.connect(target, timeout=5, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA synchronous=NORMAL",
                "PRAGMA temp_store=MEMORY",
                "PRAGMA cache_size=-8000",
            ):
                try:
                    conn.execute(pragma)
                except sqlite3.OperationalError:
                    pass
        except BaseException:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise
        new_ident = self._file_ident(target) or (str(target), -1, -1, id(sqlite3.connect))
        pair = (new_ident, conn)
        self._tls.entry = pair
        with self._conn_lock:
            old = self._conns.pop(threading.get_ident(), None)
            self._conns[threading.get_ident()] = pair
        if old is not None and old[1] is not conn:
            try:
                old[1].close()
            except sqlite3.Error:
                pass
        return conn

    @contextmanager
    def _db(self, write: bool = False):
        """线程本地持久连接（按路径 + inode 自动识别换库/删库重连）；正常退出提交、出错回滚。"""
        with self._lock if write else nullcontext():
            conn = self._get_conn()
            try:
                if conn.in_transaction:
                    conn.rollback()
                with conn:
                    yield conn
                if write:
                    self.version += 1
            except (sqlite3.DatabaseError, OSError):
                self._drop_thread_conn()
                raise

    # —— 消息 ——

    def add(self, group_id: str, records: list, read: bool = False) -> list:
        """记录进收件箱，返回对这个组是新的消息 id（按传入顺序）：消息别的组早收过、只是第一次进这个组的也算，
        这个组里已有的不算（重复传、重试都不会再返回）。消息已有的只补上这个组，已读、收藏不动。
        read：第一次进收件箱的消息直接算已读（回填用；和插入同一个事务，不会先冒一下未读）。已有的消息不管它，
        已读跟着消息走：别的组没读的还是没读。
        rev：这次有消息或组关系真的写进去了，事务提交之后加 1（一次最多加 1）；写失败回滚了不加。"""
        new, changed = [], False
        with self._db(write=True) as db:
            for r in records:
                if not isinstance(r, dict) or not isinstance(r.get("id"), str):
                    continue
                chat = r.get("chat")
                chat_id = chat.get("id") if isinstance(chat, dict) and chat.get("id") else r["id"].rsplit(":", 1)[0]
                try:
                    ts = int(r.get("timestamp") or 0)
                except (TypeError, ValueError):
                    ts = 0
                inserted = db.execute("INSERT OR IGNORE INTO messages (id, ts, chat_id, record, read, added) VALUES (?, ?, ?, ?, ?, ?)",
                                      (r["id"], ts, chat_id, json.dumps(r, ensure_ascii=False), int(bool(read)), time.time())).rowcount == 1
                joined = db.execute("INSERT OR IGNORE INTO memberships (msg_id, group_id) VALUES (?, ?)", (r["id"], group_id)).rowcount == 1
                if joined:
                    new.append(r["id"])
                changed = changed or inserted or joined
        if changed:  # 提交之后才加：页面看到 rev 变了再去读，一定读得到这批
            with self._lock:  # 上面的写锁已经放开；加在锁里，几个线程同时 add 也不丢
                self.rev += 1
        return new

    def members(self, group_id: str, ids: list) -> set:
        """这些 id 里已经在这个组里的（只读）。回填先存 JSON、再进收件箱：存之前用它挑出这个组还没有的。"""
        found = set()
        with self._db() as db:
            for part, marks in _chunks(list(ids)):
                found.update(r[0] for r in db.execute(f"SELECT msg_id FROM memberships WHERE group_id = ? AND msg_id IN ({marks})", [group_id, *part]))
        return found

    def get(self, msg_id: str):
        """一条消息的对外记录（不带已读、收藏这些状态，可以直接拿去投递）；不在收件箱里返回 None。"""
        with self._db() as db:
            row = db.execute("SELECT record FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return json.loads(row["record"]) if row else None

    def yuanbao_answers(self, limit: int = 500) -> list:
        """元宝回来的答案：记录里有 yuanbao.answer（去掉空白后不空）、yuanbao.channels 至少一条的，新的在前（同一秒按 id 倒序），
        最多 limit 条；不分组。给视频号页把总结配给下载的视频用。给回的是完整的对外记录（同 get，没有已读、收藏这些状态）；
        yuanbao 字段格式不对的（不是字典、answer 不是字符串、channels 不是列表）跳过。"""
        if limit <= 0:
            return []
        found = []
        with self._db() as db:
            # instr 走部分索引 messages_yb_ts；正文里碰巧有这个词的，下面再按字段验
            with closing(db.execute("SELECT record FROM messages WHERE instr(record, '\"yuanbao\"') > 0 ORDER BY ts DESC, id DESC")) as cur:
                for row in cur:
                    if len(found) >= limit:
                        break
                    record = json.loads(row["record"])
                    yb = record.get("yuanbao")
                    if (isinstance(yb, dict) and isinstance(yb.get("answer"), str) and yb["answer"].strip()
                            and isinstance(yb.get("channels"), list) and yb["channels"]):
                        found.append(record)
        return found

    def record_delivery(self, msg_ids: list, group_id: str, results: list, force: bool = False) -> None:
        """记下这些消息投给各目的地的结果（{id, name, ok, detail, time, state?}）；同一个组里同一条同一目的地只留最新。
        state 见 STATES，没带的留空（给出去时按 ok 补）。排队中（queued）不盖过已经记下的 sent / taken / failed：
        入队之后发送线程可能抢先发完、记了结果，入队那边再记「排队中」会把它盖回去。
        force：排队中也照盖（搁置的批次重试时，页面要重新显示排队中）。"""
        if not msg_ids or not results:
            return
        force_i = int(bool(force))
        params = []
        for msg_id in msg_ids:
            for r in results:
                state = r.get("state") if r.get("state") in STATES else ""
                params.append((
                    msg_id, group_id, r["id"], r.get("name", ""), int(bool(r.get("ok"))),
                    r.get("detail", ""), r.get("time", ""), state,
                    msg_id, state, force_i, msg_id, group_id, r["id"],
                ))
        with self._db(write=True) as db:
            if not self._has_state_col:
                _add_state(db)  # 打开时库被锁住、没补上列的，这里补一次
                self._has_state_col = True
            db.executemany(
                "INSERT OR REPLACE INTO deliveries (msg_id, group_id, dest_id, dest_name, ok, detail, time, state) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM messages WHERE id = ?) "  # 已经清掉的不再记
                "AND (? <> 'queued' OR ? OR NOT EXISTS (SELECT 1 FROM deliveries WHERE msg_id = ? AND group_id = ? AND dest_id = ? "
                "AND state IN ('sent', 'taken', 'failed')))",
                params,
            )

    def list(self, group_id, view: str, before, limit: int, chat_id=None) -> dict:
        """一页消息，新的在前（同一秒按 id 倒序）。group_id 为 None 是「全部」（一条只出现一次）；chat_id 不为 None 只要这个会话的。

        before 取 ts < before 的；同一秒的消息不会被页边界切开（宁可这一页多给几条），不然下一页漏掉剩下的。"""
        if view not in VIEWS:
            raise ValueError("视图只能是 " + " / ".join(VIEWS))
        where, args = [], []
        if group_id is not None:
            where.append("m.id IN (SELECT msg_id FROM memberships WHERE group_id = ?)")
            args.append(group_id)
        if chat_id is not None:
            where.append("m.chat_id = ?")
            args.append(chat_id)
        if view != "all":
            where.append("m.read = 0" if view == "unread" else "m.starred = 1")
        if before is not None:
            where.append("m.ts < ?")
            args.append(before)
        cond = " AND ".join(where) or "1"
        limit = max(1, limit)
        with self._db() as db:
            rows = db.execute(f"SELECT * FROM messages m WHERE {cond} ORDER BY m.ts DESC, m.id DESC LIMIT ?", (*args, limit + 1)).fetchall()
            has_more = len(rows) > limit
            if has_more and rows[limit]["ts"] == rows[limit - 1]["ts"]:
                last = rows[limit - 1]
                rows = rows[:limit] + db.execute(f"SELECT * FROM messages m WHERE {cond} AND m.ts = ? AND m.id < ? ORDER BY m.id DESC",
                                                 (*args, last["ts"], last["id"])).fetchall()
                has_more = db.execute(f"SELECT 1 FROM messages m WHERE {cond} AND m.ts < ? LIMIT 1", (*args, last["ts"])).fetchone() is not None
            else:
                rows = rows[:limit]
            return {"items": self._items(db, rows, group_id), "has_more": has_more}

    def chats(self, group_id: str = None, unread_only: bool = False) -> list:
        """按会话汇总，最新一条的时间倒序（同一秒按会话 id）：[{id, name, kind, groups, timestamp, unread, last}]。
        last 是这个会话最新一条（同 list 的一项）、timestamp 是它的时间，name、kind 取它记录里的 chat（名字空就用会话 id）；
        groups 是这个会话的消息所属的全部监控组（按第一次进组的先后）：组删了、消息因为收藏留下来的会话是空的，「全部」里照样列。
        group_id 不为 None：只看这个组里的消息，没有消息在这个组的会话不列，未读数、时间、last 也只算这个组的（和 list 对得上）；
        unread_only：只列有未读的。"""
        cond, args, latest_cond = ("1", [], "1") if group_id is None else (
            "m.id IN (SELECT msg_id FROM memberships WHERE group_id = ?)", [group_id],
            "EXISTS (SELECT 1 FROM memberships WHERE msg_id = m.id AND group_id = ?)")
        with self._db() as db:
            db.execute("BEGIN")  # 下面几条查询看同一个快照：中途有写入、清理，会话和它的最新一条也不会错开
            found = db.execute(f"SELECT m.chat_id, MAX(m.ts) AS latest, SUM(m.read = 0) AS unread FROM messages m WHERE {cond} GROUP BY m.chat_id "
                               f"{'HAVING unread > 0 ' if unread_only else ''}ORDER BY latest DESC, m.chat_id", args).fetchall()
            # 每个会话取最新一条：组的条件写成按这条消息查 memberships 的 EXISTS（主键 (msg_id, group_id)），
            # 别用 IN (SELECT …)：那样每个会话都把整个组的 id 重建一遍，大库里按组汇总要几秒
            lasts = self._items(db, [db.execute(f"SELECT * FROM messages m WHERE {latest_cond} AND m.chat_id = ? ORDER BY m.ts DESC, m.id DESC LIMIT 1",
                                                (*args, r["chat_id"])).fetchone() for r in found], group_id)
            groups = {}
            for g in db.execute("SELECT m.chat_id, g.group_id FROM messages m JOIN memberships g ON g.msg_id = m.id "
                                "GROUP BY m.chat_id, g.group_id ORDER BY MIN(g.rowid)"):
                groups.setdefault(g["chat_id"], []).append(g["group_id"])
        result = []
        for r, last in zip(found, lasts):
            chat = last.get("chat") if isinstance(last.get("chat"), dict) else {}
            name, kind = chat.get("name"), chat.get("kind")
            result.append({"id": r["chat_id"], "name": name if isinstance(name, str) and name else r["chat_id"],
                           "kind": kind if isinstance(kind, str) else "", "groups": groups.get(r["chat_id"], []),
                           "timestamp": r["latest"], "unread": r["unread"], "last": last})
        return result

    def groups_summary(self, group_ids: list) -> dict:
        """左栏「全部会话 ▾」要的摘要：{"all": {"last", "unread"}, "groups": [{"id", "last", "unread"}]}，groups 按传入的顺序（没收过消息的组也给）。
        last 是最新一条（同 chats() 的 last：「全部」的同没按组筛，各组的同按这个组筛）、没有消息是 None；unread 取自 unread_counts。
        每个组取最新一条的组条件写成按这条消息查 memberships 的 EXISTS，同 chats()：别用 IN (SELECT …)，那样每个组都把整个组的 id 重建一遍。"""
        counts = self.unread_counts()
        with self._db() as db:
            db.execute("BEGIN")  # 几个组看同一个快照，「全部」的最新一条不会和各组的错开

            def latest(group_id):
                cond, args = ("1", []) if group_id is None else (
                    "EXISTS (SELECT 1 FROM memberships WHERE msg_id = m.id AND group_id = ?)", [group_id])
                row = db.execute(f"SELECT * FROM messages m WHERE {cond} ORDER BY m.ts DESC, m.id DESC LIMIT 1", args).fetchone()
                return self._items(db, [row], group_id)[0] if row else None
            everything = {"last": latest(None), "unread": counts["all"]}
            groups = [{"id": gid, "last": latest(gid), "unread": counts.get(gid, 0)} for gid in group_ids]
        return {"all": everything, "groups": groups}

    def chats_of(self, ids: list) -> list:
        """这些消息所在的会话 id，去重，按第一次出现的顺序；不在收件箱里的 id 跳过（只读）。"""
        chat_of = {}
        with self._db() as db:
            for part, marks in _chunks(list(ids)):
                chat_of.update(db.execute(f"SELECT id, chat_id FROM messages WHERE id IN ({marks})", part).fetchall())
        return list(dict.fromkeys(chat_of[i] for i in ids if i in chat_of))

    def chat_unread(self, chat_ids: list) -> dict:
        """{会话 id: 这个会话现在的未读数}，传进来的每个都有，没有未读的是 0。不分组：这个会话所有组里的未读都算（同 unread_counts 的 all）。"""
        found = {chat: 0 for chat in chat_ids}
        with self._db() as db:
            for part, marks in _chunks(list(found)):  # 先去了重再分批：同一个会话不会跨两批算两遍
                found.update(db.execute(f"SELECT chat_id, COUNT(*) FROM messages WHERE read = 0 AND chat_id IN ({marks}) GROUP BY chat_id", part).fetchall())
        return found

    def _items(self, db, rows: list, group_id) -> list:
        """记录 + read、starred、groups、deliveries。投递结果：看某个组给这个组的加上手动发送的；「全部」里是所有的；
        同一目的地都只留最新一次（按写入先后）。每个投递带 state，空的（旧版的行）按 ok 补成 sent / failed；
        只读的旧库补不了列，也照这样补。"""
        groups, deliveries = {}, {}
        for part, marks in _chunks([r["id"] for r in rows]):
            for g in db.execute(f"SELECT msg_id, group_id FROM memberships WHERE msg_id IN ({marks}) ORDER BY rowid", part):
                groups.setdefault(g["msg_id"], []).append(g["group_id"])
            extra, extra_args = ("", []) if group_id is None else (" AND group_id IN (?, ?)", [group_id, MANUAL])
            for d in db.execute(f"SELECT * FROM deliveries WHERE msg_id IN ({marks}){extra} ORDER BY rowid", part + extra_args):
                state = d["state"] if "state" in d.keys() else ""
                deliveries.setdefault(d["msg_id"], {})[d["dest_id"]] = {
                    "id": d["dest_id"], "name": d["dest_name"], "ok": bool(d["ok"]), "detail": d["detail"], "time": d["time"],
                    "group_id": d["group_id"], "state": state or ("sent" if d["ok"] else "failed")}
        return [{**json.loads(r["record"]), "read": bool(r["read"]), "starred": bool(r["starred"]),
                 "groups": groups.get(r["id"], []), "deliveries": list(deliveries.get(r["id"], {}).values())} for r in rows]

    def mark_read(self, ids: list = None, group_id: str = None, everything: bool = False, chat_id: str = None) -> None:
        """标已读：指定的几条 / 这个组的全部 / 这个会话的全部 / 所有。已读跟着消息走，共有的消息在别的组里也是已读。"""
        with self._db(write=True) as db:
            if everything:
                db.execute("UPDATE messages SET read = 1")
            if group_id is not None:
                db.execute("UPDATE messages SET read = 1 WHERE id IN (SELECT msg_id FROM memberships WHERE group_id = ?)", (group_id,))
            if chat_id is not None:
                db.execute("UPDATE messages SET read = 1 WHERE chat_id = ?", (chat_id,))
            for part, marks in _chunks(list(ids or [])):
                db.execute(f"UPDATE messages SET read = 1 WHERE id IN ({marks})", part)

    def mark_unread(self, ids: list) -> None:
        """把这几条标回未读（不在收件箱里的 id 跳过）。"""
        with self._db(write=True) as db:
            for part, marks in _chunks(list(ids)):
                db.execute(f"UPDATE messages SET read = 0 WHERE id IN ({marks})", part)

    def star(self, msg_id: str, on: bool) -> None:
        with self._db(write=True) as db:
            if db.execute("UPDATE messages SET starred = ? WHERE id = ?", (int(bool(on)), msg_id)).rowcount == 0:
                raise ValueError("这条消息不在监控记录里")

    def unread_total(self) -> int:
        """总未读数（同一条在几个组里只算一次）。"""
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM messages WHERE read = 0").fetchone()[0]

    def unread_counts(self) -> dict:
        """{"all": 总未读, "<组id>": 这个组的未读}。只有收过消息的组才有，没有的当 0。"""
        with self._db() as db:
            total = db.execute("SELECT COUNT(*) FROM messages WHERE read = 0").fetchone()[0]
            counts = {"all": total}
            for row in db.execute("SELECT group_id FROM memberships GROUP BY group_id"):
                counts[row[0]] = 0
            if total:
                for row in db.execute(
                    "SELECT g.group_id, COUNT(*) FROM messages m "
                    "JOIN memberships g ON g.msg_id = m.id WHERE m.read = 0 GROUP BY g.group_id"
                ):
                    counts[row[0]] = row[1]
        return counts

    # —— 事件（给菜单栏 app 拉） ——

    def add_event(self, kind: str, text: str, group_id: str = "", msg_id: str = "", quiet: bool = False) -> int:
        """记一条事件，返回它的序号。quiet = 免打扰时段内，app 不弹。"""
        if kind not in EVENT_KINDS:
            raise ValueError("事件种类只有 " + "、".join(EVENT_KINDS))
        with self._db(write=True) as db:
            return db.execute("INSERT INTO events (kind, group_id, msg_id, text, time, quiet) VALUES (?, ?, ?, ?, ?, ?)",
                              (kind, group_id, msg_id, text, time.strftime(TIME_FMT), int(bool(quiet)))).lastrowid

    def events_after(self, seq) -> dict:
        """游标之后的事件和最新游标。seq 为 None（app 第一次来）只给最新游标，不给事件。"""
        with self._db() as db:
            # 序号取自增计数而不是现有事件的最大值：事件被清空后游标也不回退
            latest = db.execute("SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'events'), 0)").fetchone()[0]
            rows = [] if seq is None else db.execute("SELECT * FROM events WHERE seq > ? AND seq <= ? ORDER BY seq", (seq, latest)).fetchall()
        return {"seq": latest, "events": [{"seq": e["seq"], "kind": e["kind"], "group_id": e["group_id"], "msg_id": e["msg_id"],
                                           "text": e["text"], "time": e["time"], "quiet": bool(e["quiet"])} for e in rows]}

    # —— 清理 ——

    def purge(self, retention_days: int, now: float) -> int:
        """删 ts 早于 now - 保留天数 且没收藏的消息（连同组关系、投递结果），返回删了几条；0 天 = 一直留，不删。事件另外只留 7 天。"""
        deleted = 0
        with self._db(write=True) as db:
            if retention_days:
                deleted = db.execute("DELETE FROM messages WHERE ts < ? AND starred = 0", (now - retention_days * 86400,)).rowcount
                self._sweep(db)
            db.execute("DELETE FROM events WHERE time < ?", (time.strftime(TIME_FMT, time.localtime(now - EVENT_DAYS * 86400)),))
        return deleted

    def forget_group(self, group_id: str) -> None:
        """监控组删了：删这个组的关系和投递结果；只属于这个组、又没收藏的消息一起删。"""
        with self._db(write=True) as db:
            db.execute("DELETE FROM messages WHERE starred = 0 AND id IN (SELECT msg_id FROM memberships WHERE group_id = ?) "
                       "AND id NOT IN (SELECT msg_id FROM memberships WHERE group_id <> ?)", (group_id, group_id))
            db.execute("DELETE FROM memberships WHERE group_id = ?", (group_id,))
            db.execute("DELETE FROM deliveries WHERE group_id = ?", (group_id,))
            self._sweep(db)

    @staticmethod
    def _sweep(db) -> None:
        """消息删了，它的组关系、投递结果跟着删。"""
        db.execute("DELETE FROM memberships WHERE msg_id NOT IN (SELECT id FROM messages)")
        db.execute("DELETE FROM deliveries WHERE msg_id NOT IN (SELECT id FROM messages)")
