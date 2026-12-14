"""收件箱存储：监控抓到、过了组过滤的消息，加上已读、收藏、所属组、投递结果，以及给菜单栏 app 拉的事件。

SQLite 单文件（config 同级的 inbox.db，权限 600），仅本机自用。每次操作新开一个连接（WAL 模式，别的线程、
别的进程读不被写堵住），写操作再套一把锁，同一时刻只有一个线程在写。收到的记录已经是对外记录
（wechat_records.public 的结果，没有下划线开头的内部字段），原样存、原样给回；已读、收藏、所属组放在表里，
不混进记录。字段说明见 docs/message-json.md。
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time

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
CREATE INDEX IF NOT EXISTS messages_read ON messages (read, id);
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
        self.recovered = ""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._open()
        except (sqlite3.DatabaseError, OSError) as e:
            if getattr(e, "sqlite_errorcode", 0) & 0xFF in CORRUPT:
                broken = self.path.with_name(self.path.name + ".broken-" + time.strftime("%Y%m%d-%H%M%S"))
                for suffix in ("", "-wal", "-shm"):
                    old = self.path.with_name(self.path.name + suffix)
                    if old.exists():
                        os.replace(old, broken.with_name(broken.name + suffix))
                self._open()
                self.recovered = "收件箱数据库坏了（%s），已改名为 %s 留着，新建了一个空的" % (e, broken.name)
            else:
                self.recovered = "收件箱数据库现在写不进去（%s），没动它，先照原样用着" % (getattr(e, "strerror", None) or e)
            print(self.recovered, file=sys.stderr)

    def _open(self) -> None:
        if not self.path.exists():  # 先按 600 建出空文件，WAL 的附属文件才不会比它宽松
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._db(write=True) as db:
            db.executescript(SCHEMA)
            _add_state(db)
        os.chmod(self.path, 0o600)

    @contextmanager
    def _db(self, write: bool = False):
        """新开一个连接；正常退出提交、出错回滚。写操作先拿锁。WAL 是存在库文件里的，写的连接设一次就够，
        读的连接不设（库只读时设不了，读也就读不成了）。"""
        with self._lock if write else nullcontext():
            conn = sqlite3.connect(self.path, timeout=5)
            try:
                conn.row_factory = sqlite3.Row
                if write:
                    conn.execute("PRAGMA journal_mode=WAL")
                with conn:
                    yield conn
            finally:
                conn.close()

    # —— 消息 ——

    def add(self, group_id: str, records: list, read: bool = False) -> list:
        """记录进收件箱，返回对这个组是新的消息 id（按传入顺序）：消息别的组早收过、只是第一次进这个组的也算，
        这个组里已有的不算（重复传、重试都不会再返回）。消息已有的只补上这个组，已读、收藏不动。
        read：第一次进收件箱的消息直接算已读（回填用；和插入同一个事务，不会先冒一下未读）。已有的消息不管它，
        已读跟着消息走：别的组没读的还是没读。"""
        new = []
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
                db.execute("INSERT OR IGNORE INTO messages (id, ts, chat_id, record, read, added) VALUES (?, ?, ?, ?, ?, ?)",
                           (r["id"], ts, chat_id, json.dumps(r, ensure_ascii=False), int(bool(read)), time.time()))
                if db.execute("INSERT OR IGNORE INTO memberships (msg_id, group_id) VALUES (?, ?)", (r["id"], group_id)).rowcount == 1:
                    new.append(r["id"])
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
        found = []
        with self._db() as db:
            # LIKE 先筛掉绝大多数没有 yuanbao 键的；正文里碰巧有这个词的，下面再按字段验
            for row in db.execute("SELECT record FROM messages WHERE record LIKE '%\"yuanbao\"%' ORDER BY ts DESC, id DESC"):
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
        with self._db(write=True) as db:
            _add_state(db)  # 打开时库被锁住、没补上列的，这里补
            for msg_id in msg_ids:
                for r in results:
                    state = r.get("state") if r.get("state") in STATES else ""
                    db.execute(
                        "INSERT OR REPLACE INTO deliveries (msg_id, group_id, dest_id, dest_name, ok, detail, time, state) "
                        "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM messages WHERE id = ?) "  # 已经清掉的不再记
                        "AND (? <> 'queued' OR ? OR NOT EXISTS (SELECT 1 FROM deliveries WHERE msg_id = ? AND group_id = ? AND dest_id = ? "
                        "AND state IN ('sent', 'taken', 'failed')))",
                        (msg_id, group_id, r["id"], r.get("name", ""), int(bool(r.get("ok"))), r.get("detail", ""), r.get("time", ""), state,
                         msg_id, state, int(bool(force)), msg_id, group_id, r["id"]))

    def list(self, group_id, view: str, before, limit: int) -> dict:
        """一页消息，新的在前（同一秒按 id 倒序）。group_id 为 None 是「全部」（一条只出现一次）。

        before 取 ts < before 的；同一秒的消息不会被页边界切开（宁可这一页多给几条），不然下一页漏掉剩下的。"""
        if view not in VIEWS:
            raise ValueError("视图只能是 " + " / ".join(VIEWS))
        where, args = [], []
        if group_id is not None:
            where.append("m.id IN (SELECT msg_id FROM memberships WHERE group_id = ?)")
            args.append(group_id)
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

    def mark_read(self, ids: list = None, group_id: str = None, everything: bool = False) -> None:
        """标已读：指定的几条 / 这个组的全部 / 所有。已读跟着消息走，共有的消息在别的组里也是已读。"""
        with self._db(write=True) as db:
            if everything:
                db.execute("UPDATE messages SET read = 1")
            if group_id is not None:
                db.execute("UPDATE messages SET read = 1 WHERE id IN (SELECT msg_id FROM memberships WHERE group_id = ?)", (group_id,))
            for part, marks in _chunks(list(ids or [])):
                db.execute(f"UPDATE messages SET read = 1 WHERE id IN ({marks})", part)

    def star(self, msg_id: str, on: bool) -> None:
        with self._db(write=True) as db:
            if db.execute("UPDATE messages SET starred = ? WHERE id = ?", (int(bool(on)), msg_id)).rowcount == 0:
                raise ValueError("消息不在收件箱里")

    def unread_total(self) -> int:
        """总未读数（同一条在几个组里只算一次）。"""
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM messages WHERE read = 0").fetchone()[0]

    def unread_counts(self) -> dict:
        """{"all": 总未读, "<组id>": 这个组的未读}。只有收过消息的组才有，没有的当 0。"""
        with self._db() as db:
            counts = {"all": db.execute("SELECT COUNT(*) FROM messages WHERE read = 0").fetchone()[0]}
            for g in db.execute("SELECT g.group_id, COUNT(m.id) AS n FROM memberships g "
                                "LEFT JOIN messages m ON m.id = g.msg_id AND m.read = 0 GROUP BY g.group_id"):
                counts[g["group_id"]] = g["n"]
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
