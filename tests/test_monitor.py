"""监控引擎单测：同一分钟里先后到的消息不丢、两次查询之间来很多条不丢、清理只动控制台标记过的组文件夹、
设置文件坏了不删文件、两次清理不重叠、改了组下一轮就对齐新会话、监控取全部会话（排在最近 50 个以外的照查）、有消息库没有密钥时整轮停下等补提、存 JSONL 的权限；
接发件流：每个目的地入队一次、入队后游标才前进、发件流写不进去游标不动、目的地坏了不挡监控；组的 source_id、seed_marks、
cursor_ts、alert；每日核查（迟到的消息补进收件箱、存档、发件流，什么时候做、做过记住，见最后一段，在美西时区跑）。

用自己的假 wechat-cli（写在临时目录里）：history 认 --start-time 到秒、--end-time（终点含这一秒）、--limit / --offset 按上游口径（从最新一条往前数）。
只用临时目录，不碰真的「下载」；HOME、XDG_CONFIG_HOME 指临时目录（组的 source_id 默认读 ~/.wechat-cli/config.json）。

用法：.venv/bin/python tests/test_monitor.py
"""
import json, os, sqlite3, stat, sys, threading, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})
import wechat_records as wr
wr.ARCHIVE_DIR, wr.EXPORT_DIR = tmpdir() / "微信消息", tmpdir()  # 不碰真的「下载」
import wechat_inbox, wechat_monitor as monitor, wechat_sender, wechat_settings, wechat_sources
from wechat_destinations import DestinationError, PushError
from wechat_outbox import Outbox

# ---------- 假的 wechat-cli ----------
STUB_DIR = tmpdir()
STUB, STATE = STUB_DIR / "wechat-cli", STUB_DIR / "state.json"
STUB.write_text("#!" + sys.executable + '''
import json, os, sys, time
from datetime import datetime
path = os.environ["MONITOR_STUB_STATE"]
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

def stamp(text):  # 和上游一样：到秒、或到分钟
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            pass
    sys.exit(2)

if args[0] == "sessions":  # 和上游一样：按最后一条的时间从新到旧，只给 --limit 个
    rows = sorted(state["sessions"], key=lambda r: r["timestamp"], reverse=True)
    print(json.dumps(rows[:int(opts.get("--limit", "50"))], ensure_ascii=False))
elif args[0] == "history":
    if pos[0] not in state["history"]:  # 监控按 username 问上游，不按会话名（重名、名字互相包含时会问错会话）
        sys.stderr.write("找不到聊天对象: %s\\n" % pos[0])
        sys.exit(1)
    if "--end-time" in opts and pos[0] in state.get("fail_end", []):  # 只让核查（带终点）读这个会话时出错，增量照常
        sys.stderr.write("数据库读不了\\n")
        sys.exit(1)
    start = stamp(opts["--start-time"]) if "--start-time" in opts else 0
    end = stamp(opts["--end-time"]) if "--end-time" in opts else float("inf")  # 和上游一样：终点含这一秒
    rows = [r for r in state["history"][pos[0]] if start <= r["timestamp"] <= end]
    limit, offset = int(opts.get("--limit", "50")), int(opts.get("--offset", "0"))
    page = sorted(rows, key=lambda r: r["timestamp"], reverse=True)[offset:offset + limit]
    if len(page) > state.get("slow_over", len(page)):  # 一次给太多条就慢（积压很久、每条都要查媒体）
        time.sleep(5)
    print(json.dumps({"chat": pos[0], "messages": sorted(page, key=lambda r: r["timestamp"])}, ensure_ascii=False))
else:
    sys.exit(2)
''', encoding="utf-8")
STUB.chmod(0o755)
os.environ["MONITOR_STUB_STATE"] = str(STATE)
ARGV = Path(str(STATE) + ".argv")

NAMES = {"a@chatroom": "群A", "b@chatroom": "群B", "c@chatroom": "群C", "d@chatroom": "群D", "e@chatroom": "群E"}
HIST = {u: [] for u in NAMES}
SESSION = {}  # 会话列表里的时间戳；没写就取最后一条消息的
OTHERS = []  # 会话列表里别的会话（不在哪个组里），把监控的会话挤出最近的 50 个用
SLOW = {}  # {"slow_over": N}：history 一次给超过 N 条时假 wechat-cli 要 5 秒；{"fail_end": [会话]}：核查读这些会话时出错

def at(h, m, s):
    return datetime(2026, 12, 13, h, m, s)

def msg(chat, n, when, text, who="张三"):
    """一条结构化记录（字段同 wechat_cli_plus.build_record）：timestamp 到秒，_line 里的时间只到分钟，和上游一样。"""
    return {"schema": wr.SCHEMA, "id": f"{chat}:{n}", "chat": {"id": chat, "name": NAMES[chat], "kind": "group"},
            "sender": {"id": "", "name": who}, "timestamp": int(when.timestamp()), "type": "text", "text": text, "links": [],
            "_line": "[%s] %s: %s" % (when.strftime("%Y-%m-%d %H:%M"), who, text)}

def feed():
    STATE.write_text(json.dumps({
        "sessions": [{"chat": NAMES[u], "username": u, "is_group": True,
                      "timestamp": SESSION.get(u) or (rs[-1]["timestamp"] if rs else 1000)} for u, rs in HIST.items()] + OTHERS,
        "history": {u: rs for u, rs in HIST.items()}, **SLOW}, ensure_ascii=False), encoding="utf-8")

def add(chat, when, text, **kw):
    HIST[chat].append(msg(chat, len(HIST[chat]) + 1, when, text, **kw))
    SESSION.pop(chat, None)
    feed()

class RecordingStore:
    """目的地表 + 发件流的替身：get 给目的地配置，enqueue 记下每次放进发件流的（会话名, 正文）；deliver_to 不该再被调。"""
    def __init__(self): self.calls, self.direct = [], []
    def public(self): return [{"id": "d1"}]
    def get(self, i): return {"id": i, "name": "目的地" + i, "type": "webhook", "content": "records"}
    def enqueue(self, dest, group, records, kind, source_id, now):
        self.calls.append((records[0]["chat"]["name"], [r["text"] for r in records]))
        return []
    def run_log(self, *a, **kw): pass
    def deliver_to(self, *a):
        self.direct.append(a)
        return []
    def sent(self, chat):
        return [t for c, texts in self.calls if c == chat for t in texts]

def tick(mon, now=None):
    """不等间隔，这一轮就查。"""
    mon.last_run.clear()
    mon._tick(now)

def started(mon, *chats, name="情报"):
    """建一个组、开着，但不让后台线程插手（下面手动 tick）。"""
    g = mon.save_group({"name": name, "chats": list(chats), "destinations": ["d1"]})
    mon.set_running(g["id"], True)
    mon.request_stop(remember=False)
    if mon.worker:
        mon.worker.join(5)
    return g

feed()
env = tmpdir()
box = wechat_inbox.Inbox(env / "inbox.db")
rec = RecordingStore()
m = monitor.Monitor(str(STUB), rec, env / "monitor-state.json", inbox=box, outbox=rec)
g = started(m, "a@chatroom", "b@chatroom")

# ---------- 同一分钟里先后到的消息不能丢（上游那一行的时间只到分钟，会话的时间戳到秒） ----------
add("a@chatroom", at(12, 0, 5), "开始前")
add("b@chatroom", at(12, 0, 0), "整分开始前")  # 开始监控前最后一条正好在整分
tick(m)  # 对齐高水位
add("a@chatroom", at(12, 0, 20), "第二条"); tick(m)
add("a@chatroom", at(12, 0, 40), "第三条"); tick(m)
add("a@chatroom", at(12, 1, 10), "第四条"); tick(m)
check("同一分钟里先后到的都发：12:00:05 开始，12:00:20、12:00:40、12:01:10 各查一次", rec.sent("群A") == ["第二条", "第三条", "第四条"], rec.calls)
add("b@chatroom", at(12, 0, 30), "开始后"); tick(m)
check("开始前最后一条（正好整分）不当新消息发，之后的照发", rec.sent("群B") == ["开始后"], rec.sent("群B"))

# 同一秒：查过之后同一秒里又来一条，会话时间戳没变；等下一条来时补上，已发的不重发
add("a@chatroom", at(12, 1, 30), "同一秒甲"); tick(m)
add("a@chatroom", at(12, 1, 30), "同一秒乙"); tick(m)
add("a@chatroom", at(12, 1, 31), "下一秒"); tick(m)
check("同一秒后到的一条下轮补上，已发的不重发", rec.sent("群A")[3:] == ["同一秒甲", "同一秒乙", "下一秒"], rec.sent("群A"))
tick(m)
check("没有新消息不再投递", rec.sent("群A")[3:] == ["同一秒甲", "同一秒乙", "下一秒"], rec.sent("群A"))

# 同一个人同一分钟发两条一模一样的（连发两张图）：那一行文字一样，也是两条
add("a@chatroom", at(12, 2, 0), "[图片]"); tick(m)
add("a@chatroom", at(12, 2, 20), "[图片]"); tick(m)
check("同一分钟同一个人两条一样的文字，两条都发", rec.sent("群A")[6:] == ["[图片]", "[图片]"], rec.sent("群A"))
ids = {x["id"] for x in box.list(None, "all", None, 200)["items"]}
check("收件箱里也一条不少，开始前的不进", ids == {"a@chatroom:%d" % n for n in range(2, 10)} | {"b@chatroom:2"}, sorted(ids))
check("查历史带到秒的起始时间", any(a[:2] == ["history", "a@chatroom"] and len(a[a.index("--start-time") + 1]) == 19
                                for a in map(json.loads, ARGV.read_text(encoding="utf-8").splitlines())), None)
asked = [a[1] for a in map(json.loads, ARGV.read_text(encoding="utf-8").splitlines()) if a[0] == "history"]
check("问上游一律用会话的 username，不用会话名", asked and all(c in NAMES for c in asked), sorted(set(asked)))

# 旧版存下的高水位（hashes 是那一行文字的哈希）：升级后不把边界上已发过的那条再发一遍
m.marks[g["id"] + "/a@chatroom"] = {"ts": int(at(12, 2, 20).timestamp()), "hashes": [monitor._hash(HIST["a@chatroom"][-1]["_line"])]}
add("a@chatroom", at(12, 3, 0), "升级后"); tick(m)
check("升级前的高水位照样有效：边界上发过的不重发", rec.sent("群A")[8:] == ["升级后"], rec.sent("群A"))
# 旧版存下的、加进组后还没查过的会话（hashes 是空的、没有 floor）：开始前最后一条不当新消息发
m.marks[g["id"] + "/b@chatroom"] = {"ts": int(at(12, 0, 30).timestamp()), "hashes": []}
add("b@chatroom", at(12, 6, 0), "升级后第一条"); tick(m)
check("旧版没查过的会话：开始前最后一条不发，之后的照发", rec.sent("群B") == ["开始后", "升级后第一条"], rec.sent("群B"))
# 新版的高水位：会话时间戳先挪了、那条消息还没读到（没有新消息也把高水位挪过去），这一秒的那条之后读到了照发
SESSION["b@chatroom"] = int(at(12, 7, 0).timestamp())
feed(); tick(m)
add("b@chatroom", at(12, 7, 0), "晚到的"); add("b@chatroom", at(12, 7, 5), "再下一条"); tick(m)
check("高水位先挪到这一秒、那条后读到：照发", rec.sent("群B")[2:] == ["晚到的", "再下一条"], rec.sent("群B"))

# 没接发件流（outbox=None）：只进收件箱、存 JSON，不往目的地发（旧的直接投递删掉了），游标照常前进
rec_none = RecordingStore()
mnone = monitor.Monitor(str(STUB), rec_none, tmpdir() / "monitor-state.json")
gn = started(mnone, "a@chatroom", name="没发件流")
tick(mnone)
add("a@chatroom", at(12, 8, 0), "没发件流也收"); tick(mnone)
check("没接发件流：不直接投递、不入队，游标照常前进", rec_none.direct == [] and rec_none.calls == []
      and mnone.marks[gn["id"] + "/a@chatroom"]["ts"] == int(at(12, 8, 0).timestamp()), (rec_none.direct, mnone.marks))
check("旧的直接投递分支删掉了", not hasattr(monitor.Monitor, "_deliver_direct"), None)

# ---------- 活动、开始时间、最后一次查询的时间：给人看的，台北时间 ----------
saved_tz = os.environ.get("TZ")
os.environ["TZ"] = "America/Chicago"; time.tzset()
try:
    shown = monitor.pipeline_now()
    want = datetime.now(wr.TAIPEI).strftime("%H:%M:%S")
finally:
    if saved_tz is None:
        os.environ.pop("TZ")
    else:
        os.environ["TZ"] = saved_tz
    time.tzset()
check("pipeline_now（活动时间等）是台北时间，不跟这台 Mac 的时区", shown[:5] == want[:5], (shown, want))

# ---------- 两次查询之间来很多条：一条不丢 ----------
rec2 = RecordingStore()
m2 = monitor.Monitor(str(STUB), rec2, tmpdir() / "monitor-state.json", outbox=rec2)
started(m2, "c@chatroom")
add("c@chatroom", at(11, 0, 0), "开始前"); tick(m2)
for i in range(300):
    HIST["c@chatroom"].append(msg("c@chatroom", i + 2, datetime.fromtimestamp(at(12, 10, 0).timestamp() + i), "第%d条" % i))
feed(); tick(m2)
check("两次查询之间来了 300 条：全发，按时间先后", rec2.sent("群C") == ["第%d条" % i for i in range(300)], len(rec2.sent("群C")))
# 超过一轮最多取的条数：活动里记一条，说明更早的可能没取到
saved_limit = wechat_sources.DRAIN_LIMIT
wechat_sources.DRAIN_LIMIT = 50
started(m2, "d@chatroom", name="很多")
add("d@chatroom", at(11, 0, 0), "开始前"); tick(m2)
for i in range(60):
    HIST["d@chatroom"].append(msg("d@chatroom", i + 2, datetime.fromtimestamp(at(12, 20, 0).timestamp() + i), "第%d条" % i))
feed(); tick(m2)
wechat_sources.DRAIN_LIMIT = saved_limit
full = [a for a in m2.activity if a["chat"] == "群D" and a["kind"] == "error"]
check("一轮取满了：活动里记一条（带条数）", len(full) == 1 and "50" in full[0]["detail"], m2.activity[-3:])

# 积压太多（Mac 睡了几天）一次取不完、超时：下一轮少取一些，不能每轮同样超时、永远卡在这
saved_timeout = wechat_sources.DRAIN_TIMEOUT
wechat_sources.DRAIN_TIMEOUT = 1
rec4 = RecordingStore()
m4 = monitor.Monitor(str(STUB), rec4, tmpdir() / "monitor-state.json", outbox=rec4)
g4 = started(m4, "e@chatroom", name="积压")
add("e@chatroom", at(10, 0, 0), "开始前"); tick(m4)
for i in range(300):
    HIST["e@chatroom"].append(msg("e@chatroom", i + 2, datetime.fromtimestamp(at(12, 30, 0).timestamp() + i), "积压%d" % i))
SLOW["slow_over"] = 60
feed()
t0 = time.time()
for _ in range(4):
    tick(m4)
spent = time.time() - t0
check("超时后下一轮少取：几轮之内取到最新的那些，发出去", rec4.sent("群E") == ["积压%d" % i for i in range(250, 300)], (len(rec4.sent("群E")), spent))
check("每次超时都按 DRAIN_TIMEOUT 掐断（不是等 60 秒）", spent < 10, spent)
skipped = [a["detail"] for a in m4.activity if a["kind"] == "error" and "跳过" in a["detail"]]
check("活动里说明积压里更早的跳过了", len(skipped) == 1 and "50" in skipped[0], [a["detail"] for a in m4.activity])
add("e@chatroom", at(12, 40, 0), "追上之后"); tick(m4)
check("追上之后照常（又按默认条数取）", rec4.sent("群E")[-1:] == ["追上之后"] and "limit" not in m4.marks[g4["id"] + "/e@chatroom"],
      m4.marks[g4["id"] + "/e@chatroom"].get("limit"))
SLOW.clear(); feed()
wechat_sources.DRAIN_TIMEOUT = saved_timeout

# ---------- 改了组：新加的会话下一轮（≤5 秒）就对齐，不等这个组的间隔 ----------
m3 = monitor.Monitor(str(STUB), RecordingStore(), tmpdir() / "monitor-state.json")
g3 = started(m3, "a@chatroom")
g3 = m3.save_group({**g3, "poll_sec": 1800})
tick(m3, 5000)
g3 = m3.save_group({**g3, "chats": ["a@chatroom", "e@chatroom"]})
check("改组后下一轮就查（不用等 30 分钟）", m3.due(g3, 5005), m3.last_run)
m3._tick(5005)
check("新加的会话下一轮就对齐了高水位", g3["id"] + "/e@chatroom" in m3.marks, list(m3.marks))

# ---------- 被监控的会话不一定在最近 50 个会话里：监控取全部会话 ----------
OTHERS[:] = [{"chat": "别的%d" % i, "username": "x%d@chatroom" % i, "is_group": True, "timestamp": int(at(13, 0, i).timestamp())}
             for i in range(50)]
feed()
rec5 = RecordingStore()
m5 = monitor.Monitor(str(STUB), rec5, tmpdir() / "monitor-state.json", outbox=rec5)
g5 = started(m5, "d@chatroom", "z@chatroom", name="不常说话")
tick(m5, at(13, 30, 0).timestamp())
d_last = HIST["d@chatroom"][-1]["timestamp"]
check("排在 50 个以外的会话：这一轮就按它自己的最后一条建游标（那一条和更早的算历史）",
      m5.marks.get(g5["id"] + "/d@chatroom") == {"ts": d_last, "hashes": [], "floor": d_last}, m5.marks)
check("会话列表里根本没有的（隐藏了、或排在全部会话的上限以外）：从这一秒开始",
      m5.marks.get(g5["id"] + "/z@chatroom") == {"ts": int(at(13, 30, 0).timestamp()), "hashes": [], "floor": int(at(13, 30, 0).timestamp())},
      m5.marks)
add("d@chatroom", at(13, 31, 0), "加进组后第一条"); tick(m5, at(13, 31, 5).timestamp())
check("……之后来的第一条照发，加进组前的不发", rec5.sent("群D") == ["加进组后第一条"], rec5.sent("群D"))
# 已经有游标的会话：来了一条，下一轮之前又有 50 个别的会话更新、把它挤出最近 50 个（组间隔长、Mac 睡醒时常见）。
# 每日核查只补游标之前的，这一条要是这一轮不查，它不再说话就永远不发
add("d@chatroom", at(13, 40, 0), "被挤出去之前来的")
OTHERS[:] = [{"chat": "别的%d" % i, "username": "x%d@chatroom" % i, "is_group": True, "timestamp": int(at(13, 41, i).timestamp())}
             for i in range(50)]
feed(); tick(m5, at(13, 45, 0).timestamp())
check("已有游标、被 50 个更新的会话挤出最近 50 个：这一轮照样查到、照发", rec5.sent("群D") == ["加进组后第一条", "被挤出去之前来的"], rec5.sent("群D"))
last_sessions = [a for a in map(json.loads, ARGV.read_text(encoding="utf-8").splitlines()) if a[0] == "sessions"][-1]
check("……监控问上游要全部会话，不只最近 50 个", last_sessions[:3] == ["sessions", "--limit", str(wechat_sources.SESSIONS_ALL)], last_sessions)
OTHERS.clear(); feed()

# ---------- 微信新建了消息库、还没有它的密钥：整轮不查、游标不动，提醒重新提取密钥；提取后从原来的游标接着取 ----------
wx_cfg = HOME / ".wechat-cli" / "config.json"
wx_db = tmpdir() / "acct" / "db_storage"
(wx_db / "message").mkdir(parents=True)
(wx_db / "message" / "message_0.db").write_bytes(b"")
wx_keys = wx_cfg.parent / "all_keys.json"
wx_cfg.parent.mkdir(exist_ok=True)
wx_keys.write_text(json.dumps({"message/message_0.db": {}}), encoding="utf-8")
wx_cfg.write_text(json.dumps({"db_dir": str(wx_db), "keys_file": str(wx_keys)}), encoding="utf-8")
try:
    rec7 = RecordingStore()
    m7 = monitor.Monitor(str(STUB), rec7, tmpdir() / "monitor-state.json", outbox=rec7)
    g7 = started(m7, "c@chatroom", name="新库")
    tick(m7, at(13, 50, 0).timestamp())
    c_mark = dict(m7.marks[g7["id"] + "/c@chatroom"])
    (wx_db / "message" / "message_1.db").write_bytes(b"")  # 微信写满了 message_0，新建 message_1：密钥里还没有它
    add("c@chatroom", at(13, 51, 0), "新库里的第一条"); tick(m7, at(13, 51, 5).timestamp())
    errs = [a["detail"] for a in m7.activity if a["kind"] == "error"]
    check("有消息库没有密钥：这一轮不发、游标不动", rec7.sent("群C") == [] and m7.marks.get(g7["id"] + "/c@chatroom") == c_mark,
          (rec7.sent("群C"), m7.marks.get(g7["id"] + "/c@chatroom"), c_mark))
    check("……活动里说清楚、叫人重新提取密钥", len(errs) == 1 and "密钥" in errs[0] and "重新提取" in errs[0], errs)
    tick(m7, at(13, 52, 0).timestamp())
    check("……下一轮还是停着，同一个错不重复记", rec7.sent("群C") == [] and len([a for a in m7.activity if a["kind"] == "error"]) == 1,
          [a["detail"] for a in m7.activity if a["kind"] == "error"])
    wx_keys.write_text(json.dumps({"message/message_0.db": {}, "message/message_1.db": {}}), encoding="utf-8")
    tick(m7, at(13, 53, 0).timestamp())
    check("……补提密钥后从原来的游标接着取，那一条照发", rec7.sent("群C") == ["新库里的第一条"], rec7.sent("群C"))
finally:
    wx_cfg.unlink(); wx_keys.unlink()

# ---------- 存 JSONL：文件夹 700、文件 600，写过的组文件夹带标记 ----------
pic, src = b"\x89PNG-fake", tmpdir() / "clip.mp4"
src.write_bytes(b"video")
wr.media_content = lambda ref, cli: (pic, ".jpg") if ref["k"] == "img" else (src, ".mp4")
mode = lambda p: stat.S_IMODE(p.stat().st_mode)
root = tmpdir()
gdir = wr.group_dir({"name": "情报"}, root)
day = datetime.fromtimestamp(at(12, 0, 0).timestamp())
media_rec = lambda n, kind, k: {**msg("a@chatroom", n, day, "x"), "type": kind, "media": {"kind": kind, "available": True, "_ref": {"k": k, "p": "t"}}}
wr.Archive(gdir, lambda: "").add([media_rec(1, "image", "img"), media_rec(2, "video", "video"), msg("a@chatroom", 3, day, "hi")])
dname = wr.taipei_day(int(day.timestamp()))  # 按天文件夹按台北的日子（这台机器不一定在 +08:00）
files = sorted(p.name for p in (gdir / dname).iterdir())
check("新建的组文件夹、日期文件夹 700", mode(gdir) == 0o700 and mode(gdir / dname) == 0o700, (oct(mode(gdir)), oct(mode(gdir / dname))))
check("JSONL 和媒体副本 600", mode(gdir / f"{dname}.jsonl") == 0o600 and len(files) == 2 and all(mode(gdir / dname / f) == 0o600 for f in files),
      [(f, oct(mode(gdir / dname / f))) for f in files])
check("写过的组文件夹带 .wechat-monitor 标记", (gdir / ".wechat-monitor").is_file(), sorted(p.name for p in gdir.iterdir()))
wr.Archive(gdir, lambda: "").add([msg("a@chatroom", 4, day, "再来一条")])
check("再写一次：追加，权限不变", len((gdir / f"{dname}.jsonl").read_text(encoding="utf-8").splitlines()) == 4
      and mode(gdir / f"{dname}.jsonl") == 0o600, None)
# 已经在的文件夹（用户自己的同名文件夹：有别的东西的、只有日期命名的照片文件夹、空的、带 .git 的）：
# 往里存几次都不认领（控制台自己写进去的 JSONL 不算凭据），权限不改
users = root / "工作"; (users / "2025-11-02").mkdir(parents=True); (users / "报告.docx").write_text("我的")
photos = root / "旅行"; (photos / "2025-08-01").mkdir(parents=True); (photos / "2025-08-01" / "IMG_0001.jpg").write_text("我的照片")
empty = root / "空"; empty.mkdir()
repo = root / "仓库"; (repo / ".git").mkdir(parents=True); (repo / "2025-01-01").mkdir()
before_mode = mode(users)
for folder in (users, photos, empty, repo):
    for n in (5, 6):
        wr.Archive(folder, lambda: "").add([msg("a@chatroom", n, day, "x")])
check("已经在的文件夹往里存几次都不认领", not any((f / ".wechat-monitor").exists() for f in (users, photos, empty, repo)),
      [sorted(p.name for p in f.iterdir()) for f in (users, photos, empty, repo)])
check("已经在的文件夹权限不改", mode(users) == before_mode, oct(mode(users)))

# ---------- 清理：只动带标记的组文件夹 ----------
def settings_at(folder, **kw):
    path = tmpdir() / "settings.json"
    path.write_text(json.dumps({"archive_dir": str(folder), "channels_dir": str(tmpdir()), "retention_days": 30, **kw}), encoding="utf-8")
    return wechat_settings.Settings(path)
croot = tmpdir()
mine = croot / "情报"; (mine / "2026-10-01").mkdir(parents=True); (mine / "2026-10-01.jsonl").write_text("x")
(mine / "2026-12-12.jsonl").write_text("x"); (mine / "笔记.txt").write_text("x"); (mine / ".wechat-monitor").write_text("")
theirs = croot / "工作"; (theirs / "2025-11-02").mkdir(parents=True); (theirs / "2025-11-02" / "照片.jpg").write_text("我的")
(theirs / "2025-11-02.jsonl").write_text("我的")
cbox = wechat_inbox.Inbox(tmpdir() / "inbox.db")
old_id = "o@chatroom:1"
cbox.add("x", [{"id": old_id, "timestamp": int(datetime(2026, 10, 1, 12).timestamp())}])
mc = monitor.Monitor(str(STUB), rec, tmpdir() / "monitor-state.json", inbox=cbox, settings=settings_at(croot))
mc.save_group({"name": "情报", "chats": ["a@chatroom"]}); mc.save_group({"name": "工作", "chats": ["a@chatroom"]})
NOW = datetime(2026, 12, 13).timestamp()
mc.cleanup(NOW)
check("没有标记的组文件夹（用户自己的）一概不碰", (theirs / "2025-11-02" / "照片.jpg").is_file() and (theirs / "2025-11-02.jsonl").exists(),
      sorted(p.name for p in theirs.iterdir()))
check("带标记的：过期的日期文件、文件夹删掉，没过期的和别的名字留着", not (mine / "2026-10-01").exists() and not (mine / "2026-10-01.jsonl").exists()
      and (mine / "2026-12-12.jsonl").exists() and (mine / "笔记.txt").exists() and (mine / ".wechat-monitor").exists(), sorted(p.name for p in mine.iterdir()))
check("收件箱照常按保留期清", cbox.get(old_id) is None, None)

# 设置文件手改坏了：不删文件（不能拿默认值去删），收件箱的消息也不删，活动里说一声
(mine / "2026-10-02.jsonl").write_text("x")
cbox.add("x", [{"id": old_id, "timestamp": int(datetime(2026, 10, 1, 12).timestamp())}])
for bad in ("{坏的", json.dumps({"archive_dir": str(croot), "retention_days": "7"})):
    mc.settings.path.write_text(bad, encoding="utf-8")
    mc.cleanup(NOW)
check("设置文件读不出来、或有项写坏了：不删文件", (mine / "2026-10-02.jsonl").exists(), sorted(p.name for p in mine.iterdir()))
check("……收件箱里的消息也不删", cbox.get(old_id) is not None, None)
check("……活动里说明这次没清理", sum(1 for a in mc.activity if a["kind"] == "error" and "设置" in a["detail"]) == 2, mc.activity[-3:])
mc.settings.path.write_text(json.dumps({"archive_dir": str(croot), "retention_days": 30}), encoding="utf-8")
mc.cleanup(NOW)
check("设置修好后照常清", not (mine / "2026-10-02.jsonl").exists() and cbox.get(old_id) is None, None)

# ---------- 旧版控制台写的组文件夹：升级后第一次清理时认领一次 ----------
# 旧版只往固定的 ~/Downloads/微信消息/<组名>/ 写（这里指到临时目录），写的 JSONL 第一行是 wechat-message/1 的记录
legacy_root = wr.ARCHIVE_DIR
first = json.dumps({**msg("a@chatroom", 1, datetime(2026, 10, 1, 12), "旧的"), "_line": None}, ensure_ascii=False)
def legacy_folder(name, line=first, extra=()):
    f = legacy_root / name
    (f / "2026-10-01").mkdir(parents=True); (f / "2026-10-01" / "图.jpg").write_text("x"); (f / "2026-10-01.jsonl").write_text(line + "\n")
    for e in extra:
        (f / e).mkdir()
    return f
old_group = legacy_folder("旧组")
not_ours = legacy_folder("不像", line="x")  # 名字像、内容不是记录：不认
dangling_target = tmpdir() / "别处"
linked = legacy_folder("坏标记"); os.symlink(dangling_target, linked / ".wechat-monitor")  # 标记是指向别处的坏链接
pics = legacy_root / "照片"; (pics / "2025-08-01").mkdir(parents=True); (pics / "2025-08-01" / "IMG_0001.jpg").write_text("我的照片")
real = tmpdir() / "真的"; (real / "2025-01-01").mkdir(parents=True)
os.symlink(real, legacy_root / "链接组")
ml = monitor.Monitor(str(STUB), rec, tmpdir() / "monitor-state.json", settings=settings_at(legacy_root))
for name in ("旧组", "不像", "坏标记", "照片", "链接组"):
    ml.save_group({"name": name, "chats": ["a@chatroom"]})
ml.cleanup(NOW)
check("旧版写的（有 wechat-message/1 的 JSONL）升级后第一次清理时认领，过期的照常清", (old_group / ".wechat-monitor").is_file()
      and not (old_group / "2026-10-01.jsonl").exists() and not (old_group / "2026-10-01").exists(), sorted(p.name for p in old_group.iterdir()))
check("JSONL 内容不是记录的不认、不清", not (not_ours / ".wechat-monitor").exists() and (not_ours / "2026-10-01.jsonl").exists(),
      sorted(p.name for p in not_ours.iterdir()))
check("用户的照片文件夹不认、不清", not (pics / ".wechat-monitor").exists() and (pics / "2025-08-01" / "IMG_0001.jpg").is_file(), sorted(p.name for p in pics.iterdir()))
check("标记是坏链接：不顺着链接建文件，也不算标记，不清", not dangling_target.exists() and (linked / "2026-10-01.jsonl").exists(),
      sorted(p.name for p in linked.iterdir()))
check("组文件夹是链接：不往链接指的地方放标记", not (real / ".wechat-monitor").exists() and (real / "2025-01-01").exists(), sorted(p.name for p in real.iterdir()))
# 只认领这一次：之后控制台往用户的同名文件夹里写的 JSONL 也是 wechat-message/1，不能拿来当凭据
wr.Archive(pics, lambda: "").add([msg("a@chatroom", 7, day, "存进照片文件夹")])
later = legacy_folder("后来的组")
ml.save_group({"name": "后来的组", "chats": ["a@chatroom"]})
ml.cleanup(NOW + 1)
check("认领只在升级后第一次清理时做一次：之后照片文件夹里有了控制台的 JSONL 也不认", not (pics / ".wechat-monitor").exists()
      and (pics / "2025-08-01" / "IMG_0001.jpg").is_file() and not (later / ".wechat-monitor").exists() and (later / "2026-10-01.jsonl").exists(),
      (sorted(p.name for p in pics.iterdir()), sorted(p.name for p in later.iterdir())))
# 控制台自己建的组文件夹建的时候就带标记，以后照常清
fresh_dir = wr.group_dir({"name": "新组"}, legacy_root)
wr.Archive(fresh_dir, lambda: "").add([msg("a@chatroom", 8, day, "x")])
(fresh_dir / "2026-10-01.jsonl").write_text("x")
ml.save_group({"name": "新组", "chats": ["a@chatroom"]})
ml.cleanup(NOW + 2)
check("控制台自己建的组文件夹照常清", (fresh_dir / ".wechat-monitor").is_file() and not (fresh_dir / "2026-10-01.jsonl").exists(),
      sorted(p.name for p in fresh_dir.iterdir()))
# 状态文件坏了：认领做完也不把「已认领」写进去——那会拿一个空组列表的新文件盖掉坏文件，组设置就没法手修了
bad_state = tmpdir() / "monitor-state.json"; bad_state.write_text("{坏了", encoding="utf-8")
monitor.Monitor(str(STUB), rec, bad_state, settings=settings_at(legacy_root)).cleanup(NOW)
check("状态文件读不出来时认领不覆盖它", bad_state.read_text(encoding="utf-8") == "{坏了", bad_state.read_text(encoding="utf-8")[:40])
check("make_group_dir：不在就建（带标记）、已经在的不动", hasattr(wr, "make_group_dir") and wr.make_group_dir(legacy_root / "按钮建的") is True
      and (legacy_root / "按钮建的" / ".wechat-monitor").is_file() and wr.make_group_dir(pics) is False and not (pics / ".wechat-monitor").exists())

# ---------- 两次清理不重叠：清理一开始就记 last_cleanup；正在清时再来一次直接返回 ----------
gate, entered, purged = threading.Event(), threading.Event(), []
class SlowInbox:
    def purge(self, days, now):
        purged.append(now)
        entered.set()
        gate.wait(10)
        return 0
ms = monitor.Monitor(str(STUB), rec, tmpdir() / "monitor-state.json", inbox=SlowInbox(), settings=settings_at(tmpdir()))
first = threading.Thread(target=ms.cleanup, args=(NOW,))
first.start()
entered.wait(5)
check("清理一开始就记下 last_cleanup", ms.last_cleanup == NOW, ms.last_cleanup)
ms.cleanup(NOW + 1)
ms._step(NOW + 2 * monitor.CLEANUP_SEC)  # 线程醒来时也不再起一次
gate.set(); first.join(5)
check("正在清的时候再来一次（控制台启动时、线程醒来时）直接返回，不重叠", purged == [NOW], purged)
ms.cleanup(NOW + 3 * monitor.CLEANUP_SEC)
check("清完之后下一次照常", purged == [NOW, NOW + 3 * monitor.CLEANUP_SEC], purged)

# ---------- 接发件流：放进每个目的地的发件流就算完，入队后游标才前进；目的地坏了不挡监控 ----------
SRC = wechat_sources.WeChatSource(str(STUB), source_id="wechat-test")

class Dests:
    """目的地表：get 按 id 给配置，删掉的抛 DestinationError；推送一律失败、一调就记下（接了发件流的监控不该调）。"""
    def __init__(self, *ids):
        self.rows = {i: {"id": i, "name": "目的地" + i, "type": "webhook", "content": "records"} for i in ids}
        self.pushed = []
    def public(self):
        return [{"id": i, "name": d["name"]} for i, d in self.rows.items()]
    def get(self, i):
        if i not in self.rows:
            raise DestinationError("没有这个目的地")
        return self.rows[i]
    def deliver_to(self, ids, session, messages, cli):
        self.pushed.append(("deliver_to", list(ids)))
        return [{"id": i, "name": i, "ok": False, "detail": "连接失败"} for i in ids]
    def push(self, dest, body):
        self.pushed.append(("push", dest["id"]))
        raise PushError("连接失败", False)

class SpyOutbox(Outbox):
    """真的发件流；记下每次 enqueue 和那时这个会话的游标（内存里的、落盘的）；fail 里的目的地 enqueue 抛 sqlite3.OperationalError。"""
    def __init__(self, path):
        super().__init__(path)
        self.calls, self.fail, self.watch = [], set(), None
    def enqueue(self, dest, group, records, kind, source_id, now):
        mon, key = self.watch
        self.calls.append({"dest": dest["id"], "ids": [r["id"] for r in records], "kind": kind, "source_id": source_id,
                           "cursor": mon.marks[key]["ts"], "saved": json.loads(mon._marks_path().read_text(encoding="utf-8"))[key]["ts"]})
        if dest["id"] in self.fail:
            raise sqlite3.OperationalError("database is locked")
        return super().enqueue(dest, group, records, kind, source_id, now)

oenv = tmpdir()
obox, odests, oin = SpyOutbox(oenv / "outbox.db"), Dests("q1", "q2"), wechat_inbox.Inbox(oenv / "inbox.db")
mo = monitor.Monitor(str(STUB), odests, oenv / "monitor-state.json", inbox=oin, outbox=obox, source=SRC)
go = mo.save_group({"name": "发件流", "chats": ["a@chatroom"], "destinations": ["q1", "q2"]})
check("新组带上当前来源的 source_id", go.get("source_id") == "wechat-test", go)
mo.set_running(go["id"], True)
mo.request_stop(remember=False)
if mo.worker:
    mo.worker.join(5)
okey = go["id"] + "/a@chatroom"
obox.watch = (mo, okey)
saved_ts = lambda: json.loads(mo._marks_path().read_text(encoding="utf-8"))[okey]["ts"]
states = lambda i: sorted((d["id"], d["state"]) for d in next(x for x in oin.list(go["id"], "all", None, 50)["items"] if x["id"] == i)["deliveries"])
tick(mo)  # 对齐高水位
start_ts = mo.marks[okey]["ts"]
add("a@chatroom", at(13, 0, 0), "入队一"); add("a@chatroom", at(13, 0, 5), "入队二")
new_ids = [r["id"] for r in HIST["a@chatroom"][-2:]]
tick(mo)
check("取到新消息：每个目的地 enqueue 一次，kind=live，带来源 id", [(c["dest"], c["ids"], c["kind"], c["source_id"]) for c in obox.calls]
      == [("q1", new_ids, "live", "wechat-test"), ("q2", new_ids, "live", "wechat-test")], obox.calls)
check("游标入队后才前进：入队时内存里、落盘的都还是旧的，入队完挪到最新那条并落盘",
      all(c["cursor"] == start_ts and c["saved"] == start_ts for c in obox.calls)
      and mo.marks[okey]["ts"] == saved_ts() == int(at(13, 0, 5).timestamp()), (start_ts, obox.calls, mo.marks[okey]))
check("发件流里每个目的地一批", obox.status("q1")["queued"] == 1 and obox.status("q2")["queued"] == 1, (obox.status("q1"), obox.status("q2")))
check("收件箱：每个目的地记 state=queued", all(states(i) == [("q1", "queued"), ("q2", "queued")] for i in new_ids), [states(i) for i in new_ids])
check("活动：N 条 → 目的地：已排进发件流", [a["detail"] for a in mo.activity if a["group"] == go["id"]][-2:]
      == ["2 条 → 目的地q1：已排进发件流", "2 条 → 目的地q2：已排进发件流"], mo.activity[-3:])
check("forwarded 记入队条数", next(g for g in mo.status()["groups"] if g["id"] == go["id"])["forwarded"] == 2, mo.status()["groups"])
run = obox.runs()[0] if obox.runs() else {}
check("每次取增量记一条运行记录：live、来源、会话、条数、耗时、没出错", len(obox.runs()) == 1 and (run["kind"], run["source_id"], run["chat"], run["count"], run["error"])
      == ("live", "wechat-test", "群A", 2, "") and run["ms"] >= 0, obox.runs())
check("监控不调推送", odests.pushed == [], odests.pushed)

# 目的地一直推不出去：批次在发件流里退避，监控照样前进、照样入队
wechat_sender.Sender(obox, odests).step(time.time())
check("目的地推不出去：批次在发件流里等着重试", odests.pushed == [("push", "q1"), ("push", "q2")] and obox.status("q1")["queued"] == 1, odests.pushed)
add("a@chatroom", at(13, 0, 30), "目的地坏着"); tick(mo)
check("目的地一直失败不挡监控：游标照样前进、照样入队，监控不调推送", mo.marks[okey]["ts"] == int(at(13, 0, 30).timestamp())
      and obox.status("q1")["queued"] == 2 and obox.status("q2")["queued"] == 2 and len(odests.pushed) == 2, (mo.marks[okey], odests.pushed))

# 发件流写不进去：游标不动，下一轮同一批又来，每个目的地只入队一次
obox.calls.clear(); obox.fail = {"q1"}
add("a@chatroom", at(13, 1, 0), "写不进去"); fail_id = HIST["a@chatroom"][-1]["id"]
cur, s0 = mo.marks[okey]["ts"], oin.events_after(None)["seq"]
mo.marks[okey]["limit"] = 500  # 上一轮超时、这一轮少取
tick(mo)
check("发件流写不进去：少取的条数（limit）留着，下一轮还少取（不在 5000 和 500 之间来回）", mo.marks[okey].get("limit") == 500, mo.marks[okey])
check("发件流写不进去：游标不动（内存里、落盘的都不动）", mo.marks[okey]["ts"] == cur and saved_ts() == cur, (cur, mo.marks[okey]))
check("……别的目的地照样入队，收件箱只记入了队的", obox.status("q2")["queued"] == 3 and states(fail_id) == [("q2", "queued")], states(fail_id))
errs = [a["detail"] for a in mo.activity if a["group"] == go["id"] and a["kind"] == "error"]
events = oin.events_after(s0)["events"]
check("……活动里记一条，error 事件记一条（带组名）", len(errs) == 1 and "发件流" in errs[0] and [e["kind"] for e in events] == ["error"]
      and "发件流" in events[0]["text"] and events[0]["text"].startswith("发件流 · "), (errs, events))
check("……运行记录带错误", "发件流" in obox.runs()[0]["error"] and obox.runs()[0]["count"] == 1, obox.runs()[0])
oin.record_delivery([fail_id], go["id"], [{"id": "q2", "name": "目的地q2", "ok": True, "detail": "已发出 1 条", "time": "t", "state": "sent"}])  # 两轮之间发送线程发走了
obox.fail = set()
seen = len(mo.activity)
tick(mo)
check("这回入了队：limit 去掉，下一轮按默认条数取", "limit" not in mo.marks[okey], mo.marks[okey])
check("重试的一轮只给真新入了队的目的地写「已排进发件流」（q2 上一轮就入过了）", [a["detail"] for a in mo.activity[seen:] if "已排进发件流" in a["detail"]]
      == ["1 条 → 目的地q1：已排进发件流"], [a["detail"] for a in mo.activity[seen:]])
items = dict(sqlite3.connect(obox.path).execute("SELECT dest_id, COUNT(*) FROM items WHERE record_id = ? GROUP BY dest_id", (fail_id,)).fetchall())
check("下一轮同一批又来：每个目的地又调了一次，同一条只入队一次", [(c["dest"], c["ids"]) for c in obox.calls] == [("q1", [fail_id]), ("q2", [fail_id])] * 2
      and items == {"q1": 1, "q2": 1} and obox.status("q1")["queued"] == 3 and obox.status("q2")["queued"] == 3, (obox.calls, items))
check("……这回游标前进", mo.marks[okey]["ts"] == saved_ts() == int(at(13, 1, 0).timestamp()), mo.marks[okey])
check("……收件箱：补上入队的那个目的地，已经发走的不改回排队中", states(fail_id) == [("q1", "queued"), ("q2", "sent")], states(fail_id))
check("……写不进去的那一轮不算入队条数", next(g for g in mo.status()["groups"] if g["id"] == go["id"])["forwarded"] == 4, mo.status()["groups"])

# 目的地删了：跳过；全删了算没有目的地，游标照样前进
del odests.rows["q2"]
obox.calls.clear()
add("a@chatroom", at(13, 2, 0), "删了一个"); tick(mo)
check("删掉的目的地跳过", [c["dest"] for c in obox.calls] == ["q1"] and mo.marks[okey]["ts"] == int(at(13, 2, 0).timestamp()), obox.calls)
odests.rows.clear()
add("a@chatroom", at(13, 3, 0), "全删了"); tick(mo)
check("目的地全删了：不入队，游标前进，活动里说没有目的地", [c["dest"] for c in obox.calls] == ["q1"] and mo.marks[okey]["ts"] == int(at(13, 3, 0).timestamp())
      and mo.activity[-1]["detail"].endswith("没有目的地"), mo.activity[-1])

# 组的 source_id：老组读出来补上本机微信的，已有的保留
sdir = tmpdir()
old_group = lambda gid, **kw: {"id": gid, "name": gid, "chats": ["a@chatroom"], "destinations": [], "types": [], "include": [], "exclude": [],
                               "senders": [], "archive": True, "channels": True, "running": False, **kw}
(sdir / "monitor-state.json").write_text(json.dumps({"groups": [old_group("老组"), old_group("别的", source_id="wechat-other")]}), encoding="utf-8")
msrc = monitor.Monitor(str(STUB), Dests(), sdir / "monitor-state.json", source=SRC)
check("老组读出来补上 source_id（本机微信），已有的不动", [g["source_id"] for g in msrc.groups()] == ["wechat-test", "wechat-other"], msrc.groups())
check("改组保留已有的 source_id", msrc.save_group({**msrc.groups()[1], "name": "别的2"})["source_id"] == "wechat-other"
      and [g["source_id"] for g in json.loads((sdir / "monitor-state.json").read_text(encoding="utf-8"))["groups"]] == ["wechat-test", "wechat-other"],
      (sdir / "monitor-state.json").read_text(encoding="utf-8"))

# seed_marks：只给还没有游标的会话设；落盘
bkey = go["id"] + "/b@chatroom"
before = dict(mo.marks[okey])
mo.seed_marks(go["id"], ["a@chatroom", "b@chatroom"], 1234)
check("seed_marks 只补没有游标的：{ts, hashes: [], floor}", mo.marks[okey] == before and mo.marks[bkey] == {"ts": 1234, "hashes": [], "floor": 1234},
      (mo.marks[okey], mo.marks.get(bkey)))
check("……落盘（重新打开还在）", monitor.Monitor(str(STUB), Dests(), oenv / "monitor-state.json", source=SRC).marks.get(bkey) == {"ts": 1234, "hashes": [], "floor": 1234})

# cursor_ts：回填的终点（不含）——这一秒起的消息归监控
mo.marks[go["id"] + "/c@chatroom"] = {"ts": 500, "hashes": []}  # 旧版存的、一条都没发过的：开始那一秒也是 500
mo.marks[go["id"] + "/d@chatroom"] = {"ts": 600, "hashes": ["x"]}  # 旧版存的、发过的：floor 已经挪过去了
check("cursor_ts：没有游标是 None", mo.cursor_ts(go["id"], "e@chatroom") is None and mo.cursor_ts("没有这个组", "a@chatroom") is None)
check("cursor_ts：还停在开始监控那一秒的（floor）是 floor + 1：那一秒和更早的监控不发，归回填",
      mo.cursor_ts(go["id"], "b@chatroom") == 1235 and mo.cursor_ts(go["id"], "c@chatroom") == 501, (mo.cursor_ts(go["id"], "b@chatroom"), mo.cursor_ts(go["id"], "c@chatroom")))
check("cursor_ts：挪过开始那一秒的是高水位本身（高水位那一秒监控还会看，发过的在 hashes 里）",
      mo.cursor_ts(go["id"], "a@chatroom") == int(at(13, 3, 0).timestamp()) and mo.cursor_ts(go["id"], "d@chatroom") == 600, mo.marks[okey])

# move_marks：没在跑的组确认提取历史时，游标挪到开始那一秒；已经在那之后的不动，组删了不动
mo.marks[go["id"] + "/e@chatroom"] = {"ts": 9000, "hashes": ["y"], "floor": None}
mo.move_marks(go["id"], ["b@chatroom", "e@chatroom", "c@chatroom"], 5000)
check("move_marks：还在那一秒之前的（b 1234、c 500）挪到 {ts, hashes: [], floor}，已经过了的（e 9000）不动",
      mo.marks[bkey] == {"ts": 5000, "hashes": [], "floor": 5000} and mo.marks[go["id"] + "/c@chatroom"] == {"ts": 5000, "hashes": [], "floor": 5000}
      and mo.marks[go["id"] + "/e@chatroom"] == {"ts": 9000, "hashes": ["y"], "floor": None}, mo.marks)
check("……落盘", monitor.Monitor(str(STUB), Dests(), oenv / "monitor-state.json", source=SRC).marks.get(bkey) == {"ts": 5000, "hashes": [], "floor": 5000})
mo.move_marks("没有这个组", ["a@chatroom"], 5000)
check("……组不在了不动（不留下删掉的组的游标）", not any(k.startswith("没有这个组/") for k in mo.marks), list(mo.marks))

# paused_at：用户手动暂停（组页暂停、全部暂停）记时间；提取历史自己暂停、退出时停线程不算
check("paused_at：没暂停过是 None", mo.paused_at(go["id"]) is None, mo.paused_at(go["id"]))
mo.set_running(go["id"], True); mo.set_running(go["id"], False, user=False)
check("……user=False（提取历史自己暂停）不记", mo.paused_at(go["id"]) is None, mo.paused_at(go["id"]))
t0 = time.time()
mo.set_running(go["id"], False)
check("……组页暂停记下时间，落盘", t0 <= (mo.paused_at(go["id"]) or 0) <= time.time()
      and monitor.Monitor(str(STUB), Dests(), oenv / "monitor-state.json", source=SRC).paused_at(go["id"]) == mo.paused_at(go["id"]), mo.paused_at(go["id"]))
gp = mo.save_group({"name": "全部暂停", "chats": ["b@chatroom"], "destinations": []})
mo.request_stop(remember=False)
check("……控制台退出时停线程不算", mo.paused_at(gp["id"]) is None, mo.paused_at(gp["id"]))
t1 = time.time()
mo.request_stop()
check("……全部暂停给每个组记", all((mo.paused_at(x) or 0) >= t1 for x in (go["id"], gp["id"])), (mo.paused_at(go["id"]), mo.paused_at(gp["id"])))
mo.delete_group(gp["id"])
check("……删组连它一起忘掉", mo.paused_at(gp["id"]) is None and gp["id"] not in json.loads(mo.state_path.read_text(encoding="utf-8")).get("paused", {}), None)

# alert：_error_once 的公开版，同一个 key 10 分钟内只记一次，免打扰照旧
s0 = oin.events_after(None)["seq"]
mo.alert("目的地q1 · 有一批没发出去，已搁置", ("park", "q1"))
mo.alert("目的地q1 · 又一批搁置", ("park", "q1"))
mo.alert("目的地q2 · 有一批没发出去", ("park", "q2"), group_id=go["id"])
ev = oin.events_after(s0)["events"]
check("alert：同一个 key 10 分钟内只记一次 error 事件", [(e["kind"], e["text"], e["group_id"]) for e in ev]
      == [("error", "目的地q1 · 有一批没发出去，已搁置", ""), ("error", "目的地q2 · 有一批没发出去", go["id"])], ev)
mo.error_seen[("park", "q1")] -= monitor.ERROR_EVENT_GAP
mo.alert("目的地q1 · 过了 10 分钟", ("park", "q1"))
check("……过了 10 分钟再记", len(oin.events_after(s0)["events"]) == 3, oin.events_after(s0)["events"])
class QuietAll:
    def get(self): return {"poll_sec": 30}
    def in_quiet(self, now): return True
mo.settings = QuietAll()
mo.alert("免打扰时", ("park", "q3"))
mo.settings = None
check("……免打扰时段照旧标 quiet", oin.events_after(s0)["events"][-1]["quiet"] is True, oin.events_after(s0)["events"][-1])

# ---------- 全部暂停后马上开始：上一个线程还在巡查（_step 里没出来），开始后也得有线程接着查，两个线程不同时查 ----------
mw = monitor.Monitor(str(STUB), Dests(), tmpdir() / "monitor-state.json", source=SRC)
mw.save_group({"name": "暂停又开始", "chats": ["a@chatroom"], "destinations": []})
release, stepped, live = threading.Event(), threading.Event(), {"now": 0, "most": 0}
live_lock = threading.Lock()
def held_step(now=None):  # 第一步卡在 release 上（巡查慢），之后的步直接过
    with live_lock:
        live["now"] += 1
        live["most"] = max(live["most"], live["now"])
    stepped.set()
    release.wait(5)
    with live_lock:
        live["now"] -= 1
mw._step = held_step
saved_tick, monitor.TICK_SEC = monitor.TICK_SEC, 0.01
mw.start()
stepped.wait(5)
old = mw.worker
mw.request_stop()  # 全部暂停：old 还在 _step 里
mw.start()  # 马上又开始
stepped.clear()
check("全部暂停后马上开始：上一个线程还卡在巡查里时，新线程不跟它同时查", not stepped.wait(0.3) and live["most"] == 1, live)
release.set()
old.join(5)
stepped.clear()
check("……上一个线程这一步做完就退出，开始后照样有线程在跑、接着巡查",
      not old.is_alive() and mw.worker is not old and mw.running() and stepped.wait(2),
      (old.is_alive(), mw.worker is old, mw.running()))
check("……前后只有一个线程在巡查", live["most"] == 1, live)
mw.request_stop(remember=False)
mw.worker.join(5)
monitor.TICK_SEC = saved_tick

# ---------- 每日核查：每个台北日子把最近 3 天里增量漏掉的补上（Mac 离线后同步回来的消息带着原来的发送时间，早于游标） ----------
# 整段在美西跑：台北 04:00 是美西前一天的中午，按本机时区判断藏不住
saved_tz = os.environ.get("TZ")
os.environ["TZ"] = "America/Los_Angeles"; time.tzset()
check("核查这段在美西时区跑", time.localtime(1797091200).tm_hour == 8 and time.localtime(1797091200).tm_mday == 12, time.localtime(1797091200))
T = lambda text: int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=wr.TAIPEI).timestamp())  # 台北时间 → Unix 秒
local = lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))  # 传给上游的时间（本机时区）
NAMES.update({"r@chatroom": "群R", "s@chatroom": "群S", "q@chatroom": "群Q"})
HIST.update({u: [] for u in ("r@chatroom", "s@chatroom", "q@chatroom")})
CH_URL = "https://channels.weixin.qq.com/finder/share?id=late"

def put(chat, when, text, links=(), live=True):
    """会话里多一条，发送时间是 when（Unix 秒）。live：会话列表的时间跟着挪（新到的）；False：迟到的，会话时间不动。"""
    HIST[chat].append({**msg(chat, len(HIST[chat]) + 1, datetime.fromtimestamp(when), text), "links": list(links)})
    if live:
        SESSION[chat] = max(SESSION.get(chat, 0), when)
    feed()

class LogOutbox(Outbox):
    """真的发件流；记下每次 enqueue：(目的地, 记录 id, kind)。"""
    def __init__(self, path):
        super().__init__(path)
        self.calls = []
    def enqueue(self, dest, group, records, kind, source_id, now):
        self.calls.append((dest["id"], [r["id"] for r in records], kind))
        return super().enqueue(dest, group, records, kind, source_id, now)

class Jobs:
    """视频号下载队列的替身：记下排进来的链接。"""
    def __init__(self):
        self.urls = []
    def add(self, text):
        self.urls += text.splitlines()
        return len(text.splitlines())

renv, RARCH = tmpdir(), tmpdir() / "存档"
rbox, rin, rjobs, rdests = LogOutbox(renv / "outbox.db"), wechat_inbox.Inbox(renv / "inbox.db"), Jobs(), Dests("r1", "r2")
rmon = lambda: monitor.Monitor(str(STUB), rdests, renv / "monitor-state.json", archive_for=lambda g: wr.Archive(wr.group_dir(g, RARCH), lambda: str(STUB)),
                               channels=rjobs, inbox=rin, outbox=rbox, source=SRC)
mr = rmon()
gr = mr.save_group({"name": "情报R", "chats": ["x@chatroom", "s@chatroom", "r@chatroom"], "destinations": ["r1", "r2"], "exclude": ["广告"],
                    "notify": True})
mr.set_running(gr["id"], True)
mr.request_stop(remember=False)
if mr.worker:
    mr.worker.join(5)
R = lambda n, chat="r@chatroom": f"{chat}:{n}"
in_box = lambda gid=gr["id"]: {x["id"]: x for x in rin.list(gid, "all", None, 500)["items"]}
recon_runs = lambda: [r for r in rbox.runs(500) if r["kind"] == "reconcile"]
argv = lambda: [a for a in map(json.loads, ARGV.read_text(encoding="utf-8").splitlines()) if a[0] == "history"]
ended = lambda: [a for a in argv() if "--end-time" in a]  # 只有核查带终点（增量不带）
opt = lambda a, k: a[a.index(k) + 1]
last_rec = lambda gid=gr["id"]: json.loads((renv / "monitor-state.json").read_text(encoding="utf-8")).get("last_reconcile", {}).get(gid)
acts = lambda mon=mr, gid=gr["id"]: [a for a in mon.activity if a["group"] == gid]
msg_events = lambda seq: [(e["text"], e["group_id"]) for e in rin.events_after(seq)["events"] if e["kind"] == "message"]
items = lambda dest: {r[0] for r in sqlite3.connect(rbox.path).execute("SELECT record_id FROM items WHERE dest_id = ?", (dest,))}
def due(mon, group, when):
    fn = getattr(mon, "_reconcile_due", None)
    return fn(group, when) if fn else "没有 _reconcile_due"
def reconcile(mon, group, when):
    fn = getattr(mon, "reconcile", None)
    return fn(group, when) if fn else "没有 reconcile"
def jsonl_ids():
    folder = wr.group_dir({"name": "情报R"}, RARCH)
    return {f.stem: [json.loads(line)["id"] for line in f.read_text(encoding="utf-8").splitlines()] for f in sorted(folder.glob("*.jsonl"))}

# 开始监控：r 有 12-12 的和开始那一秒的（都在最近 3 天里），s 有开始那一秒的；x 不在会话列表里，一直没有游标
put("r@chatroom", T("2026-12-12 09:00:00"), "开始前甲")  # r:1
put("r@chatroom", T("2026-12-13 10:00:00"), "开始前乙")  # r:2
put("s@chatroom", T("2026-12-13 10:00:00"), "S开始前")  # s:1
tick(mr, T("2026-12-13 10:00:30"))
check("第一次巡查（过了台北 04:00、从没核查过）顺带核查：刚开始监控的会话没什么可补，开始前的不当漏掉的",
      in_box() == {} and recon_runs() == [] and ended() == [] and last_rec() == T("2026-12-13 10:00:30"), (list(in_box()), recon_runs(), last_rec()))
check("……活动：核查：没有漏掉的", [a["detail"] for a in acts()][-1:] == ["核查：没有漏掉的"], acts()[-2:])
put("r@chatroom", T("2026-12-13 10:45:00"), "直播一")  # r:3
put("r@chatroom", T("2026-12-13 11:00:00"), "直播二")  # r:4
put("s@chatroom", T("2026-12-13 11:00:00"), "S直播")  # s:2
tick(mr, T("2026-12-13 11:00:30"))
check("增量照常收", set(in_box()) == {R(3), R(4), R(2, "s@chatroom")}, list(in_box()))
put("r@chatroom", T("2026-12-13 10:30:00"), "迟到的", links=[{"kind": "channels", "url": CH_URL}], live=False)  # r:5
put("r@chatroom", T("2026-12-13 10:40:00"), "广告迟到", live=False)  # r:6
put("r@chatroom", T("2026-12-13 12:00:00"), "直播三")  # r:7
tick(mr, T("2026-12-13 12:00:30"))
check("迟到的（发送时间早于游标）增量不收", R(7) in in_box() and R(5) not in in_box(), list(in_box()))
tick(mr, T("2026-12-13 23:00:00"))
tick(mr, T("2026-12-14 03:59:59"))
check("同一台北日子不再核查；第二天台北 04:00 之前也不核查", R(5) not in in_box() and recon_runs() == [] and ended() == [], (recon_runs(), ended()))

# 台北 04:00 之后的第一次巡查：核查。s 读不出来（只核查时），x 没有游标
SLOW["fail_end"] = ["s@chatroom"]; feed()
s0, n_end = rin.events_after(None)["seq"], len(ended())
rbox.calls.clear()
tick(mr, T("2026-12-14 04:00:00"))
box_now = in_box()
check("台北 04:00 之后第一次巡查就核查：迟到的进收件箱、未读", R(5) in box_now and box_now[R(5)]["read"] is False, list(box_now))
check("……开始监控前的（12-12 那条、开始那一秒那条）不当漏掉的补", R(1) not in box_now and R(2) not in box_now, list(box_now))
check("……被组过滤掉的不补", R(6) not in box_now and all(R(6) not in ids for _, ids, _ in rbox.calls), rbox.calls)
check("……只给漏掉的入队（收件箱里已有的不重复处理），每个目的地一次，kind=live",
      rbox.calls == [("r1", [R(5)], "live"), ("r2", [R(5)], "live")], rbox.calls)
check("……收件箱：每个目的地记 state=queued", R(5) in box_now and sorted((d["id"], d["state"]) for d in box_now[R(5)]["deliveries"])
      == [("r1", "queued"), ("r2", "queued")], box_now.get(R(5)))
days = jsonl_ids()
check("……存 JSON：迟到的按台北的日子写进去（设备在美西），已经存过的不重复写", sorted(days.get("2026-12-13", []))
      == sorted([R(3), R(4), R(2, "s@chatroom"), R(7), R(5)]) and list(days) == ["2026-12-13"], days)
check("……视频号分享链接排进下载", rjobs.urls == [CH_URL], rjobs.urls)
check("……组开了提醒：只发一条汇总事件，不逐条提醒", msg_events(s0) == [("情报R · 核查补收到 1 条漏掉的消息", gr["id"])], rin.events_after(s0)["events"])
asked = ended()[n_end:]
r_call = [a for a in asked if a[1] == "r@chatroom"]
check("……范围：[开始监控那一秒之后（比 3 天前的 0 点晚）, 游标)，传给上游按本机时区", len(r_call) == 1
      and (opt(r_call[0], "--start-time"), opt(r_call[0], "--end-time")) == (local(T("2026-12-13 10:00:01")), local(T("2026-12-13 11:59:59"))), asked)
check("……没有游标的会话跳过：一次都没问上游", not any(a[1] == "x@chatroom" for a in argv()), [a[1] for a in argv()])
runs = {r["chat"]: r for r in recon_runs()}
check("……运行记录：每个会话一条 reconcile（来源、补上的条数），读不出来的带错误", set(runs) == {"群R", "群S"}
      and (runs["群R"]["count"], runs["群R"]["error"], runs["群R"]["source_id"]) == (1, "", "wechat-test")
      and "数据库读不了" in runs["群S"]["error"], recon_runs())
check("……某个会话读不出来：活动里记这个会话的错，别的照做", any(a["chat"] == "群S" and a["kind"] == "error" and "核查" in a["detail"]
      and "数据库读不了" in a["detail"] for a in acts()) and R(5) in box_now, acts()[-4:])
check("……活动：每组一行「核查：补上 N 条漏掉的消息」", [a["detail"] for a in acts() if a["detail"].startswith("核查：补上")] == ["核查：补上 1 条漏掉的消息"],
      [a["detail"] for a in acts()])
check("……这次仍算做过：记下核查时间（落盘）", last_rec() == T("2026-12-14 04:00:00"), last_rec())
n_runs = len(recon_runs())
tick(mr, T("2026-12-14 10:00:00"))
check("同一台北日子不做第二次", len(recon_runs()) == n_runs and len(ended()) == n_end + len(asked), (len(recon_runs()), n_runs))

# 后来加的目的地：不会因为核查收到过去 3 天的旧消息，只收之后漏掉的；组没开提醒：补到了也不发事件
SLOW.pop("fail_end"); feed()
rdests.rows["r3"] = {"id": "r3", "name": "目的地r3", "type": "webhook", "content": "records"}
gr = mr.save_group({**gr, "destinations": ["r1", "r2", "r3"], "notify": False})
put("r@chatroom", T("2026-12-14 11:00:00"), "直播四")  # r:8
tick(mr, T("2026-12-14 11:00:30"))
put("r@chatroom", T("2026-12-14 10:00:00"), "又迟到", live=False)  # r:9
s1 = rin.events_after(None)["seq"]
rbox.calls.clear()
tick(mr, T("2026-12-15 04:00:00"))
check("后来加的目的地只收到加之后的（增量的、核查补的），不补推过去 3 天的旧消息", items("r3") == {R(8), R(9)}
      and rbox.calls == [("r1", [R(9)], "live"), ("r2", [R(9)], "live"), ("r3", [R(9)], "live")], (items("r3"), rbox.calls))
check("组没开提醒：补到了也不发事件", msg_events(s1) == [] and R(9) in in_box(), rin.events_after(s1)["events"])
gr = mr.save_group({**gr, "notify": True})
s2, n_end = rin.events_after(None)["seq"], len(ended())
tick(mr, T("2026-12-16 04:00:00"))
check("补到 0 条：不发事件，活动：核查：没有漏掉的", msg_events(s2) == [] and [a["detail"] for a in acts()][-1:] == ["核查：没有漏掉的"],
      (rin.events_after(s2)["events"], acts()[-2:]))
r_call = [a for a in ended()[n_end:] if a[1] == "r@chatroom"]
check("……范围起点是台北「今天」往前 2 天的 0 点（开始监控更早的会话）；游标早于起点的会话（s）不问", len(r_call) == 1
      and opt(r_call[0], "--start-time") == local(T("2026-12-14 00:00:00")) and not any(a[1] == "s@chatroom" for a in ended()[n_end:]), ended()[n_end:])

# 控制台重启：上次核查的时间读回来；刚起来时离上次核查超过 24 小时的，台北 04:00 之前也做
check("同一个进程里、台北 04:00 之前：离上次核查超过 24 小时也不做", due(mr, gr, T("2026-12-18 02:00:00")) is False, due(mr, gr, T("2026-12-18 02:00:00")))
mb = rmon()
check("重启后上次核查的时间读得回来：同一台北日子不再做", due(mb, gr, T("2026-12-16 10:00:00")) is False, due(mb, gr, T("2026-12-16 10:00:00")))
check("控制台刚起来、离上次不到 24 小时：台北 04:00 之前不做", due(mb, gr, T("2026-12-17 03:00:00")) is False, due(mb, gr, T("2026-12-17 03:00:00")))
check("控制台刚起来、离上次超过 24 小时：台北 04:00 之前也做", due(mb, gr, T("2026-12-18 02:00:00")) is True, due(mb, gr, T("2026-12-18 02:00:00")))
tick(mb, T("2026-12-18 02:00:00"))
check("……这一轮就核查，记下时间", last_rec() == T("2026-12-18 02:00:00") and [a["detail"] for a in acts(mb)][-1:] == ["核查：没有漏掉的"], (last_rec(), acts(mb)))
check("……同一台北日子 04:00 之后不再做", due(mb, gr, T("2026-12-18 04:00:01")) is False, due(mb, gr, T("2026-12-18 04:00:01")))
check("……再重启也一样", due(rmon(), gr, T("2026-12-18 10:00:00")) is False, None)

# 暂停的组不做
mr.set_running(gr["id"], False)
paused_g = next(g for g in mr.groups() if g["id"] == gr["id"])
check("暂停的组不核查", due(mr, paused_g, T("2026-12-19 04:00:00")) is False, due(mr, paused_g, T("2026-12-19 04:00:00")))
tick(mr, T("2026-12-19 04:00:00"))
check("……巡查时也不做", last_rec() == T("2026-12-18 02:00:00"), last_rec())

# 升级前存的游标（挪过开始那一秒、不知道从哪一秒开始监控的）：第一次核查不补，从当时的高水位记起，之后漏掉的照补
gq = mr.save_group({"name": "旧游标", "chats": ["q@chatroom"], "destinations": ["r1"]})
put("q@chatroom", T("2026-12-19 09:00:00"), "升级前的", live=False)  # q:1
mr.marks[gq["id"] + "/q@chatroom"] = {"ts": T("2026-12-19 10:00:00"), "hashes": ["h"], "floor": None}
got = reconcile(mr, gq, T("2026-12-20 04:00:00"))
check("升级前的游标：第一次核查不补它之前的（可能是开始监控前的历史）", got == 0 and in_box(gq["id"]) == {}, (got, list(in_box(gq["id"]))))
mr.marks[gq["id"] + "/q@chatroom"]["ts"] = T("2026-12-20 10:00:00")  # 之后增量挪了游标
put("q@chatroom", T("2026-12-20 09:00:00"), "之后迟到的", live=False)  # q:2
got = reconcile(mr, gq, T("2026-12-21 04:00:00"))
check("……之后漏掉的照补", got == 1 and set(in_box(gq["id"])) == {R(2, "q@chatroom")}, (got, list(in_box(gq["id"]))))
mr.delete_group(gq["id"])
check("删组连上次核查的时间一起忘掉", last_rec(gq["id"]) is None and last_rec() is not None, last_rec(gq["id"]))

if saved_tz is None:
    os.environ.pop("TZ")
else:
    os.environ["TZ"] = saved_tz
time.tzset()

summary()
