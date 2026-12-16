"""发件流存储：要推给各目的地、或等目的地来拉的批次，加上「同一条记录对同一个目的地只进一次」的登记、回填任务和运行记录。

SQLite 单文件（config 同级的 outbox.db，权限 600），仅本机自用。连接、加锁的做法照 wechat_inbox.Inbox：每次操作新开一个连接
（WAL，读不被写堵住），写操作先拿锁、再开写事务（别的进程、别的 Outbox 对象写同一个文件也排队）。批次分两种：
记录批（信封，推给 WeImporter、记录型 webhook，也是拉取口给的）和链接批（只有 batch_id、urls，推给前哨链接网关、链接型 webhook）。
协议见 docs/protocol.md。进程里只留一个 Outbox 对象：打开时会把 sending 改回 pending，别的对象打开会误伤正在发的批次。
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from wechat_records import SCHEMA, TAIPEI, public

ENVELOPE_MAX_RECORDS = 100  # 一批最多几条记录
ENVELOPE_MAX_BYTES = 1_000_000  # 一批信封序列化后最多几个字节
LINKS_MAX = 50  # 一个链接批最多几个链接（前哨链接网关的上限）
FEED_LIMIT_MAX = 50  # 拉取口一次最多给几批
KEEP_DONE_DAYS = 7  # 发完、确认过、丢弃的批次和运行记录留几天
BACKOFF = (30, 120, 600, 1800, 3600)  # 失败后第 1、2、3…次重试的等待秒数，之后一直是最后一个
GIVE_UP_SEC = 86400  # 从第一次失败起满这么久还没发出去，搁置（不从建批算：睡了两天醒来网断一会儿，积压的不该一失败就搁置）
RETRY_AFTER_MAX = 3600  # 对方的 Retry-After 最多听这么久
KINDS = ("backfill", "live", "manual")
BATCH = 500  # IN (...) 一次最多放几个，别超过 SQLite 的变量个数上限
ACTIVE_JOBS = ("scanning", "ready", "running")
JOB_FIELDS = ("state", "chats", "total", "queued", "zip", "error")
WIDEST_SEQ = 2 ** 63 - 1  # 量信封大小时 seq 先按最宽的算（SQLite 自增 id 的上限），实际只会更短
TIME_FMT = "%Y-%m-%d %H:%M:%S"

TABLES = """
CREATE TABLE IF NOT EXISTS batches (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, dest_id TEXT NOT NULL, group_id TEXT NOT NULL,
    kind TEXT NOT NULL, body TEXT NOT NULL, n INTEGER NOT NULL, pull INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '', created REAL NOT NULL, done_at REAL,
    first_failed_at REAL, sending_at REAL, UNIQUE (dest_id, batch_id));
CREATE INDEX IF NOT EXISTS batches_status ON batches (dest_id, status, seq);
CREATE INDEX IF NOT EXISTS batches_parked ON batches (dest_id, seq, batch_id, n, last_error, created) WHERE status = 'parked';
CREATE INDEX IF NOT EXISTS batches_done ON batches (dest_id, status, done_at);
CREATE INDEX IF NOT EXISTS batches_due ON batches (dest_id, seq, next_at) WHERE status = 'pending' AND pull = 0;
CREATE TABLE IF NOT EXISTS holds (
    dest_id TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT NOT NULL, permanent INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS items (
    dest_id TEXT NOT NULL, record_id TEXT NOT NULL, batch_id TEXT, PRIMARY KEY (dest_id, record_id));
CREATE INDEX IF NOT EXISTS items_batch ON items (dest_id, batch_id);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, start_ts INTEGER, then_run INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'scanning', chats TEXT NOT NULL DEFAULT '[]', total INTEGER NOT NULL DEFAULT 0,
    queued INTEGER NOT NULL DEFAULT 0, zip TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_group ON jobs (group_id, id);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, kind TEXT NOT NULL, source_id TEXT NOT NULL, chat TEXT NOT NULL,
    count INTEGER NOT NULL, ms INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS runs_time ON runs (time);
"""
ADDED_COLUMNS = {"first_failed_at": "REAL", "sending_at": "REAL"}  # 后加的列：旧库打开时补上
RECEIPT_KEYS = ("batch_id", "total", "status")  # 回执只存这几项（对方回多大都不照存）
# batches_parked、batches_done、batches_due 是给 status、due（每 2 秒一次）的覆盖索引：正文（最大 1 MB）存在行里，排在它后面的列
# （next_at、last_error、created、done_at）要顺着溢出页读过去，积压 1500 批时一次要 0.4–0.5 秒；走索引就不碰行


def links_mode(dest: dict) -> bool:
    """这个目的地要的是链接批（只有 batch_id、urls）：前哨链接网关，和 content 选了「链接」的 webhook。"""
    return dest.get("type") == "qianshao" or (dest.get("type") == "webhook" and dest.get("content") == "links")


def push_record(record: dict) -> dict:
    """推出去的记录：对外记录（wechat_records.public）再去掉本机才有意义的 media.file、media.url。不改原记录。"""
    out = public(record)
    if isinstance(out.get("media"), dict):
        out["media"] = {k: v for k, v in out["media"].items() if k not in ("file", "url")}
    return out


def record_batch_id(source_id: str, ids: list) -> str:
    """记录批的 batch_id：同样的记录 id 永远是同一个，和顺序无关。"""
    spec = {"schema": SCHEMA, "source_id": source_id, "ids": sorted(ids)}
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def links_batch_id(urls: list) -> str:
    """链接批的 batch_id，和 wechat_cli / 前哨链接网关的客户端一致。"""
    return hashlib.sha256(json.dumps(sorted(urls), separators=(",", ":")).encode()).hexdigest()


def _size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode())


def _chunks(items: list):
    for i in range(0, len(items), BATCH):
        part = items[i:i + BATCH]
        yield part, ",".join("?" * len(part))


class Outbox:
    """outbox.db 的读写。`path` 是公开的。打开出错直接抛（发件流写不进去，调用方要知道：游标不动，下一轮重来）。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._conn_lock = threading.Lock()
        self._tls = threading.local()
        self._conns: dict[int, tuple[tuple, sqlite3.Connection]] = {}
        self.version = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():  # 先按 600 建出空文件，WAL 的附属文件才不会比它宽松
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._db(write=True) as db:
            db.executescript(TABLES)
            have = {r["name"] for r in db.execute("PRAGMA table_info(batches)")}
            for name, kind in ADDED_COLUMNS.items():
                if name not in have:
                    db.execute(f"ALTER TABLE batches ADD COLUMN {name} {kind}")
            db.execute("UPDATE batches SET status = 'pending' WHERE status = 'sending'")  # 上次发到一半就退出的，重发（batch_id 不变，接收端认得）
        os.chmod(self.path, 0o600)

    def close(self) -> None:
        """关掉当前实例各线程缓存的持久连接。"""
        with self._conn_lock:
            items = list(self._conns.values())
            self._conns.clear()
        self._tls = threading.local()
        for _, conn in items:
            try:
                conn.close()
            except sqlite3.Error:
                pass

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
        conn = sqlite3.connect(target, timeout=10, check_same_thread=False)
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
        """线程本地持久连接；正常退出提交、出错回滚。写操作先拿锁、再 BEGIN IMMEDIATE：「先查有没有、再写」在一个事务里，
        别的进程、别的 Outbox 对象同时写也不会插进中间。"""
        with self._lock if write else nullcontext():
            conn = self._get_conn()
            try:
                if conn.in_transaction:
                    conn.rollback()
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                with conn:
                    yield conn
                if write:
                    self.version += 1
            except (sqlite3.DatabaseError, OSError):
                self._drop_thread_conn()
                raise

    # —— 入队 ——

    def enqueue(self, dest: dict, group: dict, records: list, kind: str, source_id: str, now: float) -> list:
        """记录放进这个目的地的发件流，返回新建的批次 batch_id（按 seq 顺序）。整个过程一个事务：出错什么都不留。

        对这个目的地已经入过队的记录（items 里有）跳过；同一次传入里重复的 id 只算一次；没有字符串 id 的跳过。
        链接型目的地：取每条记录 links 里 kind 为 article 的链接，去重，每 50 个一批；一条记录的链接跨了两批，记在后一批上
        （后一批发出去，这条记录才算发完）；没有文章链接的记录也登记进 items，batch_id 为空 = 「没链接，不用发」。
        其余目的地（拉取口一律在内）：记录批，每批最多 100 条、序列化后不超过 1,000,000 字节。"""
        if kind not in KINDS:
            raise ValueError("kind 只能是 " + " / ".join(KINDS))
        with self._db(write=True) as db:
            candidates, seen = [], set()
            for r in records:
                rid = r.get("id") if isinstance(r, dict) else None
                if not isinstance(rid, str) or rid in seen:
                    continue
                seen.add(rid)
                candidates.append(r)
            existing = set()
            for part, marks in _chunks([r["id"] for r in candidates]):
                existing.update(
                    row[0] for row in db.execute(
                        f"SELECT record_id FROM items WHERE dest_id = ? AND record_id IN ({marks})",
                        (dest["id"], *part),
                    )
                )
            fresh = [r for r in candidates if r["id"] not in existing]
            if links_mode(dest):
                return self._enqueue_links(db, dest, group, fresh, kind, now)
            return self._enqueue_records(db, dest, group, fresh, kind, source_id, now)

    def _enqueue_records(self, db, dest: dict, group: dict, fresh: list, kind: str, source_id: str, now: float) -> list:
        envelope = {"batch_id": "0" * 64, "seq": WIDEST_SEQ, "schema": SCHEMA, "source_id": source_id, "kind": kind,
                    "group": {"id": group["id"], "name": group.get("name", "")}, "records": []}
        base = _size(envelope)  # 空信封的大小；放 n 条 = base + 各条大小之和 + 条与条之间的 n-1 个 ", "
        cuts, cur, used = [], [], 0
        for r in fresh:
            item = push_record(r)
            size = _size(item)
            if cur and (len(cur) >= ENVELOPE_MAX_RECORDS or base + used + size + 2 * len(cur) > ENVELOPE_MAX_BYTES):
                cuts.append(cur)
                cur, used = [], 0
            # 一条自己就超过上限的：cur 是空的，照放，自己成一批（别的记录再放进来必然超限，会另起一批）。不丢它：
            # 接收端愿不愿收是它的事，回 413 就搁置在界面里，总比悄悄丢了强
            cur.append((r["id"], item))
            used += size
        if cur:
            cuts.append(cur)
        new = []
        for part in cuts:
            ids = [rid for rid, _ in part]
            batch_id = record_batch_id(source_id, ids)
            body = {**envelope, "batch_id": batch_id, "records": [item for _, item in part]}
            if self._put(db, dest, group, kind, batch_id, body, len(part), now):
                new.append(batch_id)
            db.executemany("INSERT OR IGNORE INTO items (dest_id, record_id, batch_id) VALUES (?, ?, ?)", [(dest["id"], rid, batch_id) for rid in ids])
        return new

    def _enqueue_links(self, db, dest: dict, group: dict, fresh: list, kind: str, now: float) -> list:
        order, pos, last = [], {}, {}  # 去重后的链接（按首次出现）、链接 → 序号、每条记录最后一个链接的序号
        for r in fresh:
            mine = []
            for link in r.get("links") or []:
                url = link.get("url") if isinstance(link, dict) and link.get("kind") == "article" else None
                if isinstance(url, str) and url:
                    if url not in pos:
                        pos[url] = len(order)
                        order.append(url)
                    mine.append(pos[url])
            last[r["id"]] = max(mine) // LINKS_MAX if mine else None
        new, made = [], []
        for i in range(0, len(order), LINKS_MAX):
            urls = sorted(order[i:i + LINKS_MAX])
            batch_id = links_batch_id(urls)
            if self._put(db, dest, group, kind, batch_id, {"batch_id": batch_id, "urls": urls}, len(urls), now):
                new.append(batch_id)
            made.append(batch_id)  # 撞到已有的同样一批（batch_id 一样，重发无害）就不再建，记录照样指向它
        db.executemany("INSERT OR IGNORE INTO items (dest_id, record_id, batch_id) VALUES (?, ?, ?)",
                       [(dest["id"], rid, None if n is None else made[n]) for rid, n in last.items()])
        return new

    @staticmethod
    def _put(db, dest: dict, group: dict, kind: str, batch_id: str, body: dict, n: int, now: float) -> bool:
        """建一个批次，返回是不是新建的。信封里的 seq 是这一行自增出来的 seq，建好之后补进正文。
        已经有同号的一批（只有链接批会撞：同样的 50 个链接）：它被丢弃了就重开成 pending、计时清零，算新建的——
        不然新消息里的链接记在一个永远不发的批次上。发出去了、还在排队、搁置的照旧。"""
        cur = db.execute("INSERT OR IGNORE INTO batches (batch_id, dest_id, group_id, kind, body, n, pull, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (batch_id, dest["id"], group["id"], kind, "", n, int(dest.get("type") == "pull"), now))
        if cur.rowcount == 0:
            return db.execute("UPDATE batches SET status = 'pending', attempts = 0, next_at = 0, first_failed_at = NULL, last_error = '', done_at = NULL "
                              "WHERE batch_id = ? AND dest_id = ? AND status = 'discarded'", (batch_id, dest["id"])).rowcount == 1
        if "seq" in body:
            body["seq"] = cur.lastrowid
        db.execute("UPDATE batches SET body = ? WHERE seq = ?", (json.dumps(body, ensure_ascii=False), cur.lastrowid))
        return True

    # —— 推送：到点的批次、结果 ——

    def due(self, now: float) -> list:
        """每个推送型目的地（不含拉取口）到点的第一批：status 是 pending、next_at 不晚于 now 里 seq 最小的。
        挂起的目的地（hold：永久的，或 until 还没到）一批都不给。
        一个目的地同一时刻只发一批是发送线程的事（begin 之后再取，给的就是下一批）。"""
        with self._db() as db:
            rows = db.execute("SELECT batch_id, seq, dest_id, group_id, kind, body, attempts, created FROM batches WHERE seq IN "
                              "(SELECT MIN(seq) FROM batches WHERE status = 'pending' AND pull = 0 AND next_at <= ? "
                              "AND dest_id NOT IN (SELECT dest_id FROM holds WHERE permanent = 1 OR until > ?) GROUP BY dest_id) ORDER BY seq",
                              (now, now)).fetchall()
        return [{"batch_id": r["batch_id"], "seq": r["seq"], "dest_id": r["dest_id"], "group_id": r["group_id"], "kind": r["kind"],
                 "body": json.loads(r["body"]), "attempts": r["attempts"], "created": r["created"]} for r in rows]

    def begin(self, batch_id: str, dest_id: str, now: float | None = None) -> None:
        """开始发：pending → sending，记下开始的时间（卡住太久的由 reset_sending 放回去）。"""
        with self._db(write=True) as db:
            db.execute("UPDATE batches SET status = 'sending', sending_at = ? WHERE batch_id = ? AND dest_id = ? AND status = 'pending'",
                       (time.time() if now is None else now, batch_id, dest_id))

    def mark_sent(self, batch_id: str, dest_id: str, receipt: dict, now: float) -> None:
        """发出去了。回执只存 batch_id、total、status（status 截到 100 字）。"""
        kept = {k: receipt[k] for k in RECEIPT_KEYS if isinstance(receipt, dict) and k in receipt}
        if isinstance(kept.get("status"), str):
            kept["status"] = kept["status"][:100]
        with self._db(write=True) as db:
            db.execute("UPDATE batches SET status = 'sent', receipt = ?, last_error = '', done_at = ?, first_failed_at = NULL "
                       "WHERE batch_id = ? AND dest_id = ? AND status IN ('pending', 'sending')",
                       (json.dumps(kept, ensure_ascii=False), now, batch_id, dest_id))

    def mark_failed(self, batch_id: str, dest_id: str, reason: str, now: float, retry_after: float | None = None, permanent: bool = False) -> str:
        """这一次没发成，返回新状态：pending（按退避等一会再发）或 parked（搁置）。attempts 数的就是失败次数。

        搁置：permanent（重试也没用的 4xx）；或从这批第一次失败起满 24 小时（first_failed_at，重试、发出清零）。
        可重试的失败（含满一天搁置的）下次时间 = now + max(Retry-After（最多 3600）, 退避)，发送线程按它挂起这个目的地。
        已经不在 pending / sending 的（搁置了、发出去了）不动，原样返回它的状态；没有这一批抛 KeyError。"""
        with self._db(write=True) as db:
            row = db.execute("SELECT status, attempts, first_failed_at, next_at FROM batches WHERE batch_id = ? AND dest_id = ?",
                             (batch_id, dest_id)).fetchone()
            if row is None:
                raise KeyError(batch_id)
            if row["status"] not in ("pending", "sending"):
                return row["status"]
            attempts = row["attempts"] + 1
            first = now if row["first_failed_at"] is None else row["first_failed_at"]
            if permanent:
                status, next_at = "parked", row["next_at"]
            else:
                status = "parked" if now - first >= GIVE_UP_SEC else "pending"
                next_at = now + max(min(retry_after or 0, RETRY_AFTER_MAX), BACKOFF[min(attempts, len(BACKOFF)) - 1])
            db.execute("UPDATE batches SET status = ?, attempts = ?, next_at = ?, last_error = ?, first_failed_at = ? WHERE batch_id = ? AND dest_id = ?",
                       (status, attempts, next_at, reason, first, batch_id, dest_id))
        return status

    def retry(self, batch_id: str, dest_id: str) -> bool:
        """搁置的批次重来：马上到点，失败次数、第一次失败时间清零，并解除这个目的地的挂起（用户改好了才会点重试）。
        不是搁置的返回 False，什么都不动。"""
        with self._db(write=True) as db:
            ok = db.execute("UPDATE batches SET status = 'pending', attempts = 0, next_at = 0, first_failed_at = NULL "
                            "WHERE batch_id = ? AND dest_id = ? AND status = 'parked'", (batch_id, dest_id)).rowcount == 1
            if ok:
                db.execute("DELETE FROM holds WHERE dest_id = ?", (dest_id,))
            return ok

    def retry_all(self, dest_id: str) -> list:
        """这个目的地搁置的批次全部放回 pending，按 seq 返回放回的 [{"batch_id", "group_id"}]（控制台据此把收件箱里这些记录改回排队中）。
        这个目的地所有排队的批次计时清零（退避中的也马上到点），解除挂起。"""
        with self._db(write=True) as db:
            rows = db.execute("SELECT batch_id, group_id FROM batches WHERE dest_id = ? AND status = 'parked' ORDER BY seq", (dest_id,)).fetchall()
            db.execute("UPDATE batches SET status = 'pending', attempts = 0, next_at = 0, first_failed_at = NULL "
                       "WHERE dest_id = ? AND status IN ('parked', 'pending')", (dest_id,))
            db.execute("DELETE FROM holds WHERE dest_id = ?", (dest_id,))
        return [{"batch_id": r["batch_id"], "group_id": r["group_id"]} for r in rows]

    def discard(self, batch_id: str, dest_id: str, now: float | None = None) -> bool:
        """丢弃搁置的批次（它的记录仍留在 items 里，不会再入队）。不是搁置的返回 False。"""
        with self._db(write=True) as db:
            return db.execute("UPDATE batches SET status = 'discarded', done_at = ? WHERE batch_id = ? AND dest_id = ? AND status = 'parked'",
                              (time.time() if now is None else now, batch_id, dest_id)).rowcount == 1

    def discard_all(self, dest_id: str, now: float | None = None) -> list:
        """这个目的地搁置的、排队的批次全部丢弃（记录仍留在 items 里，不会再入队），解除挂起；正在发的那一批不动。
        按 seq 返回 [{"batch_id", "group_id"}]（控制台据此把收件箱里这些记录记成「已丢弃」）。丢弃的同样 7 天后清。"""
        with self._db(write=True) as db:
            rows = db.execute("SELECT seq, batch_id, group_id FROM batches WHERE dest_id = ? AND status IN ('pending', 'parked') ORDER BY seq",
                              (dest_id,)).fetchall()
            db.executemany("UPDATE batches SET status = 'discarded', done_at = ? WHERE seq = ?",
                           [(time.time() if now is None else now, r["seq"]) for r in rows])
            db.execute("DELETE FROM holds WHERE dest_id = ?", (dest_id,))
        return [{"batch_id": r["batch_id"], "group_id": r["group_id"]} for r in rows]

    def reset_sending(self, now: float, older: float = 600) -> int:
        """开始发超过 older 秒还在 sending 的批次（mark_failed 出了错、线程没了）放回 pending，返回放回了几批。
        一次推送最多 60 秒（wechat_destinations.PUSH_SEC），10 分钟还在发的就是卡住了。"""
        with self._db(write=True) as db:
            return db.execute("UPDATE batches SET status = 'pending' WHERE status = 'sending' AND COALESCE(sending_at, 0) < ?", (now - older,)).rowcount

    # —— 目的地挂起：发送线程按目的地记「不早于」。一批暂时失败 → 挂到这批的下次时间；目的地级的错（令牌、地址、证书）→ 永久挂起，
    # 等用户「全部重试」或「全部丢弃」。挂起中 due 不给这个目的地的任何批次（手动发送 send_now 不看挂起） ——

    def hold(self, dest_id: str, until: float, reason: str, permanent: bool = False) -> None:
        """挂起这个目的地：permanent 一直挂着，否则到 until 为止。再挂一次覆盖原来的。"""
        with self._db(write=True) as db:
            db.execute("INSERT OR REPLACE INTO holds (dest_id, until, reason, permanent) VALUES (?, ?, ?, ?)", (dest_id, until, reason, int(bool(permanent))))

    def release(self, dest_id: str) -> None:
        """解除挂起（发出去一批、用户重试）。没挂起的不出错。"""
        with self._db(write=True) as db:
            db.execute("DELETE FROM holds WHERE dest_id = ?", (dest_id,))

    def holds(self) -> dict:
        """所有挂起：{dest_id: {"until", "reason", "permanent"}}（过期的也在，due 已经不看它了）。"""
        with self._db() as db:
            return {r["dest_id"]: {"until": r["until"], "reason": r["reason"], "permanent": bool(r["permanent"])}
                    for r in db.execute("SELECT dest_id, until, reason, permanent FROM holds")}

    def drop_dest(self, dest_id: str, now: float) -> list:
        """目的地删了：它还没发完的批次（排队的、正在发的、搁置的）都改成丢弃，按 seq 返回 [{"batch_id", "group_id"}]
        （控制台据此把收件箱里这些记录记成失败）。发送线程就不用一批批去发、一批批搁置。丢弃的同样 7 天后清。"""
        with self._db(write=True) as db:
            rows = db.execute("SELECT seq, batch_id, group_id FROM batches WHERE dest_id = ? AND status IN ('pending', 'sending', 'parked') ORDER BY seq",
                              (dest_id,)).fetchall()
            db.executemany("UPDATE batches SET status = 'discarded', done_at = ? WHERE seq = ?", [(now, r["seq"]) for r in rows])
            db.execute("DELETE FROM holds WHERE dest_id = ?", (dest_id,))
        return [{"batch_id": r["batch_id"], "group_id": r["group_id"]} for r in rows]

    def sent_recent(self, dest_id: str, now: float, window: int = 60) -> int:
        """最近 window 秒内发出去几批（前哨链接网关每分钟限 20 批）。"""
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM batches WHERE dest_id = ? AND status = 'sent' AND done_at > ?", (dest_id, now - window)).fetchone()[0]

    # —— 拉取口 ——

    def feed_next(self, dest_id: str, after: int, limit: int) -> dict:
        """这个目的地 seq 大于 after 的 pending 批次，按 seq，最多 limit（夹在 1–50）批。没确认的批次下次还是同样的 batch_id。"""
        limit = max(1, min(limit, FEED_LIMIT_MAX))
        with self._db() as db:
            rows = db.execute("SELECT seq, body FROM batches WHERE dest_id = ? AND status = 'pending' AND seq > ? ORDER BY seq LIMIT ?",
                              (dest_id, after, limit + 1)).fetchall()
        rows, more = rows[:limit], len(rows) > limit
        return {"batches": [json.loads(r["body"]) for r in rows], "next_after": rows[-1]["seq"] if rows else after, "has_more": more}

    def ack(self, dest_id: str, now: float, through_seq: int | None = None, batch_ids: list | None = None) -> list:
        """确认：这个目的地 pending 的批次里 seq 不超过 through_seq 的、和 batch_ids 里点名的，改成 acked。
        只动这个目的地的 pending 批；返回这次确认的 batch_id（按 seq）。两个条件都没给什么都不确认。"""
        with self._db(write=True) as db:
            hit = {}
            if through_seq is not None:
                for r in db.execute("SELECT seq, batch_id FROM batches WHERE dest_id = ? AND status = 'pending' AND seq <= ?", (dest_id, through_seq)):
                    hit[r["seq"]] = r["batch_id"]
            for part, marks in _chunks([b for b in batch_ids or [] if isinstance(b, str)]):
                for r in db.execute(f"SELECT seq, batch_id FROM batches WHERE dest_id = ? AND status = 'pending' AND batch_id IN ({marks})", (dest_id, *part)):
                    hit[r["seq"]] = r["batch_id"]
            db.executemany("UPDATE batches SET status = 'acked', done_at = ? WHERE seq = ?", [(now, seq) for seq in hit])
            return [hit[seq] for seq in sorted(hit)]

    # —— 查 ——

    def batch(self, batch_id: str, dest_id: str, body: bool = False) -> dict | None:
        """按号取一批的状态：{"batch_id", "seq", "dest_id", "group_id", "kind", "status", "n", "last_error", "created", "attempts", "next_at"}；
        body=True 再带解析好的正文 "body"（一批可能 1 MB，只在要发它的时候取）。没有是 None。"""
        cols = "batch_id, seq, dest_id, group_id, kind, status, n, last_error, created, attempts, next_at" + (", body" if body else "")
        with self._db() as db:
            row = db.execute(f"SELECT {cols} FROM batches WHERE batch_id = ? AND dest_id = ?", (batch_id, dest_id)).fetchone()
        if row is None:
            return None
        out = dict(row)
        if body:
            out["body"] = json.loads(out["body"])
        return out

    def item_batch(self, dest_id: str, record_id: str) -> tuple:
        """这条记录对这个目的地入过队没有：(False, None) 没有；(True, batch_id) 记在这一批上；
        (True, None) 入过、但不用发（链接型目的地，这条没有文章链接）。"""
        with self._db() as db:
            row = db.execute("SELECT batch_id FROM items WHERE dest_id = ? AND record_id = ?", (dest_id, record_id)).fetchone()
        return (False, None) if row is None else (True, row[0])

    def queued(self, dest_id: str, ids: list) -> set:
        """这些记录 id 里对这个目的地入过队的（含链接型目的地只登记、不用发的）。一个连接、按 BATCH 个一组问：
        回填数「还没进过发件流的」一窗一个目的地问一次，不逐条开连接。"""
        out = set()
        with self._db() as db:
            for part, marks in _chunks(list(dict.fromkeys(ids))):
                out.update(r[0] for r in db.execute(f"SELECT record_id FROM items WHERE dest_id = ? AND record_id IN ({marks})", (dest_id, *part)))
        return out

    def record_ids(self, batch_id: str, dest_id: str) -> list:
        """这一批里的记录 id（入队顺序）。链接批是「记在这一批上」的记录。"""
        with self._db() as db:
            return [r[0] for r in db.execute("SELECT record_id FROM items WHERE dest_id = ? AND batch_id = ? ORDER BY rowid", (dest_id, batch_id))]

    def status(self, dest_id: str) -> dict:
        """目的地的发件状态：排队的批数（pending + sending）、搁置的批次（带原因）、最后一次发出（或被拉走确认）的台北时间、
        挂起 hold（{"until", "reason", "permanent"}；没挂起、挂起已过期是 None）。只读要的列，不读正文（页面每 1.5 秒问一次）。
        发完、确认的批次留 7 天，所以这个时间只能追溯到 7 天内。"""
        with self._db() as db:
            queued = db.execute("SELECT COUNT(*) FROM batches WHERE dest_id = ? AND status IN ('pending', 'sending')", (dest_id,)).fetchone()[0]
            parked = [{"batch_id": r["batch_id"], "seq": r["seq"], "count": r["n"], "reason": r["last_error"], "created": r["created"]}
                      for r in db.execute("SELECT batch_id, seq, n, last_error, created FROM batches WHERE dest_id = ? AND status = 'parked' ORDER BY seq",
                                          (dest_id,))]
            last = db.execute("SELECT MAX(done_at) FROM batches WHERE dest_id = ? AND status IN ('sent', 'acked')", (dest_id,)).fetchone()[0]
            hold = db.execute("SELECT until, reason, permanent FROM holds WHERE dest_id = ? AND (permanent = 1 OR until > ?)",
                              (dest_id, time.time())).fetchone()
        return {"queued": queued, "parked": parked, "last_sent": None if last is None else datetime.fromtimestamp(last, TAIPEI).strftime(TIME_FMT),
                "hold": None if hold is None else {"until": hold["until"], "reason": hold["reason"], "permanent": bool(hold["permanent"])}}

    def statuses(self, dest_ids: list[str]) -> dict[str, dict]:
        """单次连接、分组聚合查询多个目的地的发件状态（供 /api/outbox 用，消除 N+1 打开连接和查询）。"""
        unique = list(dict.fromkeys(dest_ids))
        out = {did: {"queued": 0, "parked": [], "last_sent": None, "hold": None} for did in unique}
        if not unique:
            return out
        now = time.time()
        with self._db() as db:
            for part, marks in _chunks(unique):
                for row in db.execute(
                    f"SELECT dest_id, COUNT(*) AS n FROM batches WHERE dest_id IN ({marks}) AND status IN ('pending', 'sending') GROUP BY dest_id",
                    part,
                ):
                    out[row["dest_id"]]["queued"] = row["n"]
                for row in db.execute(
                    f"SELECT dest_id, batch_id, seq, n, last_error, created FROM batches WHERE dest_id IN ({marks}) AND status = 'parked' ORDER BY seq",
                    part,
                ):
                    out[row["dest_id"]]["parked"].append({
                        "batch_id": row["batch_id"], "seq": row["seq"], "count": row["n"],
                        "reason": row["last_error"], "created": row["created"],
                    })
                for row in db.execute(
                    f"SELECT dest_id, MAX(done_at) AS last FROM batches WHERE dest_id IN ({marks}) AND status IN ('sent', 'acked') GROUP BY dest_id",
                    part,
                ):
                    if row["last"] is not None:
                        out[row["dest_id"]]["last_sent"] = datetime.fromtimestamp(row["last"], TAIPEI).strftime(TIME_FMT)
                for row in db.execute(
                    f"SELECT dest_id, until, reason, permanent FROM holds WHERE dest_id IN ({marks}) AND (permanent = 1 OR until > ?)",
                    (*part, now),
                ):
                    out[row["dest_id"]]["hold"] = {
                        "until": row["until"], "reason": row["reason"], "permanent": bool(row["permanent"]),
                    }
        return out

    # —— 清理 ——

    def prune(self, now: float, retention_days: int | None = None) -> int:
        """删发完、确认过、丢弃已超过 7 天的批次（items 留着：记录不会因此再入队），和 7 天前的运行记录。
        retention_days > 0（设置里的「保留多久」）时，建批超过这么多天还没发出去的也删（连同它们的「已入队」登记，以后能重新放进来）：拉取口没人来取的排队批次、搁置的批次
        （推送型目的地排队的不删：它们在发、或者目的地挂起等用户处理）。删之前它们一直在 status 里看得到。
        返回这次因为过了保留期删掉的没发出去的批数（发送线程据此记一条活动）。"""
        cutoff = now - KEEP_DONE_DAYS * 86400
        with self._db(write=True) as db:
            db.execute("DELETE FROM batches WHERE status IN ('sent', 'acked', 'discarded') AND done_at < ?", (cutoff,))
            db.execute("DELETE FROM runs WHERE time < ?", (cutoff,))
            if not retention_days or retention_days <= 0:
                return 0
            expired, args = "created < ? AND (status = 'parked' OR (status = 'pending' AND pull = 1))", (now - retention_days * 86400,)
            # 没发出去就过期删掉的：「已入队」登记一起删，以后回填、「发到…」还能把这些消息重新放进来
            db.execute(f"DELETE FROM items WHERE (dest_id, batch_id) IN (SELECT dest_id, batch_id FROM batches WHERE {expired})", args)
            return db.execute(f"DELETE FROM batches WHERE {expired}", args).rowcount

    # —— 回填任务 ——

    @staticmethod
    def _job(row) -> dict:
        return {"id": row["id"], "group_id": row["group_id"], "start_ts": row["start_ts"], "then_run": bool(row["then_run"]), "state": row["state"],
                "chats": json.loads(row["chats"]), "total": row["total"], "queued": row["queued"], "zip": row["zip"], "error": row["error"],
                "created": row["created"]}

    def job_create(self, group_id: str, start_ts: int | None, then_run: bool, now: float) -> int:
        """新建回填任务（起点 start_ts 为空 = 从头；then_run = 回填完让这个组开始监控），状态 scanning，返回任务号。"""
        with self._db(write=True) as db:
            return db.execute("INSERT INTO jobs (group_id, start_ts, then_run, created) VALUES (?, ?, ?, ?)", (group_id, start_ts, int(bool(then_run)), now)).lastrowid

    def job(self, job_id: int) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job(row) if row else None

    def job_for_group(self, group_id: str) -> dict | None:
        """这个组最新的一个任务（不管什么状态）。"""
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE group_id = ? ORDER BY id DESC LIMIT 1", (group_id,)).fetchone()
        return self._job(row) if row else None

    def jobs_active(self) -> list:
        """还没结束的任务（scanning / ready / running），按任务号。控制台重启后接着做的就是这些。"""
        with self._db() as db:
            return [self._job(r) for r in db.execute(f"SELECT * FROM jobs WHERE state IN ({','.join('?' * len(ACTIVE_JOBS))}) ORDER BY id", ACTIVE_JOBS)]

    def job_save(self, job_id: int, **fields) -> None:
        """改任务的字段：state、chats（每个会话的进度，JSON 列表）、total、queued、zip、error。别的字段名抛 ValueError，什么都不改。"""
        bad = [k for k in fields if k not in JOB_FIELDS]
        if bad:
            raise ValueError("任务没有这些字段：" + "、".join(bad))
        if not fields:
            return
        if "chats" in fields:
            fields["chats"] = json.dumps(fields["chats"], ensure_ascii=False)
        with self._db(write=True) as db:
            db.execute(f"UPDATE jobs SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?", (*fields.values(), job_id))

    # —— 运行记录 ——

    def run_log(self, kind: str, source_id: str, chat: str, count: int, ms: int, error: str = "", now: float | None = None) -> None:
        """记一次取数 / 发送：来源、会话、条数、耗时、错误（空 = 没出错）。给界面和排查用，7 天后清。"""
        with self._db(write=True) as db:
            db.execute("INSERT INTO runs (time, kind, source_id, chat, count, ms, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (time.time() if now is None else now, kind, source_id, chat, count, ms, error))

    def runs(self, limit: int = 100) -> list:
        """最近的运行记录，新的在前。"""
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]
