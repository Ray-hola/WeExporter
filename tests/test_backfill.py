"""回填任务单测（wechat_backfill）：终点（没开始的组 = 现在 + 1、在跑的组 = 游标，不重不漏）、扫描只数不推、
确认后进收件箱（已读、没有提醒事件）、存 JSONL、放进每个目的地的发件流（kind=backfill）、zip、组暂停再恢复；
重叠区间再回填只入队缺的；某个会话出错不耽误别的；取消；回填中组被删；重启后从 done_until 接着做；
12,000 条跨 40 天一窗一窗入队；前哨链接网关的预计分钟数。

真 Outbox、真 Inbox、真 Monitor（不起监控线程）、真 WeChatSource + 自己的假 wechat-cli（写在临时目录里：history 认
--start-time / --end-time，按本机时区读、终点含那一秒，--limit 给范围里最新的那些，和上游一样）。
整个脚本在美西（TZ=America/Los_Angeles）跑：按台北的日子切窗、存 JSONL、zip 名里的日期错了藏不住。
HOME、XDG_CONFIG_HOME 指临时目录，不碰真实数据。

用法：.venv/bin/python tests/test_backfill.py
"""
import json, math, os, sqlite3, sys, threading, time, zipfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config"), "TZ": "America/Los_Angeles"})
time.tzset()

import wechat_records as wr
wr.ARCHIVE_DIR, wr.EXPORT_DIR = tmpdir() / "微信消息", tmpdir()  # 不碰真的「下载」
from wechat_records import TAIPEI, taipei_day, taipei_midnight
import wechat_inbox, wechat_monitor, wechat_settings, wechat_sources
from wechat_destinations import DestinationError
from wechat_outbox import Outbox
import wechat_backfill
from wechat_backfill import Backfill

# ---------- 假的 wechat-cli ----------
STUB_DIR = tmpdir()
STUB, STATE = STUB_DIR / "wechat-cli", STUB_DIR / "state.json"
STUB.write_text("#!" + sys.executable + '''
import json, os, sys
from datetime import datetime
path = os.environ["BACKFILL_STUB_STATE"]
state = json.load(open(path, encoding="utf-8"))
args = sys.argv[1:]
opts, pos, i = {}, [], 1
while i < len(args):
    if args[i].startswith("--"):
        opts[args[i]] = args[i + 1]
        i += 2
    else:
        pos.append(args[i])
        i += 1

def stamp(text):  # 和上游一样：本机时区，到秒或到分钟
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            pass
    sys.exit(2)

if args[0] == "sessions":
    print(json.dumps(state["sessions"], ensure_ascii=False))
elif args[0] == "history":
    names = {u: n for n, u in state["users"].items()}
    if pos[0] not in names:  # 回填按 username 问上游，不按会话名（重名、名字互相包含时会问错会话）
        sys.stderr.write("找不到聊天对象: %s\\n" % pos[0])
        sys.exit(1)
    chat = names[pos[0]]
    if chat in state["fail"]:
        sys.stderr.write("数据库读不了\\n")
        sys.exit(1)
    start = stamp(opts["--start-time"]) if "--start-time" in opts else 0
    end = stamp(opts["--end-time"]) if "--end-time" in opts else float("inf")
    rows = sorted((r for r in state["history"][chat] if start <= r[1] <= end), key=lambda r: (r[1], r[0]))
    rows = rows[-int(opts.get("--limit", "50")):]  # 范围里最新的那些
    user = state["users"][chat]
    out = [{"schema": "wechat-message/1", "id": rid, "chat": {"id": user, "name": chat, "kind": "group"},
            "sender": {"id": "", "name": "张三"}, "timestamp": when, "type": "link" if url else "text", "text": text,
            "links": [{"kind": "article", "url": url, "title": text}] if url else [],
            "_line": "[%s] 张三: %s" % (datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M"), text)}
           for rid, when, text, url in rows]
    print(json.dumps({"chat": chat, "messages": out}, ensure_ascii=False))
else:
    sys.exit(2)
''', encoding="utf-8")
STUB.chmod(0o755)
os.environ["BACKFILL_STUB_STATE"] = str(STATE)

USERS = {"群A": "a@chatroom", "群B": "b@chatroom", "坏群": "bad@chatroom", "大群": "big@chatroom", "链接群": "links@chatroom",
         "共享群": "s@chatroom"}
HIST = {name: [] for name in USERS}
FAIL = []

def feed():
    STATE.write_text(json.dumps({"sessions": [{"chat": n, "username": u, "is_group": True, "timestamp": 1} for n, u in USERS.items()],
                                 "users": USERS, "history": HIST, "fail": FAIL}, ensure_ascii=False), encoding="utf-8")

def ts(text):
    """台北时间 → Unix 秒。"""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TAIPEI).timestamp())

def add(chat, rid, when, text, url=""):
    HIST[chat].append([rid, when, text, url])

NOW = ts("2026-12-13 12:00:00")
add("群A", "a:1", ts("2026-12-09 10:00:00"), "九号")
add("群A", "a:2", ts("2026-12-10 00:00:00"), "起点那一秒")
add("群A", "a:3", ts("2026-12-10 23:59:59"), "十号最后一秒")
add("群A", "a:4", ts("2026-12-11 08:00:00"), "广告：买买买")
add("群A", "a:5", ts("2026-12-12 20:00:00"), "十二号")
add("群A", "a:6", NOW, "现在那一秒")
add("群A", "a:7", NOW + 1, "现在之后")
add("群B", "b:1", ts("2026-12-11 09:00:00"), "B 十一号")
add("群B", "b:2", ts("2026-12-13 01:00:00"), "B 十三号")
add("坏群", "bad:1", ts("2026-12-11 09:00:00"), "读不出来")
add("共享群", "s:1", ts("2026-12-11 09:00:00"), "共享一")
add("共享群", "s:2", ts("2026-12-12 09:00:00"), "共享二")
for d in range(40):  # 12,000 条跨 40 天，每天 300 条
    base = taipei_midnight("2026-10-01") + d * 86400
    for k in range(300):
        add("大群", "big:%d" % (d * 300 + k), base + k * 200, "大群第%d天%d" % (d, k))
for d in range(25):  # 25 天，每天 60 条各带一个不同的文章链接：每天 2 个链接批，共 50 批
    base = taipei_midnight("2026-11-01") + d * 86400
    for k in range(60):
        add("链接群", "ln:%d:%d" % (d, k), base + 3600 + k, "文章", "https://mp.weixin.qq.com/s/%d-%d" % (d, k))
feed()

SRC = wechat_sources.WeChatSource(str(STUB), source_id="wechat-test")

# ---------- 目的地、监控（不起线程）、发件流（记下每次入队） ----------
class Dests:
    def __init__(self):
        self.rows = {i: {"id": i, "name": "目的地" + i, "type": "webhook", "content": "records"} for i in ["d%d" % n for n in range(1, 21)]}
        self.rows["q1"] = {"id": "q1", "name": "前哨", "type": "qianshao"}
    def public(self):
        return [{"id": i, "name": d["name"]} for i, d in self.rows.items()]
    def get(self, i):
        if i not in self.rows:
            raise DestinationError("没有这个目的地")
        return self.rows[i]

class QuietMonitor(wechat_monitor.Monitor):
    """真的监控，只是不起后台线程（开关、游标照常落盘）。"""
    def _ensure_worker(self):
        pass

class SpyOutbox(Outbox):
    """真的发件流；记下每次 enqueue：目的地、传进来的记录 id、kind、那时组在不在跑。
    任务落结束状态（done / failed / cancelled）那一刻组在不在跑也记下（finished：任务 id → running）。"""
    def __init__(self, path):
        super().__init__(path)
        self.calls, self.mon, self.finished = [], None, {}
    def enqueue(self, dest, group, records, kind, source_id, now):
        g = next((x for x in self.mon.groups() if x["id"] == group["id"]), {}) if self.mon else {}
        self.calls.append({"dest": dest["id"], "ids": [r["id"] for r in records], "kind": kind, "source_id": source_id,
                           "running": g.get("running")})
        return super().enqueue(dest, group, records, kind, source_id, now)
    def job_save(self, job_id, **fields):
        if fields.get("state") in ("done", "failed", "cancelled") and self.mon:
            gid = self.job(job_id)["group_id"]
            self.finished[job_id] = next((x for x in self.mon.groups() if x["id"] == gid), {}).get("running")
        return super().job_save(job_id, **fields)
    # 数一数「入过队没有」问了几次发件流：逐条问（item_batch）还是一窗一个目的地问一次（queued）
    lookups = {"item_batch": 0, "queued": 0}
    def item_batch(self, dest_id, record_id):
        self.lookups["item_batch"] += 1
        return super().item_batch(dest_id, record_id)
    def queued(self, dest_id, ids):
        self.lookups["queued"] += 1
        return super().queued(dest_id, ids)

class GateSource:
    """包住真来源：hold 时某个会话给完第一窗就停下等 gate（waiting 置上）；crash_at = (会话, 第几窗) 时在那一窗之前抛 Crash；
    记下每次 history 的 (会话, 起, 止)。"""
    def __init__(self, inner):
        self.inner, self.hold, self.crash_at, self.calls = inner, None, None, []
        self.gate, self.waiting = threading.Event(), threading.Event()
    @property
    def source_id(self):
        return self.inner.source_id
    def sessions(self, limit=50):
        return self.inner.sessions(limit)
    def history(self, chat, start_ts, end_ts, on_truncated=None):
        self.calls.append((chat, start_ts, end_ts))
        for i, page in enumerate(self.inner.history(chat, start_ts, end_ts, on_truncated)):
            if self.crash_at == (chat, i):
                raise Crash()
            if i and self.hold == chat:
                self.waiting.set()
                self.gate.wait(20)
            yield page

class Crash(BaseException):
    """模拟控制台在这一刻退出：线程就此没了，什么收尾都不做。"""

thread_errors = []
_hook = threading.excepthook
def _excepthook(args):
    thread_errors.append(args.exc_type)
    if args.exc_type is not Crash:
        _hook(args)
threading.excepthook = _excepthook

ENV = tmpdir()
ARCH = tmpdir() / "存档"
EXPORT = tmpdir() / "下载"
dests = Dests()
inbox = wechat_inbox.Inbox(ENV / "inbox.db")
outbox = SpyOutbox(ENV / "outbox.db")
mon = QuietMonitor(str(STUB), dests, ENV / "monitor-state.json", inbox=inbox, outbox=outbox, source=SRC)
outbox.mon = mon
archive_for = lambda g: wr.Archive(wr.group_dir(g, ARCH), lambda: str(STUB))
logs = []

def make(source=SRC, box=None, monitor=None, arch=None):
    return Backfill(box or outbox, monitor or mon, source, dests, inbox, arch or archive_for, EXPORT, str(STUB),
                    log=lambda kind, text: logs.append((kind, text)))

bf = make()

def until(fn, sec=60):
    end = time.time() + sec
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False

def settle(b, gid, *states, sec=120):
    """等到这个组最新的任务落到 states 之一，返回任务字典。"""
    until(lambda: (b.get_for_group(gid) or {}).get("state") in states, sec)
    return b.get_for_group(gid)

def group(gid):
    return next((g for g in mon.groups() if g["id"] == gid), None)

def items(dest):
    return {r[0] for r in sqlite3.connect(outbox.path).execute("SELECT record_id FROM items WHERE dest_id = ?", (dest,))}

def queued_ids(dest, gid):
    """收件箱里这个组对这个目的地记了「排队中」的消息 id。"""
    out = set()
    for m in inbox.list(gid, "all", None, 500)["items"]:
        if any(d["id"] == dest and d["state"] == "queued" for d in m["deliveries"]):
            out.add(m["id"])
    return out

def jsonl_ids(gname):
    folder = wr.group_dir({"name": gname}, ARCH)
    out = {}
    for f in sorted(folder.glob("*.jsonl")):
        out[f.stem] = [json.loads(line)["id"] for line in f.read_text(encoding="utf-8").splitlines()]
    return out

KEYS = {"id", "group_id", "state", "start_ts", "then_run", "chats", "total", "queued", "zip", "zip_error", "error", "eta_min", "clamped_from"}
CHAT_KEYS = {"id", "name", "end_ts", "count", "done_until", "error"}

# ---------- 没开始的组：终点 = 现在 + 1，回填后游标 floor = 现在 ----------
g1 = mon.save_group({"name": "新组", "chats": ["a@chatroom", "b@chatroom"], "destinations": ["d1"], "exclude": ["广告"]})
check("没有的组 → ValueError", raises(lambda: bf.start("没有这个组", None, False, NOW), ValueError))
check("没有任务的组 get_for_group → None", bf.get_for_group(g1["id"]) is None)
inbox.add("别的组", [{"id": "other:1", "timestamp": NOW, "chat": {"id": "other"}, "text": "别的组没读的"}])
s0 = inbox.events_after(None)["seq"]
job = bf.start(g1["id"], ts("2026-12-10 00:00:00"), True, NOW)
check("start：返回任务字典，字段齐全", set(job) == KEYS and job["state"] in ("scanning", "ready") and job["group_id"] == g1["id"]
      and job["then_run"] is True and job["start_ts"] == ts("2026-12-10 00:00:00"), job)
check("start：每个会话的字段齐全", all(set(c) == CHAT_KEYS for c in job["chats"]) and [c["id"] for c in job["chats"]] == ["a@chatroom", "b@chatroom"], job["chats"])
check("没开始的组：每个会话终点 = now + 1", [c["end_ts"] for c in job["chats"]] == [NOW + 1, NOW + 1], job["chats"])
check("……没开始的组开始时不动游标（确认时才挪到 now；取消了就当没提取过）",
      all(f"{g1['id']}/{c}" not in mon.marks for c in ("a@chatroom", "b@chatroom")), mon.marks)
check("同组还在扫描 / 待确认时再开始 → 这个组正在提取历史", raises(lambda: bf.start(g1["id"], None, False, NOW), ValueError, "这个组正在提取历史"))
job = settle(bf, g1["id"], "ready", "failed")
check("扫完 → ready，按过滤数每个会话的条数", job["state"] == "ready" and [c["count"] for c in job["chats"]] == [4, 2] and job["total"] == 6, job)
check("……会话名从会话列表里来", [c["name"] for c in job["chats"]] == ["群A", "群B"], job["chats"])
check("……没有前哨链接网关：eta_min 为空", job["eta_min"] is None, job["eta_min"])
check("确认前什么都不推：发件流、收件箱都是空的", items("d1") == set() and inbox.list(g1["id"], "all", None, 50)["items"] == [], items("d1"))
check("扫描时组没动（没开始的还是没开始）", group(g1["id"])["running"] is False, group(g1["id"]))
check("扫描中不能再开始，ready 也不能", raises(lambda: bf.start(g1["id"], None, False, NOW), ValueError, "这个组正在提取历史"))
check("confirm：不存在的任务 → ValueError", raises(lambda: bf.confirm(999999), ValueError))
outbox.calls.clear()
job = bf.confirm(job["id"])
check("confirm → running", job["state"] in ("running", "done"), job["state"])
check("只能确认 ready 的任务", raises(lambda: bf.confirm(job["id"]), ValueError))
job = settle(bf, g1["id"], "done", "failed", "cancelled")
want = {"a:2", "a:3", "a:5", "a:6", "b:1", "b:2"}
check("回填完 → done，queued = total", job["state"] == "done" and job["queued"] == 6 and job["error"] == "", job)
check("放进发件流的正好是 [起点, now] 里过了过滤的：起点那一秒、now 那一秒有，起点前、now 之后、被过滤的没有", items("d1") == want, items("d1"))
check("入队 kind = backfill，带来源 id", outbox.calls and all(c["kind"] == "backfill" and c["source_id"] == "wechat-test" for c in outbox.calls), outbox.calls)
check("从旧到新一窗一窗入队（一窗是台北的一天）", [c["ids"] for c in outbox.calls] == [["a:2", "a:3"], ["a:5"], ["a:6"], ["b:1"], ["b:2"]],
      [c["ids"] for c in outbox.calls])
check("批次的 kind 是 backfill", {r[0] for r in sqlite3.connect(outbox.path).execute("SELECT kind FROM batches WHERE dest_id = 'd1'")} == {"backfill"})
inbox_items = inbox.list(g1["id"], "all", None, 50)["items"]
check("收件箱：全部进了这个组", {m["id"] for m in inbox_items} == want, [m["id"] for m in inbox_items])
check("收件箱：全部已读", all(m["read"] for m in inbox_items) and inbox.unread_counts().get(g1["id"], 0) == 0, inbox.unread_counts())
check("……只标回填进来的：别的组没读的还是没读", inbox.unread_counts().get("别的组") == 1, inbox.unread_counts())
check("收件箱：没有提醒事件", inbox.events_after(s0)["events"] == [], inbox.events_after(s0)["events"])
check("收件箱：每条对目的地记了排队中", queued_ids("d1", g1["id"]) == want, queued_ids("d1", g1["id"]))
check("收件箱里是对外记录（没有内部字段），带 monitor 组", all(not any(k.startswith("_") for k in m) and m.get("monitor") == {"id": g1["id"], "name": "新组"}
      for m in inbox_items), inbox_items[:1])
days = jsonl_ids("新组")
check("开了存 JSON：按台北的日子写 JSONL（设备在美西也是）", days == {"2026-12-10": ["a:2", "a:3"], "2026-12-11": ["b:1"], "2026-12-12": ["a:5"],
                                                         "2026-12-13": ["a:6", "b:2"]}, days)
zips = sorted(EXPORT.glob("*.zip"))
check("zip 在 export_dir，名字 <组名>-历史-<起>_<止>（台北的日子）", len(zips) == 1 and zips[0].name.startswith("新组-历史-2026-12-10_2026-12-13")
      and job["zip"] == str(zips[0]) and job["zip_error"] == "", (zips, job["zip"]))
doc = json.loads(zipfile.ZipFile(zips[0]).read("messages.json")) if zips else {}
check("zip 里是同一区间、同样过滤的记录，从旧到新", [m["id"] for m in doc.get("messages", [])] == ["a:2", "a:3", "b:1", "a:5", "b:2", "a:6"],
      [m["id"] for m in doc.get("messages", [])])
check("每个会话做到终点（done_until = end_ts），没出错", all(c["done_until"] == c["end_ts"] and c["error"] == "" for c in job["chats"]), job["chats"])
check("回填后游标没动：floor = now（now 之后的归监控）",
      all(mon.marks[f"{g1['id']}/{c}"] == {"ts": NOW, "hashes": [], "floor": NOW} for c in ("a@chatroom", "b@chatroom")), mon.marks)
check("then_run：回填完组开始监控", group(g1["id"])["running"] is True, group(g1["id"]))
runs = [r for r in outbox.runs(200) if r["kind"] == "backfill"]
check("每窗一条运行记录：backfill、来源、会话名、取到的条数（同监控，过滤前）", sorted((r["chat"], r["count"]) for r in runs) == [("群A", 1), ("群A", 1), ("群A", 1), ("群A", 2), ("群B", 1), ("群B", 1)]
      and all(r["source_id"] == "wechat-test" and r["error"] == "" and r["ms"] >= 0 for r in runs), runs)
check("get_for_group：最新的任务", bf.get_for_group(g1["id"])["id"] == job["id"] and set(bf.get_for_group(g1["id"])) == KEYS)
check("已经 done 的任务再取消：还是 done，组不动", bf.cancel(job["id"])["state"] == "done" and group(g1["id"])["running"] is True)

# ---------- 重叠区间再回填：只入队缺的 ----------
outbox.calls.clear()
job2 = bf.start(g1["id"], ts("2026-12-09 00:00:00"), False, NOW + 600)
check("在跑的组再回填：终点还是游标（floor + 1），不是新的 now", [c["end_ts"] for c in job2["chats"]] == [NOW + 1, NOW + 1], job2["chats"])
job2 = settle(bf, g1["id"], "ready")
check("重叠的区间：合计只算还没放进过发件流的（a:1 一条），不是符合条件的 7 条", job2["total"] == 1 and [c["count"] for c in job2["chats"]] == [1, 0], job2)
bf.confirm(job2["id"])
job2 = settle(bf, g1["id"], "done", "failed", "cancelled")
new = [rid for c in outbox.calls for rid in c["ids"]]
check("再回填一次重叠区间：只多了缺的那条", job2["state"] == "done" and items("d1") == want | {"a:1"}, items("d1"))
check("……queued 是实际新入队的条数（1），不是这几窗过了过滤的条数（7）", job2["queued"] == 1 == job2["total"], (job2["queued"], job2["total"]))
check("……新建的批次里只有缺的那条", [outbox.record_ids(b[0], "d1") for b in sqlite3.connect(outbox.path).execute(
      "SELECT batch_id FROM batches WHERE dest_id = 'd1' ORDER BY seq")][-1:] == [["a:1"]] and len(set(new)) == 7, new)
days = jsonl_ids("新组")
check("……JSONL 不重复写已经存过的", sorted(i for v in days.values() for i in v) == sorted(want | {"a:1"}) and days.get("2026-12-09") == ["a:1"], days)
check("……收件箱的新那条也是已读", all(m["read"] for m in inbox.list(g1["id"], "all", None, 50)["items"]), None)
check("……在跑的组：确认后暂停（入队时组没在跑），做完恢复", outbox.calls and all(c["running"] is False for c in outbox.calls)
      and group(g1["id"])["running"] is True, [c["running"] for c in outbox.calls])
check("……zip 每次新打一个，不盖旧的", len(list(EXPORT.glob("*.zip"))) == 2 and Path(job2["zip"]).name.startswith("新组-历史-2026-12-09_2026-12-13"), job2["zip"])

# ---------- 在跑的组：终点 = 游标；回填期间暂停，完了恢复 ----------
g2 = mon.save_group({"name": "在跑", "chats": ["a@chatroom"], "destinations": ["d2"], "archive": False})
CUR = ts("2026-12-12 20:00:00")  # 监控已经发过 a:5（那一秒的在 hashes 里）
mon.marks[f"{g2['id']}/a@chatroom"] = {"ts": CUR, "hashes": ["x"], "floor": None}
mon._save_marks()
mon.set_running(g2["id"], True)
outbox.calls.clear()
job = bf.start(g2["id"], ts("2026-12-10 00:00:00"), False, NOW)
check("在跑的组：终点 = 现有游标", [c["end_ts"] for c in job["chats"]] == [CUR], job["chats"])
check("……有游标的会话 seed_marks 不动它", mon.marks[f"{g2['id']}/a@chatroom"] == {"ts": CUR, "hashes": ["x"], "floor": None}, mon.marks[f"{g2['id']}/a@chatroom"])
job = settle(bf, g2["id"], "ready")
check("扫描期间不暂停", group(g2["id"])["running"] is True and job["total"] == 3, (group(g2["id"]), job["total"]))
job = bf.confirm(job["id"])
paused = group(g2["id"])["running"]
job = settle(bf, g2["id"], "done", "failed", "cancelled")
check("确认后组暂停", paused is False, paused)
check("……入队时组都没在跑", outbox.calls and all(c["running"] is False for c in outbox.calls), outbox.calls)
check("……游标那一秒和之后的不归回填（a:5 监控发过了）", items("d2") == {"a:2", "a:3", "a:4"}, items("d2"))
check("做完恢复在跑", job["state"] == "done" and group(g2["id"])["running"] is True, (job["state"], group(g2["id"])))
check("没开存 JSON：不写 JSONL", not wr.group_dir({"name": "在跑"}, ARCH).exists())

# ---------- 某个会话出错：这个会话 error，别的照做，任务 done ----------
g3 = mon.save_group({"name": "出错", "chats": ["a@chatroom", "bad@chatroom", "b@chatroom"], "destinations": ["d3"], "archive": False})
FAIL[:] = ["坏群"]; feed()
s1 = inbox.events_after(None)["seq"]
job = bf.start(g3["id"], None, False, NOW)
job = settle(bf, g3["id"], "ready")
check("全部（start_ts=None）：从头扫", job["start_ts"] is None and [c["count"] for c in job["chats"]][0] == 6, job)
check("扫描时读不出来的会话标 error，别的照数", "数据库读不了" in job["chats"][1]["error"] and job["chats"][0]["error"] == ""
      and job["chats"][2]["count"] == 2 and job["total"] == 8, job["chats"])
FAIL[:] = ["坏群", "群B"]; feed()  # 推的时候群B 也读不出来了
bf.confirm(job["id"])
job = settle(bf, g3["id"], "done", "failed", "cancelled")
FAIL[:] = []; feed()
check("推的时候读不出来的会话也标 error", "数据库读不了" in job["chats"][2]["error"], job["chats"])
check("……别的会话照做，任务 done", job["state"] == "done" and items("d3") == {"a:%d" % i for i in range(1, 7)} and job["chats"][0]["done_until"] == NOW + 1,
      (job["state"], items("d3")))
check("……出错的会话记运行记录（带错误）", any(r["kind"] == "backfill" and r["chat"] == "群B" and "数据库读不了" in r["error"] for r in outbox.runs(200)), None)
check("……活动里记一条", any(k == "error" and "群B" in t for k, t in logs), logs[-3:])
ev = inbox.events_after(s1)["events"]
check("……记一条 error 事件（带组）", [(e["kind"], e["group_id"]) for e in ev] == [("error", g3["id"])], ev)
check("……zip 只打没出错的会话", job["zip"] and json.loads(zipfile.ZipFile(job["zip"]).read("messages.json"))["count"] == 6, job["zip"])

# ---------- 取消 ----------
g4 = mon.save_group({"name": "待确认取消", "chats": ["a@chatroom"], "destinations": ["d4"], "archive": False})
job = bf.start(g4["id"], None, True, NOW)
job = settle(bf, g4["id"], "ready")
job = bf.cancel(job["id"])
check("ready 时取消 → cancelled，什么都没推", job["state"] == "cancelled" and items("d4") == set(), job)
check("……then_run：取消后组照样开始监控", group(g4["id"])["running"] is True, group(g4["id"]))
check("取消不存在的任务 → ValueError", raises(lambda: bf.cancel(999999), ValueError))
check("已经结束的任务再取消：原样给回", bf.cancel(job["id"])["state"] == "cancelled")
check("取消了的不能确认", raises(lambda: bf.confirm(job["id"]), ValueError))

# 扫描线程写完 ready、还没退出时就确认：照样起推送的线程
bfq = make()
real_move = bfq._move
def lingering_move(job_id, state, *a, **k):
    moved = real_move(job_id, state, *a, **k)
    if state == "ready":
        time.sleep(1)  # 扫描线程写完 ready 后多留一会
    return moved
bfq._move = lingering_move
g4b = mon.save_group({"name": "确认得快", "chats": ["b@chatroom"], "destinations": ["d4"], "archive": False})
job = bfq.start(g4b["id"], None, False, NOW)
check("扫描线程还没退出", until(lambda: bfq.get_for_group(g4b["id"])["state"] == "ready") and bfq._threads[job["id"]].is_alive(), None)
bfq.confirm(job["id"])
job = settle(bfq, g4b["id"], "done", "failed", "cancelled", sec=15)
check("……这时确认照样推完", job["state"] == "done" and items("d4") == {"b:1", "b:2"}, (job["state"], items("d4")))

gate = GateSource(SRC)
bfg = make(gate)
g5 = mon.save_group({"name": "推到一半取消", "chats": ["a@chatroom"], "destinations": ["d5"], "archive": False})
mon.set_running(g5["id"], True)
job = bfg.start(g5["id"], None, False, NOW)
job = settle(bfg, g5["id"], "ready")
gate.hold = "a@chatroom"
bfg.confirm(job["id"])
check("推到第二窗前停住", until(gate.waiting.is_set), None)
mid = bfg.get_for_group(g5["id"])
job = bfg.cancel(job["id"])
check("推到一半取消 → cancelled", job["state"] == "cancelled", job["state"])
gate.gate.set()
bfg._threads[job["id"]].join(20)
check("……线程在下一窗前停：已入队的还在（第一窗），后面的不再入队", items("d5") == {"a:1"} and mid["queued"] == 1, (items("d5"), mid["queued"]))
check("……之前在跑的组恢复在跑", group(g5["id"])["running"] is True, group(g5["id"]))
check("……之后状态不再变", bfg.get_for_group(g5["id"])["state"] == "cancelled", bfg.get_for_group(g5["id"]))
gate.hold, gate.gate, gate.waiting = None, threading.Event(), threading.Event()

# 扫描中取消：扫描线程在下一窗前停，不会再变成 ready
g5b = mon.save_group({"name": "扫描中取消", "chats": ["a@chatroom"], "destinations": ["d5"], "archive": False})
gate.hold = "a@chatroom"
job = bfg.start(g5b["id"], None, False, NOW)
check("扫描到第二窗前停住", until(gate.waiting.is_set), None)
job = bfg.cancel(job["id"])
gate.gate.set()
bfg._threads[job["id"]].join(20)
check("扫描中取消 → cancelled，之后不再变成 ready", job["state"] == "cancelled" and bfg.get_for_group(g5b["id"])["state"] == "cancelled",
      bfg.get_for_group(g5b["id"]))
check("……没开始、没要求开始的组还是没开始", group(g5b["id"])["running"] is False)
gate.hold, gate.gate, gate.waiting = None, threading.Event(), threading.Event()

# ---------- 回填中组被删 → cancelled，不抛异常 ----------
g6 = mon.save_group({"name": "删掉的组", "chats": ["a@chatroom"], "destinations": ["d6"], "archive": False})
job = bfg.start(g6["id"], None, False, NOW)
job = settle(bfg, g6["id"], "ready")
gate.hold = "a@chatroom"
bfg.confirm(job["id"])
check("推到第二窗前停住", until(gate.waiting.is_set), None)
mon.delete_group(g6["id"])
gate.gate.set()
bfg._threads[job["id"]].join(20)
job = bfg.get_for_group(g6["id"])
check("组被删：任务 cancelled，没抛异常", job["state"] == "cancelled" and job["error"] == "" and thread_errors == [], (job, thread_errors))
check("……删之前入队的还在，之后的不再入队", items("d6") == {"a:1"}, items("d6"))
gate.hold, gate.gate, gate.waiting = None, threading.Event(), threading.Event()

# ---------- 重启：新的 Backfill + resume()，从 done_until 接着做，不重复入队 ----------
g7 = mon.save_group({"name": "重启", "chats": ["a@chatroom", "b@chatroom"], "destinations": ["d7"], "archive": False})
job = bfg.start(g7["id"], None, True, NOW)
job = settle(bfg, g7["id"], "ready")
outbox.calls.clear()
gate.crash_at = ("a@chatroom", 2)  # 第三窗（12-11）之前控制台退出
bfg.confirm(job["id"])
bfg._threads[job["id"]].join(20)
gate.crash_at = None
before = [rid for c in outbox.calls for rid in c["ids"]]
crashed = bfg.get_for_group(g7["id"])
check("模拟退出：任务还是 running，群A 做到第二窗那天的末尾（台北 12-11 0 点）", crashed["state"] == "running"
      and crashed["chats"][0]["done_until"] == taipei_midnight("2026-12-11") and before == ["a:1", "a:2", "a:3"]
      and thread_errors == [Crash], (crashed, before, thread_errors))
check("……组还暂停着（then_run 要等做完）", group(g7["id"])["running"] is False, group(g7["id"]))
outbox2 = SpyOutbox(ENV / "outbox.db")
mon2 = QuietMonitor(str(STUB), dests, ENV / "monitor-state.json", inbox=inbox, outbox=outbox2, source=SRC)
outbox2.mon = mon2
gate2 = GateSource(SRC)
bf2 = make(gate2, outbox2, mon2)
bf2.resume()
job = settle(bf2, g7["id"], "done", "failed", "cancelled")
after = [rid for c in outbox2.calls for rid in c["ids"]]
check("重启后接着做完", job["state"] == "done" and items("d7") == {"a:%d" % i for i in range(1, 7)} | {"b:1", "b:2"}, (job["state"], items("d7")))
check("……群A 从 done_until 接着取（问上游用 username，不用会话名）", gate2.calls and gate2.calls[0] == ("a@chatroom", taipei_midnight("2026-12-11"), NOW + 1), gate2.calls)
check("……不重复入队：重启前入过队的一条都没再传", not set(before) & set(after) and sorted(after) == sorted(["a:4", "a:5", "a:6", "b:1", "b:2"])
      and job["queued"] == 8, (before, after, job["queued"]))
check("……then_run：做完开始监控", next(g for g in mon2.groups() if g["id"] == g7["id"])["running"] is True)
check("再 resume 一次不会重做已经结束的任务", (bf2.resume(), bf2.get_for_group(g7["id"])["state"])[1] == "done")

# 扫描到一半退出：重启后重扫
g7b = mon.save_group({"name": "扫描重启", "chats": ["a@chatroom"], "destinations": ["d19"], "archive": False})  # d7 里已经都有了：合计只算没入过队的
gate.crash_at = ("a@chatroom", 1)
job = bfg.start(g7b["id"], None, False, NOW)
bfg._threads[job["id"]].join(20)
gate.crash_at = None
check("扫描时退出：任务还是 scanning", bfg.get_for_group(g7b["id"])["state"] == "scanning")
bf3 = make(SRC, outbox2, mon2)
bf3.resume()
job = settle(bf3, g7b["id"], "ready", "failed")
check("……重启后重扫完 → ready", job["state"] == "ready" and job["total"] == 6, job)
bf3.cancel(job["id"])

# ---------- 12,000 条跨 40 天：每窗单独入队 ----------
g8 = mon.save_group({"name": "大群", "chats": ["big@chatroom"], "destinations": ["d8"], "archive": False})
outbox.calls.clear()
outbox.lookups.update(item_batch=0, queued=0)
t0 = time.time()
job = bf.start(g8["id"], taipei_midnight("2026-10-01"), False, NOW)
job = settle(bf, g8["id"], "ready", "failed", sec=300)
check("12,000 条：扫出来的条数", job["total"] == 12000, job["total"])
bf.confirm(job["id"])
job = settle(bf, g8["id"], "done", "failed", "cancelled", sec=300)
calls = [c for c in outbox.calls if c["dest"] == "d8"]
check("12,000 条：每窗（一天）单独入队：enqueue ≥ 40 次，单次最多一天的量（300）", len(calls) >= 40 and max(len(c["ids"]) for c in calls) <= 300
      and sum(len(c["ids"]) for c in calls) == 12000, (len(calls), max((len(c["ids"]) for c in calls), default=0)))
check("……全部入队、做完", job["state"] == "done" and len(items("d8")) == 12000 and job["queued"] == 12000, (job["state"], len(items("d8"))))
check("……zip 里 12,000 条", job["zip"] and json.loads(zipfile.ZipFile(job["zip"]).read("messages.json"))["count"] == 12000, job["zip"])
print("  （12,000 条用了 %.1f 秒）" % (time.time() - t0))
windows = len({taipei_day(t) for t in range(int(taipei_midnight("2026-10-01")), int(NOW), 3600)})
check("……数「还没进过发件流的」：一窗一个目的地问一次发件流（queued），不逐条问（item_batch）",
      outbox.lookups["item_batch"] == 0 and 0 < outbox.lookups["queued"] <= 2 * (windows + 1), (dict(outbox.lookups), windows))

# ---------- 前哨链接网关：eta_min = ceil(链接批数 / 20) ----------
g9 = mon.save_group({"name": "前哨", "chats": ["links@chatroom"], "destinations": ["q1"], "archive": False})
job = bf.start(g9["id"], None, False, NOW)
job = settle(bf, g9["id"], "ready")
check("前哨链接网关：扫完给 eta_min（25 天 × 每天 2 批 = 50 批 → 3 分钟）", job["eta_min"] == 3, job["eta_min"])
bf.confirm(job["id"])
job = settle(bf, g9["id"], "done", "failed", "cancelled")
nbatch = sqlite3.connect(outbox.path).execute("SELECT COUNT(*) FROM batches WHERE dest_id = 'q1'").fetchone()[0]
check("……和实际入队的链接批数对得上：eta_min = ceil(链接批数 / 20)", nbatch == 50 and job["eta_min"] == math.ceil(nbatch / 20), (nbatch, job["eta_min"]))

bf.start(g9["id"], None, False, NOW)
job = settle(bf, g9["id"], "ready")
check("……同一区间再扫一次：链接都已经在发件流里，合计 0 条、eta_min 0（不按符合条件的条数虚报）", job["total"] == 0 and job["eta_min"] == 0, job)
bf.cancel(job["id"])

# ---------- 存 JSON 时控制台退出：重启后那一窗照样存上，不丢、不重 ----------
crash_once = {"on": True}
class CrashArchive(wr.Archive):
    """存这一窗的 JSON 时控制台退出（复制媒体复制到一半）：线程就此没了，什么收尾都不做。"""
    def add(self, records):
        if crash_once["on"]:
            crash_once["on"] = False
            raise Crash()
        return super().add(records)
gc = mon.save_group({"name": "存档时退出", "chats": ["a@chatroom"], "destinations": ["d9"]})
bfc = make(arch=lambda g: CrashArchive(wr.group_dir(g, ARCH), lambda: str(STUB)))
job = bfc.start(gc["id"], None, False, NOW)
job = settle(bfc, gc["id"], "ready")
bfc.confirm(job["id"])
bfc._threads[job["id"]].join(20)
check("存第一窗的 JSON 时退出：任务还是 running", bfc.get_for_group(gc["id"])["state"] == "running" and not crash_once["on"], bfc.get_for_group(gc["id"]))
bfr = make()
bfr.resume()
job = settle(bfr, gc["id"], "done", "failed", "cancelled")
days = jsonl_ids("存档时退出")
check("……重启后接着做完：JSONL 一条不少、不重复（退出那一窗也存上了）", job["state"] == "done"
      and sorted(i for v in days.values() for i in v) == ["a:%d" % i for i in range(1, 7)], days)
check("……收件箱里也都有、都已读", sorted((m["id"], m["read"]) for m in inbox.list(gc["id"], "all", None, 50)["items"]) == [("a:%d" % i, True) for i in range(1, 7)],
      inbox.list(gc["id"], "all", None, 50)["items"])

# 存 JSON 写不进去（磁盘满）：这个会话标失败、写原因；那一窗不进收件箱、不入队（不然就当成存过、再提取也补不上）。修好后再提取一次，JSONL 补齐、不重复
full_once = {"on": True}
class FullArchive(wr.Archive):
    def add(self, records):
        if full_once["on"] and any(r["id"] == "a:5" for r in records):
            full_once["on"] = False
            raise OSError(28, "No space left on device")
        return super().add(records)
gf = mon.save_group({"name": "磁盘满", "chats": ["a@chatroom", "b@chatroom"], "destinations": ["d10"]})
bff = make(arch=lambda g: FullArchive(wr.group_dir(g, ARCH), lambda: str(STUB)))
job = bff.start(gf["id"], None, False, NOW)
job = settle(bff, gf["id"], "ready")
bff.confirm(job["id"])
job = settle(bff, gf["id"], "done", "failed", "cancelled")
check("存 JSON 写不进去：这个会话标失败（原因里说存 JSON），别的会话照做", job["state"] == "done" and "存 JSON" in job["chats"][0]["error"]
      and "No space left on device" in job["chats"][0]["error"] and job["chats"][1]["error"] == "", job["chats"])
check("……写不进去那一窗没进收件箱、没入队，之后的也没做", "a:5" not in {m["id"] for m in inbox.list(gf["id"], "all", None, 50)["items"]}
      and items("d10") == {"a:1", "a:2", "a:3", "a:4", "b:1", "b:2"}, items("d10"))
bff.start(gf["id"], None, False, NOW)
job = settle(bff, gf["id"], "ready")
bff.confirm(job["id"])
job = settle(bff, gf["id"], "done", "failed", "cancelled")
days = jsonl_ids("磁盘满")
check("……修好后再提取一次：JSONL 补齐、不重复，只多入队缺的", job["state"] == "done" and job["queued"] == 2
      and sorted(i for v in days.values() for i in v) == ["a:%d" % i for i in range(1, 7)] + ["b:1", "b:2"], (job["queued"], days))

# ---------- 回填 B 组：A 组里同一条没读的还是没读；B 组新进来的直接已读 ----------
gA = mon.save_group({"name": "A 组", "chats": ["s@chatroom"], "destinations": [], "archive": False})
inbox.add(gA["id"], [{"id": "s:2", "timestamp": ts("2026-12-12 09:00:00"), "chat": {"id": "s@chatroom"}, "text": "共享二"}])  # 监控进来的，还没读
gB = mon.save_group({"name": "B 组", "chats": ["s@chatroom"], "destinations": ["d11"], "archive": False})
s2 = inbox.events_after(None)["seq"]
job = bf.start(gB["id"], None, False, NOW)
job = settle(bf, gB["id"], "ready")
bf.confirm(job["id"])
job = settle(bf, gB["id"], "done", "failed", "cancelled")
read = {m["id"]: m["read"] for m in inbox.list(gB["id"], "all", None, 50)["items"]}
check("回填 B 组不把 A 组里同一条没读的标成已读（已读跟着消息走，B 组里这条也还没读）", job["state"] == "done"
      and inbox.unread_counts().get(gA["id"]) == 1 and read == {"s:1": True, "s:2": False}, (inbox.unread_counts(), read))
check("……B 组新进来的直接已读，没有提醒事件", inbox.events_after(s2)["events"] == [], inbox.events_after(s2)["events"])

# ---------- 暂停过的组（游标停在几天前）：终点是「现在」，确认时才把游标挪到现在，取消不动 ----------
gP = mon.save_group({"name": "暂停过", "chats": ["a@chatroom", "b@chatroom"], "destinations": ["d12"], "archive": False})
OLD = ts("2026-12-09 12:00:00")
mon.marks[f"{gP['id']}/a@chatroom"] = {"ts": OLD, "hashes": ["h"], "floor": None}  # 停之前监控到这；b 还没有游标
mon._save_marks()
marks_of = lambda gid: {k: v for k, v in json.loads(mon._marks_path().read_text(encoding="utf-8")).items() if k.startswith(gid + "/")}
before = marks_of(gP["id"])
job = bf.start(gP["id"], ts("2026-12-11 00:00:00"), False, NOW)
check("暂停过的组：终点 = now + 1（没在监控的组到「现在」），不是停下时的旧游标", [c["end_ts"] for c in job["chats"]] == [NOW + 1, NOW + 1], job["chats"])
job = settle(bf, gP["id"], "ready")
check("……预览条数是 [起点, now] 里的全部（a 3 条、b 2 条）", [c["count"] for c in job["chats"]] == [3, 2] and job["total"] == 5, job)
check("……开始、扫描都不动游标", marks_of(gP["id"]) == before == {f"{gP['id']}/a@chatroom": {"ts": OLD, "hashes": ["h"], "floor": None}}, marks_of(gP["id"]))
bf.cancel(job["id"])
check("取消：游标原样", marks_of(gP["id"]) == before and mon.cursor_ts(gP["id"], "b@chatroom") is None, marks_of(gP["id"]))
job = bf.start(gP["id"], ts("2026-12-11 00:00:00"), False, NOW)
job = settle(bf, gP["id"], "ready")
bf.confirm(job["id"])
job = settle(bf, gP["id"], "done", "failed", "cancelled")
check("确认后：这些会话的游标挪到 now（之后开始监控不把这几天当新消息涌进来），落盘",
      marks_of(gP["id"]) == {f"{gP['id']}/{c}": {"ts": NOW, "hashes": [], "floor": NOW} for c in ("a@chatroom", "b@chatroom")}
      and mon.cursor_ts(gP["id"], "a@chatroom") == NOW + 1, marks_of(gP["id"]))
check("……推的是 [起点, now] 的全部；then_run 关：组还是没开始", job["state"] == "done" and items("d12") == {"a:4", "a:5", "a:6", "b:1", "b:2"}
      and group(gP["id"])["running"] is False, (items("d12"), group(gP["id"])))

# ---------- 推到一半会话被移出组：这个会话停下（写原因），别的照做 ----------
gR = mon.save_group({"name": "移出组", "chats": ["a@chatroom", "b@chatroom"], "destinations": ["d13"], "archive": False})
job = bfg.start(gR["id"], None, False, NOW)
job = settle(bfg, gR["id"], "ready")
gate.hold = "a@chatroom"
bfg.confirm(job["id"])
check("推到第二窗前停住", until(gate.waiting.is_set), None)
mon.save_group({**group(gR["id"]), "chats": ["b@chatroom"]})
gate.gate.set()
job = settle(bfg, gR["id"], "done", "failed", "cancelled")
check("会话被移出组：之后的窗不再推，这个会话写原因；别的会话照做", job["state"] == "done" and "不在这个组" in job["chats"][0]["error"]
      and job["chats"][1]["error"] == "" and items("d13") == {"a:1", "b:1", "b:2"}, (job["chats"], items("d13")))
gate.hold, gate.gate, gate.waiting = None, threading.Event(), threading.Event()

# 上游给回的记录不是问的那个会话（chat.id 对不上）：这个会话停下，一条都不推
class WrongChat(GateSource):
    """确认后（on）问 b@chatroom 给回的记录 chat.id 是别的会话。"""
    on = False
    def history(self, chat, start_ts, end_ts, on_truncated=None):
        for page in self.inner.history(chat, start_ts, end_ts, on_truncated):
            yield [{**r, "chat": {**r["chat"], "id": "other@chatroom"}} for r in page] if self.on and chat == "b@chatroom" else page
wrong = WrongChat(SRC)
gW = mon.save_group({"name": "会话对不上", "chats": ["a@chatroom", "b@chatroom"], "destinations": ["d14"], "archive": False})
bfw = make(wrong)
job = bfw.start(gW["id"], None, False, NOW)
job = settle(bfw, gW["id"], "ready")
wrong.on = True
bfw.confirm(job["id"])
job = settle(bfw, gW["id"], "done", "failed", "cancelled")
check("记录的 chat.id 对不上：这个会话停下、写原因，一条都不推；别的照做", job["state"] == "done" and job["chats"][1]["error"]
      and job["chats"][0]["error"] == "" and items("d14") == {"a:%d" % i for i in range(1, 7)}, (job["chats"], items("d14")))

# ---------- 回填期间用户手动暂停过：做完不再自动开起来 ----------
gU = mon.save_group({"name": "单个暂停", "chats": ["a@chatroom"], "destinations": ["d15"], "archive": False})
mon.set_running(gU["id"], True)
job = bfg.start(gU["id"], None, True, NOW)
job = settle(bfg, gU["id"], "ready")
gate.hold = "a@chatroom"
bfg.confirm(job["id"])
check("推到第二窗前停住", until(gate.waiting.is_set), None)
check("确认时回填自己暂停：不算用户暂停", group(gU["id"])["running"] is False and mon.paused_at(gU["id"]) is None, mon.paused_at(gU["id"]))
mon.set_running(gU["id"], False)  # 用户在组页点了「暂停」
gate.gate.set()
job = settle(bfg, gU["id"], "done", "failed", "cancelled")
check("回填期间用户暂停过这个组：做完不再开（之前在跑、then_run 都不算）", job["state"] == "done" and group(gU["id"])["running"] is False, group(gU["id"]))
gate.hold, gate.gate, gate.waiting = None, threading.Event(), threading.Event()

gT = mon.save_group({"name": "确认前暂停", "chats": ["b@chatroom"], "destinations": ["d16"], "archive": False})
mon.set_running(gT["id"], True)
mon.set_running(gT["id"], False)  # 确认前用户暂停过
job = bf.start(gT["id"], None, True, NOW)
job = settle(bf, gT["id"], "ready")
bf.confirm(job["id"])
job = settle(bf, gT["id"], "done", "failed", "cancelled")
check("确认前暂停过、要求做完开始监控：照样开（只看确认之后的暂停）", job["state"] == "done" and group(gT["id"])["running"] is True, group(gT["id"]))
check("先开回组、再落「做完」：看得到任务做完的，组已经在跑了（不然轮询任务状态的会撞上组还没开）",
      outbox.finished.get(job["id"]) is True, outbox.finished.get(job["id"]))

gV = mon.save_group({"name": "全部暂停", "chats": ["a@chatroom"], "destinations": ["d17"], "archive": False})
mon.set_running(gV["id"], True)
job = bfg.start(gV["id"], None, False, NOW)
job = settle(bfg, gV["id"], "ready")
gate.hold = "a@chatroom"
bfg.confirm(job["id"])
check("推到第二窗前停住", until(gate.waiting.is_set), None)
mon.request_stop()  # 用户点了「全部暂停」
gate.gate.set()
job = settle(bfg, gV["id"], "done", "failed", "cancelled")
check("回填期间「全部暂停」过：做完不再开", job["state"] == "done" and group(gV["id"])["running"] is False, group(gV["id"]))
gate.hold, gate.gate, gate.waiting = None, threading.Event(), threading.Event()

# ---------- 起点早于保留期：夹到保留期里最早的一整天（不然写进去又被清掉、边界那天的 JSONL 重复追加） ----------
spath = tmpdir() / "settings.json"
spath.write_text(json.dumps({"retention_days": 30}), encoding="utf-8")
mon_s = QuietMonitor(str(STUB), dests, tmpdir() / "monitor-state.json", inbox=inbox, outbox=outbox, source=SRC, settings=wechat_settings.Settings(spath))
bfs = make(monitor=mon_s)
gS = mon_s.save_group({"name": "保留期", "chats": ["links@chatroom"], "destinations": ["d18"], "archive": False})
KEEP = taipei_midnight("2026-11-14")  # 台北今天（12-13）往前 29 天的 0 点：保留 30 天里最早的一整天
job = bfs.start(gS["id"], None, False, NOW)
check("保留 30 天、提取全部：起点夹到保留期里最早的一整天（台北 0 点），记下原来要的是全部", job["start_ts"] == KEEP and job["clamped_from"] == "all", job)
bfs.cancel(job["id"])
job = bfs.start(gS["id"], taipei_midnight("2026-11-01"), False, NOW)
check("……起点早于保留期：夹过去，clamped_from 是原来的日子（台北）", job["start_ts"] == KEEP and job["clamped_from"] == "2026-11-01", job)
job = settle(bfs, gS["id"], "ready")
check("……扫的是夹过之后的区间（11-14 到 11-25，12 天 × 60 条）", job["total"] == 720, job["total"])
bfs.cancel(job["id"])
job = bfs.start(gS["id"], KEEP, False, NOW)
check("……起点就在保留期里：不夹，clamped_from 为空", job["start_ts"] == KEEP and job["clamped_from"] is None, job)
bfs.cancel(job["id"])
spath.write_text(json.dumps({"retention_days": 0}), encoding="utf-8")
job = bfs.start(gS["id"], None, False, NOW)
check("一直留（0 天）：不夹", job["start_ts"] is None and job["clamped_from"] is None, job)
bfs.cancel(job["id"])
spath.write_text("{坏了", encoding="utf-8")
job = bfs.start(gS["id"], None, False, NOW)
check("设置文件坏了：不夹（同清理：不拿默认值办事）", job["start_ts"] is None and job["clamped_from"] is None, job)
bfs.cancel(job["id"])

check("没有线程意外死掉（除了模拟退出的）", [e for e in thread_errors if e is not Crash] == [], thread_errors)
summary()
