"""来源层单测（wechat_sources）：source_id、状态、按台北日切窗取历史（满了对半拆、1 小时还满回调）、增量 new_since
（同一分钟后到的不丢、两条一样的文字、旧版游标、超时降上限、不改传进来的游标）、过滤搬家后旧名字照用、查询历史。

时区：整个脚本在美西（TZ=America/Los_Angeles）跑，+08:00 的机器藏不住错：记录的 time、按天文件夹、导出、清理、
查询历史页的时间都得是台北时间；传给上游的 --start-time/--end-time 按本机时区写。

用自己的假 wechat-cli（写在临时目录里）：history 认 --start-time / --end-time（和上游一样按本机时区读，到秒或到分钟，
终点含这一秒）、--limit / --offset 按上游口径（从最新一条往前数）。HOME、XDG_CONFIG_HOME 指临时目录，不碰真实数据。

用法：.venv/bin/python tests/test_sources.py
"""
import copy, hashlib, json, os, re, sys, time, zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, write_json, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config"), "TZ": "America/Los_Angeles"})
time.tzset()

import wechat_records as wr
wr.ARCHIVE_DIR, wr.EXPORT_DIR = tmpdir() / "微信消息", tmpdir()  # 不碰真的「下载」
from wechat_records import TAIPEI, taipei_day, taipei_iso, taipei_midnight, taipei_now_str
import wechat_pipeline as pipeline
import wechat_sources
from wechat_sources import WeChatSource, account_source_id, default_source
import wechat_monitor as monitor
import wechat_settings

check("测试真的在美西时区跑", time.localtime(1797091200).tm_hour == 8 and time.localtime(1797091200).tm_mday == 12, time.localtime(1797091200))

# ---------- 假的 wechat-cli ----------
STUB_DIR = tmpdir()
STUB, STATE = STUB_DIR / "wechat-cli", STUB_DIR / "state.json"
STUB.write_text("#!" + sys.executable + '''
import json, os, sys, time
from datetime import datetime
path = os.environ["SOURCES_STUB_STATE"]
state = json.load(open(path, encoding="utf-8"))
args = sys.argv[1:]
with open(path + ".argv", "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\\n")
opts, pos, i = {}, [], 1
while i < len(args):
    if args[i].startswith("--"):
        opts[args[i]] = args[i + 1]
        i += 2
    else:
        pos.append(args[i])
        i += 1

def stamp(text):  # 和上游 parse_time_value 一样：本机时区，到秒或到分钟
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            pass
    sys.exit(2)

def line(r):  # 和上游 _build_history_line 一样：本机时区、到分钟
    return "[%s] %s: %s" % (datetime.fromtimestamp(r["timestamp"]).strftime("%Y-%m-%d %H:%M"), r["sender"], r["text"])

if args[0] == "sessions":
    print(json.dumps(state["sessions"], ensure_ascii=False))
elif args[0] == "history":
    rows = state["history"].get(pos[0])
    if rows is None:  # 会话在、本机一条消息都没存（上游的原话）
        sys.stderr.write("找不到 %s 的消息记录\\n" % pos[0])
        sys.exit(1)
    start = stamp(opts["--start-time"]) if "--start-time" in opts else 0
    end = stamp(opts["--end-time"]) if "--end-time" in opts else float("inf")
    rows = [r for r in rows if start <= r["timestamp"] <= end]
    limit, offset = int(opts.get("--limit", "50")), int(opts.get("--offset", "0"))
    page = sorted(rows, key=lambda r: r["timestamp"], reverse=True)[offset:offset + limit]
    if len(page) > state.get("slow_over", len(page)):  # 一次给太多条就慢
        time.sleep(5)
    page = sorted(page, key=lambda r: r["timestamp"])
    if os.environ.get("WECHAT_PLUS_JSON") == "1":
        page = [{"schema": "wechat-message/1", "id": r["id"], "chat": {"id": "x@chatroom", "name": pos[0], "kind": "group"},
                 "sender": {"id": "", "name": r["sender"]}, "timestamp": r["timestamp"], "type": "text", "text": r["text"],
                 "links": [], "_line": line(r)} for r in page]
    else:
        page = [line(r) for r in page]
    print(json.dumps({"chat": pos[0], "messages": page}, ensure_ascii=False))
else:
    sys.exit(2)
''', encoding="utf-8")
STUB.chmod(0o755)
os.environ["SOURCES_STUB_STATE"] = str(STATE)
ARGV = Path(str(STATE) + ".argv")

HIST = {"群A": [], "群B": [], "群C": [], "群D": [], "群E": [], "群F": []}
SESSIONS = [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1}]
EXTRA = {}

def feed():
    STATE.write_text(json.dumps({"sessions": SESSIONS, "history": HIST, **EXTRA}, ensure_ascii=False), encoding="utf-8")

def add(chat, when, text, who="张三"):
    HIST[chat].append({"id": "%s:%d" % (chat, len(HIST[chat]) + 1), "timestamp": when, "sender": who, "text": text})
    feed()

def ts(text):
    """台北时间 → Unix 秒。"""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TAIPEI).timestamp())

def local(when):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))

def calls():
    """假 wechat-cli 收到的 history 调用：[(--start-time, --end-time, --limit)]。"""
    out = []
    for a in map(json.loads, ARGV.read_text(encoding="utf-8").splitlines() if ARGV.exists() else []):
        if a[0] == "history":
            o = dict(zip(a[2::2], a[3::2]))
            out.append((o.get("--start-time"), o.get("--end-time"), o.get("--limit")))
    return out

feed()
sha = lambda name: "wechat-" + hashlib.sha256(name.encode()).hexdigest()[:12]

# ---------- 台北时间工具 ----------
check("TAIPEI 固定 +08:00、名字 Asia/Taipei", TAIPEI.utcoffset(None) == timedelta(hours=8) and TAIPEI.tzname(None) == "Asia/Taipei", TAIPEI)
check("taipei_midnight('2026-12-13') == 1797091200", taipei_midnight("2026-12-13") == 1797091200, taipei_midnight("2026-12-13"))
check("taipei_iso：2026-12-13T21:05:00+08:00", taipei_iso(1797091200 + 21 * 3600 + 300) == "2026-12-13T21:05:00+08:00",
      taipei_iso(1797091200 + 21 * 3600 + 300))
check("taipei_day：台北 0 点那一秒是当天，前一秒是前一天（美西这时还是 12 号上午）",
      taipei_day(1797091200) == "2026-12-13" and taipei_day(1797091199) == "2026-12-12", (taipei_day(1797091200), taipei_day(1797091199)))
now_text = taipei_now_str()
check("taipei_now_str：%Y-%m-%d %H:%M:%S，台北的现在", re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", now_text)
      and abs(datetime.strptime(now_text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TAIPEI).timestamp() - time.time()) < 5, now_text)

# ---------- source_id、状态、会话 ----------
cfg = write_json({"db_dir": "/Users/x/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_abc_1234/db_storage"})
check("source_id：账号文件夹名哈希", account_source_id(cfg) == "wechat-" + hashlib.sha256("wxid_abc_1234".encode()).hexdigest()[:12],
      account_source_id(cfg))
check("source_id：读不到配置", account_source_id(tmpdir() / "none.json") == "wechat-local", account_source_id(tmpdir() / "none.json"))
check("source_id：配置坏了、没有 db_dir", account_source_id(write_json([1])) == "wechat-local" and account_source_id(write_json({})) == "wechat-local"
      and account_source_id(write_json({"db_dir": 3})) == "wechat-local", None)
src = WeChatSource(str(STUB), "wechat-test")
check("WeChatSource：id、类型、名字", (src.source_id, src.kind, src.name, src.cli_bin) == ("wechat-test", "wechat", "本机微信", str(STUB)),
      (src.source_id, src.kind, src.name))
check("没提取密钥 → needs_init", src.status()["state"] == "needs_init" and src.status()["detail"], src.status())
check("没装 wechat-cli → error", WeChatSource(str(tmpdir() / "nope"), "x").status()["state"] == "error", None)
(HOME / ".wechat-cli").mkdir()
(HOME / ".wechat-cli" / "config.json").write_text(json.dumps({"db_dir": str(HOME / "xwechat_files" / "wxid_home_9" / "db_storage")}))
(HOME / ".wechat-cli" / "all_keys.json").write_text("{}")
check("就绪 → ready，带 id 和名字", src.status() == {"id": "wechat-test", "name": "本机微信", "state": "ready", "detail": ""}, src.status())
check("source_id：默认读 ~/.wechat-cli/config.json", account_source_id() == sha("wxid_home_9")
      and WeChatSource(str(STUB)).source_id == sha("wxid_home_9"), account_source_id())
check("default_source：本机微信", isinstance(default_source(str(STUB)), WeChatSource) and default_source(str(STUB)).cli_bin == str(STUB)
      and default_source(str(STUB)).source_id == sha("wxid_home_9"), None)
check("sessions：原样给会话列表", src.sessions() == SESSIONS, src.sessions())

# ---------- history：按台北日切窗 ----------
for day in ("2026-03-01", "2026-03-02", "2026-03-03"):
    base = taipei_midnight(day)
    for off in (0, 1, 12 * 3600, 86399):
        add("群A", base + off, "%s+%d" % (day, off))
add("群A", ts("2026-02-28 23:59:59"), "起点前一秒")
add("群A", ts("2026-03-04 00:00:00"), "终点那一秒")
ARGV.unlink(missing_ok=True)
pages = list(src.history("群A", ts("2026-03-01 00:00:00"), ts("2026-03-04 00:00:00")))
flat = [r["timestamp"] for p in pages for r in p]
check("history：从旧到新、不重", flat == sorted(set(flat)), flat)
check("history：终点前一秒的有、终点那一秒的没有", ts("2026-03-03 23:59:59") in flat and ts("2026-03-04 00:00:00") not in flat, flat)
check("history：起点那一秒的有、起点前一秒的没有", ts("2026-03-01 00:00:00") in flat and ts("2026-02-28 23:59:59") not in flat, flat)
check("history：一天一个窗口", len(pages) == 3 and [{taipei_day(r["timestamp"]) for r in p} for p in pages]
      == [{"2026-03-01"}, {"2026-03-02"}, {"2026-03-03"}], [[taipei_day(r["timestamp"]) for r in p] for p in pages])
check("history：结构化记录，带内部字段", all(r.get("schema") == "wechat-message/1" and r.get("_line") for p in pages for r in p), pages[:1])
check("history：传给上游的起止按本机时区写（台北 0 点 = 美西前一天 8 点），终点写前一秒",
      calls() and calls()[0][:2] == ("2026-02-28 08:00:00", "2026-03-03 07:59:59"), calls())
check("history：每次最多问 HISTORY_LIMIT（1000）条，比监控的 5000 小（一次 5000 条带媒体要几百秒，会超时）",
      wechat_sources.HISTORY_LIMIT == 1000 and calls()[0][2] == "1000", calls())

# 设备在美西、几天放不进一次：按台北的日子拆开取，每天一窗，传给上游的是那一天在本机时区的起止，不重不漏
wechat_sources.HISTORY_LIMIT = 5
ARGV.unlink(missing_ok=True)
pages = list(src.history("群A", ts("2026-03-01 00:00:00"), ts("2026-03-04 00:00:00")))
wechat_sources.HISTORY_LIMIT = 1000
want = sorted(r["timestamp"] for r in HIST["群A"] if ts("2026-03-01 00:00:00") <= r["timestamp"] < ts("2026-03-04 00:00:00"))
windows = {c[:2] for c in calls()}
check("history 按台北日切窗、设备在美西也不重不漏", [r["timestamp"] for p in pages for r in p] == want and len(pages) == 3
      and {("2026-02-28 08:00:00", "2026-03-01 07:59:59"), ("2026-03-01 08:00:00", "2026-03-02 07:59:59"),
           ("2026-03-02 08:00:00", "2026-03-03 07:59:59")} <= windows, (len(pages), sorted(windows)))

# 稀疏的长区间（「全部」从 1970 年起）：不逐天去问上游，取得下就一次取完，再按台北日分窗
ARGV.unlink(missing_ok=True)
pages = list(src.history("群A", 0, ts("2026-12-13 00:00:00")))
check("history：稀疏的长区间不逐天调上游，空的日子不给窗口", len(calls()) == 1 and len(pages) == 5
      and [r["timestamp"] for p in pages for r in p] == sorted(r["timestamp"] for r in HIST["群A"]), (len(calls()), len(pages)))

# 某天条数 >= DRAIN_LIMIT：对半拆到不满为止；拆到 1 小时还满就回调 on_truncated 并照给
for i in range(25):
    add("群B", taipei_midnight("2026-04-01") + 3000 * i, "四月一日%d" % i)
wechat_sources.HISTORY_LIMIT = 10
pages = list(src.history("群B", taipei_midnight("2026-04-01"), taipei_midnight("2026-04-02")))
check("history：满了对半拆", len(pages) == 1 and [r["text"] for r in pages[0]] == ["四月一日%d" % i for i in range(25)],
      [len(p) for p in pages])
for i in range(15):
    add("群B", ts("2026-04-02 10:00:00") + i, "挤在一起%d" % i)
for i in range(3):
    add("群B", ts("2026-04-02 15:00:00") + i, "下午%d" % i)
cut = []
pages = list(src.history("群B", taipei_midnight("2026-04-02"), taipei_midnight("2026-04-03"), on_truncated=lambda a, b: cut.append((a, b))))
texts = [r["text"] for p in pages for r in p]
check("history：1 小时还满 → on_truncated", len(cut) == 1 and cut[0][1] - cut[0][0] <= 3600
      and cut[0][0] <= ts("2026-04-02 10:00:00") and cut[0][1] > ts("2026-04-02 10:00:14"), cut)
check("……满的那一窗照给最新的那些，别的时段一条不少", len(pages) == 1
      and texts == ["挤在一起%d" % i for i in range(5, 15)] + ["下午%d" % i for i in range(3)], texts)
check("……没给回调也照给", [r["text"] for p in src.history("群B", taipei_midnight("2026-04-02"), taipei_midnight("2026-04-03")) for r in p] == texts, None)
wechat_sources.HISTORY_LIMIT = 1000

# 一段里条数多、每条还要查媒体，上游超时：当成「取满了」拆开再取，拿全；拆到 SPLIT_MIN 还超时才算这个会话失败
for h in (2, 5, 8, 11, 14, 17, 20, 23):
    add("群F", taipei_midnight("2026-05-01") + h * 3600, "五月一日%d点" % h)
for h in (3, 9, 15):
    add("群F", taipei_midnight("2026-05-02") + h * 3600, "五月二日%d点" % h)
EXTRA["slow_over"] = 6  # 一次给超过 6 条就要 5 秒
feed()
wechat_sources.DRAIN_TIMEOUT = 1
ARGV.unlink(missing_ok=True)
t0 = time.time()
try:
    got = [r["text"] for p in src.history("群F", taipei_midnight("2026-05-01"), taipei_midnight("2026-05-03")) for r in p]
except pipeline.PipelineError as e:
    got = repr(e)
check("history：超时当成取满了，拆开再取，一条不少", got == ["五月一日%d点" % h for h in (2, 5, 8, 11, 14, 17, 20, 23)]
      + ["五月二日%d点" % h for h in (3, 9, 15)], got)
check("……先整段问、超时了按台北 0 点拆，一天的还超时再对半拆", [c[:2] for c in calls()] == [
      (local(taipei_midnight("2026-05-01")), local(taipei_midnight("2026-05-03") - 1)),
      (local(taipei_midnight("2026-05-01")), local(taipei_midnight("2026-05-02") - 1)),
      (local(taipei_midnight("2026-05-01")), local(taipei_midnight("2026-05-01") + 43200 - 1)),
      (local(taipei_midnight("2026-05-01") + 43200), local(taipei_midnight("2026-05-02") - 1)),
      (local(taipei_midnight("2026-05-02")), local(taipei_midnight("2026-05-03") - 1))] and time.time() - t0 < 10, (calls(), time.time() - t0))
for i in range(8):
    add("群F", taipei_midnight("2026-05-03") + 36000 + i, "挤在一秒堆里%d" % i)
wechat_sources.SPLIT_MIN = 43200  # 少拆几层，测试快一点
t0 = time.time()
check("history：拆到 SPLIT_MIN 还超时 → 抛 PipelineError（这个会话失败）",
      raises(lambda: list(src.history("群F", taipei_midnight("2026-05-03"), taipei_midnight("2026-05-04"))), pipeline.PipelineError, "超时")
      and time.time() - t0 < 5, time.time() - t0)
wechat_sources.SPLIT_MIN, wechat_sources.DRAIN_TIMEOUT = 3600, 300
EXTRA.clear(); feed()
check("history：本机没存这个会话的消息 → 一窗都没有", list(src.history("没存过", 0, ts("2026-12-13 00:00:00"))) == [], None)
check("history：起点不早于终点 → 一窗都没有", list(src.history("群A", ts("2026-03-02 00:00:00"), ts("2026-03-02 00:00:00"))) == [], None)

# 美西夏令时结束那天（2026-11-01）1 点那一小时本机时间走两遍，上游按第一遍读：终点读早了不能漏，起点读早了不能多
first = int(datetime(2026, 11, 1, 8, 10, tzinfo=timezone.utc).timestamp())   # 本机 01:10（夏令时，第一遍）
second = int(datetime(2026, 11, 1, 9, 10, tzinfo=timezone.utc).timestamp())  # 本机 01:10（标准时间，第二遍）
add("群D", first, "第一遍"); add("群D", second, "第二遍")
end = int(datetime(2026, 11, 1, 9, 30, tzinfo=timezone.utc).timestamp())
got = [r["text"] for p in src.history("群D", first - 600, end) for r in p]
check("history：夏令时那一小时走两遍，终点在第二遍里也不漏", got == ["第一遍", "第二遍"], got)
got = [r["text"] for p in src.history("群D", int(datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc).timestamp()), end) for r in p]
check("history：起点在第二遍里，第一遍的不多给", got == ["第二遍"], got)

# ---------- new_since：增量（原来监控里的取 + 去重，行为不变） ----------
T = lambda h, m, s: int(datetime(2026, 12, 13, h, m, s, tzinfo=TAIPEI).timestamp())

def drain(chat, cur, session_ts=None):
    got, nxt = src.new_since(chat, cur, session_ts or HIST[chat][-1]["timestamp"])
    return [r["text"] for r in got], nxt

add("群C", T(12, 0, 5), "开始前")
cur = {"ts": T(12, 0, 5), "hashes": [], "floor": T(12, 0, 5)}  # 监控刚加进组时存的游标：这一秒和更早的都算历史
sent = []
for when, text in ((T(12, 0, 20), "第二条"), (T(12, 0, 40), "第三条"), (T(12, 1, 10), "第四条")):
    add("群C", when, text)
    got, cur = drain("群C", cur)
    sent += got
check("new_since：同一分钟后到的不丢", sent == ["第二条", "第三条", "第四条"], sent)
add("群C", T(12, 1, 30), "同一秒甲"); got1, cur = drain("群C", cur)
add("群C", T(12, 1, 30), "同一秒乙"); got2, cur = drain("群C", cur)
add("群C", T(12, 1, 31), "下一秒"); got3, cur = drain("群C", cur)
check("new_since：同一秒后到的补上，给过的不再给", (got1, got2, got3) == (["同一秒甲"], ["同一秒乙"], ["下一秒"]), (got1, got2, got3))
got, idle = drain("群C", cur, T(12, 1, 50))
check("new_since：没有新记录 → 空，游标推进到会话时间", got == [] and idle["ts"] == T(12, 1, 50) and idle["hashes"] == cur["hashes"], idle)
add("群C", T(12, 2, 0), "[图片]"); a, cur = drain("群C", cur)
add("群C", T(12, 2, 20), "[图片]"); b, cur = drain("群C", cur)
check("new_since：同一分钟同一个人两条一样的文字，两条都给", a == ["[图片]"] and b == ["[图片]"], (a, b))
got, nxt = src.new_since("群C", cur, T(12, 2, 20))
check("new_since：返回的游标 ts、hashes（旧 + 新，最多 400）、floor", got == [] and nxt["ts"] == T(12, 2, 20) and nxt["floor"] is None
      and len(nxt["hashes"]) == 8 and len(set(nxt["hashes"])) == 8, nxt)
check("new_since：每条带 _line", all(r.get("_line") for r in src.new_since("群C", {"ts": T(12, 0, 5), "hashes": []}, T(12, 2, 20))[0]), None)

# 旧版游标：hashes 是那一行文字的哈希；没查过的会话 hashes 空、没有 floor
line = "[%s] 张三: [图片]" % datetime.fromtimestamp(T(12, 2, 20)).strftime("%Y-%m-%d %H:%M")
add("群C", T(12, 3, 0), "升级后")
got, _ = drain("群C", {"ts": T(12, 2, 20), "hashes": [wechat_sources._hash(line)]})
check("new_since：旧版游标照样有效，边界上给过的不再给", got == ["升级后"], got)
add("群C", T(12, 4, 0), "再下一条")
got, nxt = drain("群C", {"ts": T(12, 3, 0), "hashes": []})
check("new_since：旧版没查过的会话，开始前最后一条不给，之后的照给", got == ["再下一条"] and nxt["floor"] is None, (got, nxt))

# 不改传进来的游标
cur = {"ts": T(12, 0, 5), "hashes": [], "floor": T(12, 0, 5), "limit": 50, "archived": ["x"], "group": {"id": "g"}}
before = copy.deepcopy(cur)
got, nxt = drain("群C", cur)
check("new_since：不改传进来的游标（超时的 limit 除外）", cur == before and nxt is not cur, cur)
check("new_since：返回的游标去掉 limit，别的键原样带着", "limit" not in nxt and nxt["archived"] == ["x"] and nxt["group"] == {"id": "g"}
      and nxt["ts"] == T(12, 4, 0) and len(got) == 10, nxt)

# 超时：下一次少取（记在传进来的游标里），降到十分之一、最少 DRAIN_MIN
add("群E", T(10, 0, 0), "开始前")
for i in range(300):
    add("群E", T(12, 30, 0) + i, "积压%d" % i)
EXTRA["slow_over"] = 60
feed()
wechat_sources.DRAIN_TIMEOUT = 1
cur = {"ts": T(10, 0, 0), "hashes": [], "floor": T(10, 0, 0)}
before = copy.deepcopy(cur)
t0 = time.time()
first_try = raises(lambda: src.new_since("群E", cur, T(12, 34, 59)), pipeline.PipelineError)
check("new_since：超时 → cursor['limit'] 降到十分之一并抛 PipelineError", first_try and cur.get("limit") == 500, cur.get("limit"))
check("……别的键一个不动", {k: v for k, v in cur.items() if k != "limit"} == before, cur)
raises(lambda: src.new_since("群E", cur, T(12, 34, 59)), pipeline.PipelineError)
check("……再超时降到 DRAIN_MIN", cur.get("limit") == wechat_sources.DRAIN_MIN == 50, cur.get("limit"))
full = []
got, nxt = src.new_since("群E", cur, T(12, 34, 59), on_truncated=full.append)
check("new_since：按降下来的条数取到最新的那些，取满了回调条数", [r["text"] for r in got] == ["积压%d" % i for i in range(250, 300)]
      and full == [50] and "limit" not in nxt and cur["limit"] == 50, (len(got), full))
check("……每次超时都按 DRAIN_TIMEOUT 掐断", time.time() - t0 < 10, time.time() - t0)
wechat_sources.DRAIN_TIMEOUT = 300
EXTRA.clear(); feed()

# ---------- 过滤搬家 ----------
check("passes 搬家后 wechat_monitor.passes 仍可用", monitor.passes is wechat_sources.passes and monitor._words is wechat_sources.words, None)
check("words：逗号、换行隔开，去空去重", wechat_sources.words("芯片，GPU,芯片, \n算力", "关键词") == ["芯片", "GPU", "算力"], None)
check("passes：类型、关键词、发送者", wechat_sources.passes({"types": ["text"], "include": ["gpu"], "senders": ["张三"]},
      {"type": "text", "text": "新 GPU", "links": [], "sender": {"name": "张三"}}) and not wechat_sources.passes({"exclude": ["gpu"]},
      {"type": "text", "text": "GPU", "links": []}), None)
check("监控默认用本机微信来源；也能传进来", isinstance(monitor.Monitor(str(STUB), None, tmpdir() / "s.json").source, WeChatSource)
      and monitor.Monitor(str(STUB), None, tmpdir() / "s.json", source=src).source is src, None)

# ---------- query：导出 / /api/messages 要记录，查询历史页要行（时间换成台北） ----------
title, rows = src.query(chat="群A", limit=3)
check("query()：结构化记录", title == "群A" and len(rows) == 3 and all(r.get("schema") == "wechat-message/1" for r in rows), rows[:1])
newest = sorted(r["timestamp"] for r in HIST["群A"])[-3:]
title, msgs = src.query(display=True, chat="群A", limit=3)
want = [datetime.fromtimestamp(t, TAIPEI).strftime("%Y-%m-%d %H:%M") for t in newest]
check("query(display=True)：给页面的行，时间换成台北", [m["time"] for m in msgs] == want
      and all(m["raw"].startswith("[%s] 张三: " % w) and m["sender"] == "张三" for m, w in zip(msgs, want)), (msgs, want))
check("query(display=True)：上游原来给的是本机时间（美西）", any(m["time"] != datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
      for m, t in zip(msgs, newest)), None)

# ---------- 记录的 time、按天文件夹、导出、清理：台北时间 ----------
import wechat_cli_plus as plus

class FakeMessages:
    decompress_content = staticmethod(lambda raw, ct: raw)
    _split_msg_type = staticmethod(lambda t: (t, 0))
    _format_message_text = staticmethod(lambda *a, **k: ("", "你好"))
    _parse_message_content = staticmethod(lambda content, t, g: ("", content))
    _resolve_sender_label = staticmethod(lambda *a: "张三")

when = ts("2026-12-13 00:30:00")  # 台北已经是 13 号，美西还是 12 号上午
rec = plus.build_record(FakeMessages, (1, 1, when, 0, "你好", 0), {"username": "wxid_a", "display_name": "张三", "is_group": False},
                        {}, {}, None, line="[x] 张三: 你好")
check("time 字段是台北时间", rec["time"].endswith("+08:00") and rec["time"] == taipei_iso(rec["timestamp"])
      and rec["time"] == "2026-12-13T00:30:00+08:00", rec["time"])

# ---------- 缩略图宽高、链接缩略图（属性路径是暂定的，见 wechat_cli_plus.DIM_SOURCES） ----------
IMG_XML = '<msg><img aeskey="k" length="100" hdlength="2000" cdnthumbwidth="300" cdnthumbheight="200"/></msg>'
VID_XML = '<msg><videomsg playlength="9" length="1000" cdnthumbwidth="720" cdnthumbheight="1280"/></msg>'
EMO_XML = '<msg><emoji cdnurl="http://vweixinf.tc.qq.com/x" width="240" height="240"/></msg>'
FIN_XML = ('<msg><appmsg><title>t</title><type>51</type><finderFeed><nickname>n</nickname><mediaList><media>'
           '<mediaType>4</mediaType><width>1080</width><height>1920</height></media></mediaList></finderFeed></appmsg></msg>')
check("宽高", [plus.media_dims(b, x) for b, x in ((3, IMG_XML), (43, VID_XML), (47, EMO_XML), (49, FIN_XML))]
      == [(300, 200), (720, 1280), (240, 240), (1080, 1920)], None)
BAD = ['<msg><img length="1"/></msg>', '<msg><img cdnthumbwidth="0" cdnthumbheight="200"/></msg>',
       '<msg><img cdnthumbwidth="abc" cdnthumbheight="200"/></msg>', '<msg><img cdnthumbwidth="20000" cdnthumbheight="200"/></msg>',
       '<msg><img cdnthumbwidth="300"/></msg>', '<msg><img cdnthumbwidth="300.5" cdnthumbheight="200"/></msg>',
       '<msg><img cdnthumbwidth="-3" cdnthumbheight="200"/></msg>', '<msg><img cdnthumbwidth="300" cdnthumbheight="10001"/></msg>',
       '', '你好', '<msg><img cdnthumbwidth="30', '<!DOCTYPE x [<!ENTITY a "b">]>' + IMG_XML]
check("宽高不合法就不要", all(plus.media_dims(3, x) is None for x in BAD), [plus.media_dims(3, x) for x in BAD])
check("宽高：边界 1 和 10000 要，别的类型、空值不要不报错",
      plus.media_dims(3, '<msg><img cdnthumbwidth="10000" cdnthumbheight="1"/></msg>') == (10000, 1)
      and plus.media_dims(34, IMG_XML) is None and plus.media_dims(49, IMG_XML) is None and plus.media_dims(3, None) is None
      and plus.media_dims(47, FIN_XML) is None, None)
MEDIA_CTX = {"username": "wxid_a", "display_name": "张三", "is_group": False}
rec = plus.build_record(FakeMessages, (2, 3, when, 0, IMG_XML, 0), MEDIA_CTX, {}, {}, None, media={"k": "img", "p": "x"})
check("记录带宽高", rec["media"]["width"] == 300 and rec["media"]["height"] == 200 and wr.public(rec)["media"]["height"] == 200
      and wr.public(rec)["media"]["width"] == 300 and "_ref" not in wr.public(rec)["media"], rec["media"])
rec = plus.build_record(FakeMessages, (3, 3, when, 0, '<msg><img length="1"/></msg>', 0), MEDIA_CTX, {}, {}, None, media={"k": "img", "p": "x"})
check("读不到宽高就没有这两个字段", "width" not in rec["media"] and "height" not in rec["media"], rec["media"])
rec = plus.build_record(FakeMessages, (4, 3, when, 0, IMG_XML, 0), MEDIA_CTX, {}, {}, None)
check("没有媒体的记录不凭空多出 media", "media" not in rec, rec.get("media"))
rec = plus.build_record(FakeMessages, (5, 49, when, 0, FIN_XML, 0), MEDIA_CTX, {}, {}, None, media={"k": "finder", "p": "x"})
check("视频号封面也带宽高", rec["media"]["kind"] == "cover" and (rec["media"]["width"], rec["media"]["height"]) == (1080, 1920), rec["media"])

ART_XML = ('<msg><appmsg><title>标题</title><des>摘要</des><type>%d</type><url>http://mp.weixin.qq.com/s?x=1</url>'
           '<thumburl>%s</thumburl></appmsg></msg>')
THUMB = "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0"
check("链接缩略图", plus.structure(49, 5, ART_XML % (5, THUMB))[1]["thumb_url"] == THUMB, plus.structure(49, 5, ART_XML % (5, THUMB)))
check("缩略图：链接、音乐、认不出的卡片都带，两头的空白去掉",
      all(plus.structure(49, k, ART_XML % (k, "\n  " + THUMB + " \n"))[1].get("thumb_url") == THUMB for k in (3, 4, 5, 9999)), None)
check("缩略图：不安全的地址不要", all("thumb_url" not in plus.structure(49, 5, ART_XML % (5, u))[1]
      for u in ("javascript:alert(1)", "https://evil.example/a.jpg", "data:image/png;base64,AA", "http://127.0.0.1:8765/api/state",
                "https://qpic.cn.evil.example/a.jpg", "")), None)
check("缩略图：没有 thumburl 就没有这个字段，小程序、文件不带",
      "thumb_url" not in plus.structure(49, 5, ART_XML.replace("<thumburl>%s</thumburl>", "") % 5)[1]
      and all("thumb_url" not in plus.structure(49, k, ART_XML % (k, THUMB))[1] for k in (33, 6, 24)), None)

# 没有 thumburl（或不合规）时取 appmsg 下任何层级的 coverpicimageurl（真库里链接卡片多半只有它，见 spec 4.4）；两个都要过 sticker_allowed
COVER = "https://mmbiz.qpic.cn/mmbiz_jpg/cover/0"
ART_HEAD = '<msg><appmsg><title>标题</title><des>摘要</des><type>%d</type><url>http://mp.weixin.qq.com/s?x=1</url>'
def art(extra, kind=5):
    return plus.structure(49, kind, (ART_HEAD % kind) + extra + "</appmsg></msg>")[1]
cover_direct = "<coverpicimageurl>%s</coverpicimageurl>" % COVER
cover_nested = "<mmreader><category><item><coverpicimageurl><![CDATA[%s]]></coverpicimageurl></item></category></mmreader>" % COVER
check("缩略图：没有 thumburl、有 coverpicimageurl（appmsg 的直接子元素）→ 取它", art(cover_direct).get("thumb_url") == COVER, art(cover_direct))
check("缩略图：coverpicimageurl 在 appmsg 更深的层级里也取得到（CDATA 也行）", art(cover_nested).get("thumb_url") == COVER, art(cover_nested))
check("缩略图：coverpicimageurl 两头的空白去掉；链接、音乐、认不出的卡片都取",
      all(art("<coverpicimageurl>\n  %s \n</coverpicimageurl>" % COVER, k).get("thumb_url") == COVER for k in (3, 4, 5, 9999)), None)
check("缩略图：coverpicimageurl 是别的域名（或不安全的地址）→ 没有 thumb_url，不发网络请求的前提",
      all("thumb_url" not in art("<coverpicimageurl>%s</coverpicimageurl>" % u)
          for u in ("https://evil.example/a.jpg", "javascript:alert(1)", "data:image/png;base64,AA", "http://127.0.0.1:8765/api/state",
                    "https://qpic.cn.evil.example/a.jpg", "https://mmbiz.qpic.cn:8443/a.jpg", "")), None)
check("缩略图：thumburl 和 coverpicimageurl 都有 → 用 thumburl", art("<thumburl>%s</thumburl>%s" % (THUMB, cover_direct)).get("thumb_url") == THUMB, art("<thumburl>%s</thumburl>%s" % (THUMB, cover_direct)))
check("缩略图：thumburl 不合规（别的域、空）、coverpicimageurl 合规 → 退到 coverpicimageurl",
      all(art("<thumburl>%s</thumburl>%s" % (u, cover_direct)).get("thumb_url") == COVER for u in ("https://evil.example/a.jpg", "")), None)
check("缩略图：两个都不合规 → 没有 thumb_url", "thumb_url" not in art("<thumburl>https://evil.example/a.jpg</thumburl><coverpicimageurl>https://evil.example/b.jpg</coverpicimageurl>"), None)
check("缩略图：小程序、文件、笔记带 coverpicimageurl 也不写 thumb_url", all("thumb_url" not in art(cover_direct, k) for k in (33, 6, 24)), None)

root = tmpdir() / "情报"
record = {"schema": wr.SCHEMA, "id": "wxid_a:1", "chat": {"id": "wxid_a", "name": "张三", "kind": "private"},
          "sender": {"id": "", "name": "张三"}, "time": taipei_iso(when), "timestamp": when, "type": "text", "text": "你好", "links": []}
wr.Archive(root, lambda: "").add([record])
check("按天文件夹按台北的日子", wr.Archive.day(record) == taipei_day(when) == "2026-12-13" and (root / "2026-12-13.jsonl").is_file()
      and not (root / "2026-12-12.jsonl").exists(), sorted(p.name for p in root.iterdir()))

day_before = datetime.now(TAIPEI).strftime("%Y%m%d")
path = wr.export_zip("群A", [dict(record)], tmpdir(), "")
day_after = datetime.now(TAIPEI).strftime("%Y%m%d")
doc = json.loads(zipfile.ZipFile(path).read("messages.json"))
check("导出文件名里的日期按台北", path.name in ("群A-%s.zip" % day_before, "群A-%s.zip" % day_after), path.name)
check("exported_at 按台北", doc["exported_at"].endswith("+08:00")
      and abs(datetime.fromisoformat(doc["exported_at"]).timestamp() - time.time()) < 60, doc["exported_at"])

croot = tmpdir()
mine = croot / "情报"
mine.mkdir()
(mine / ".wechat-monitor").write_text("")
for d in ("2026-12-05", "2026-12-06"):
    (mine / f"{d}.jsonl").write_text("x")
    (mine / d).mkdir()
spath = tmpdir() / "settings.json"
spath.write_text(json.dumps({"archive_dir": str(croot), "channels_dir": str(tmpdir()), "retention_days": 7}), encoding="utf-8")
mc = monitor.Monitor(str(STUB), None, tmpdir() / "monitor-state.json", settings=wechat_settings.Settings(spath))
mc.save_group({"name": "情报", "chats": ["a@chatroom"]})
mc.cleanup(ts("2026-12-13 03:00:00"))  # 台北 13 号凌晨 3 点 = 美西 12 号上午 11 点：台北今天往前 7 天是 12-06
check("清理按台北的日子：台北今天往前 N 天之前的删掉", not (mine / "2026-12-05.jsonl").exists() and not (mine / "2026-12-05").exists()
      and (mine / "2026-12-06.jsonl").exists() and (mine / "2026-12-06").exists(), sorted(p.name for p in mine.iterdir()))

summary()
