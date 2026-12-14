"""监控引擎单测：同一分钟里先后到的消息不丢、两次查询之间来很多条不丢、清理只动控制台标记过的组文件夹、
设置文件坏了不删文件、两次清理不重叠、改了组下一轮就对齐新会话、存 JSONL 的权限。

用自己的假 wechat-cli（写在临时目录里）：history 认 --start-time 到秒、--limit / --offset 按上游口径（从最新一条往前数）。
只用临时目录，不碰真的「下载」。

用法：.venv/bin/python tests/test_monitor.py
"""
import json, os, stat, sys, threading, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, tmpdir, summary

import wechat_records as wr
wr.ARCHIVE_DIR, wr.EXPORT_DIR = tmpdir() / "微信消息", tmpdir()  # 不碰真的「下载」
import wechat_inbox, wechat_monitor as monitor, wechat_settings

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

if args[0] == "sessions":
    print(json.dumps(state["sessions"], ensure_ascii=False))
elif args[0] == "history":
    start = stamp(opts["--start-time"]) if "--start-time" in opts else 0
    rows = [r for r in state["history"][pos[0]] if r["timestamp"] >= start]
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
SLOW = {}  # {"slow_over": N}：history 一次给超过 N 条时假 wechat-cli 要 5 秒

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
                      "timestamp": SESSION.get(u) or (rs[-1]["timestamp"] if rs else 1000)} for u, rs in HIST.items()],
        "history": {NAMES[u]: rs for u, rs in HIST.items()}, **SLOW}, ensure_ascii=False), encoding="utf-8")

def add(chat, when, text, **kw):
    HIST[chat].append(msg(chat, len(HIST[chat]) + 1, when, text, **kw))
    SESSION.pop(chat, None)
    feed()

class RecordingStore:
    def __init__(self): self.calls = []
    def public(self): return [{"id": "d1"}]
    def deliver_to(self, ids, session, messages, cli):
        self.calls.append((session["chat"], [x["text"] for x in messages]))
        return [{"id": i, "name": "目的地" + i, "ok": True, "detail": "ok"} for i in ids]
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
m = monitor.Monitor(str(STUB), rec, env / "monitor-state.json", inbox=box)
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
check("查历史带到秒的起始时间", any(a[:2] == ["history", "群A"] and len(a[a.index("--start-time") + 1]) == 19
                                for a in map(json.loads, ARGV.read_text(encoding="utf-8").splitlines())), None)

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

# ---------- 两次查询之间来很多条：一条不丢 ----------
rec2 = RecordingStore()
m2 = monitor.Monitor(str(STUB), rec2, tmpdir() / "monitor-state.json")
started(m2, "c@chatroom")
add("c@chatroom", at(11, 0, 0), "开始前"); tick(m2)
for i in range(300):
    HIST["c@chatroom"].append(msg("c@chatroom", i + 2, datetime.fromtimestamp(at(12, 10, 0).timestamp() + i), "第%d条" % i))
feed(); tick(m2)
check("两次查询之间来了 300 条：全发，按时间先后", rec2.sent("群C") == ["第%d条" % i for i in range(300)], len(rec2.sent("群C")))
# 超过一轮最多取的条数：活动里记一条，说明更早的可能没取到
saved_limit = getattr(monitor, "DRAIN_LIMIT", None)
monitor.DRAIN_LIMIT = 50
started(m2, "d@chatroom", name="很多")
add("d@chatroom", at(11, 0, 0), "开始前"); tick(m2)
for i in range(60):
    HIST["d@chatroom"].append(msg("d@chatroom", i + 2, datetime.fromtimestamp(at(12, 20, 0).timestamp() + i), "第%d条" % i))
feed(); tick(m2)
monitor.DRAIN_LIMIT = saved_limit
full = [a for a in m2.activity if a["chat"] == "群D" and a["kind"] == "error"]
check("一轮取满了：活动里记一条（带条数）", len(full) == 1 and "50" in full[0]["detail"], m2.activity[-3:])

# 积压太多（Mac 睡了几天）一次取不完、超时：下一轮少取一些，不能每轮同样超时、永远卡在这
saved_timeout = getattr(monitor, "DRAIN_TIMEOUT", None)
monitor.DRAIN_TIMEOUT = 1
rec4 = RecordingStore()
m4 = monitor.Monitor(str(STUB), rec4, tmpdir() / "monitor-state.json")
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
monitor.DRAIN_TIMEOUT = saved_timeout

# ---------- 改了组：新加的会话下一轮（≤5 秒）就对齐，不等这个组的间隔 ----------
m3 = monitor.Monitor(str(STUB), RecordingStore(), tmpdir() / "monitor-state.json")
g3 = started(m3, "a@chatroom")
g3 = m3.save_group({**g3, "poll_sec": 1800})
tick(m3, 5000)
g3 = m3.save_group({**g3, "chats": ["a@chatroom", "e@chatroom"]})
check("改组后下一轮就查（不用等 30 分钟）", m3.due(g3, 5005), m3.last_run)
m3._tick(5005)
check("新加的会话下一轮就对齐了高水位", g3["id"] + "/e@chatroom" in m3.marks, list(m3.marks))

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
dname = day.strftime("%Y-%m-%d")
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

summary()
