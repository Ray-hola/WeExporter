"""收件箱存储单测：去重、多组、已读、收藏、未读数、分页、投递结果、事件、清理（不删收藏）、删组。只用临时目录。

用法：.venv/bin/python tests/test_inbox.py
"""
import os, re, sqlite3, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

from wechat_inbox import Inbox

box = Inbox(tmpdir() / "inbox.db")
R = lambda i, ts, **kw: {"id": f"g@chatroom:{i}", "timestamp": ts, "type": "text", "text": f"第{i}条", **kw}
check("新进来的才返回", box.add("g1", [R(1, 100), R(2, 200)]) == ["g@chatroom:1", "g@chatroom:2"] and box.add("g1", [R(2, 200)]) == [])
check("别的组早收过的，第一次进这个组也算新的；这个组里已有的不再返回",
      box.add("g2", [R(2, 200)]) == ["g@chatroom:2"] and box.add("g2", [R(2, 200)]) == [] and box.add("g2", [R(2, 200), R(2, 200)]) == [])
items = box.list(None, "all", None, 50)["items"]
check("「全部」去重，标上两个组，新的在前", [x["id"] for x in items] == ["g@chatroom:2", "g@chatroom:1"] and items[0]["groups"] == ["g1", "g2"])
box.mark_read(ids=["g@chatroom:2"]); box.star("g@chatroom:1", True)
check("已读、收藏跟着消息走", box.list("g2", "unread", None, 50)["items"] == [] and box.list("g1", "starred", None, 50)["items"][0]["id"] == "g@chatroom:1")
check("未读数", box.unread_counts() == {"all": 1, "g1": 1, "g2": 0})
check("分页：before 取更早的", [x["id"] for x in box.list("g1", "all", 200, 50)["items"]] == ["g@chatroom:1"])
box.record_delivery(["g@chatroom:2"], "g1", [{"id": "d1", "name": "前哨", "ok": False, "detail": "连接失败", "time": "t1"}])
box.record_delivery(["g@chatroom:2"], "g1", [{"id": "d1", "name": "前哨", "ok": True, "detail": "已上传 1 条", "time": "t2"}])
dl = next(x for x in box.list("g1", "all", None, 50)["items"] if x["id"] == "g@chatroom:2")["deliveries"]
check("投递结果同一目的地只留最新", [(d["ok"], d["time"]) for d in dl] == [(True, "t2")])
check("事件：没有游标时只给最新游标", box.events_after(None)["events"] == [])
seq = box.events_after(None)["seq"]; box.add_event("message", "算力观察 · 赵六：H20", "g1", "g@chatroom:2", quiet=True)
check("事件：游标之后的才给，带 quiet", [(e["kind"], e["quiet"]) for e in box.events_after(seq)["events"]] == [("message", True)])
check("清理：过期的删、收藏的留、0 天不删", box.purge(0, 10**10) == 0 and box.purge(30, 100 + 31 * 86400) == 1 and box.get("g@chatroom:1"))
box.add("g3", [R(9, 900)]); box.add("g1", [R(8, 800)]); box.add("g3", [R(8, 800)])
box.forget_group("g3")
check("删组：只删孤儿且没收藏的", box.get("g@chatroom:9") is None and box.get("g@chatroom:8") is not None)
check("数据库文件权限 600", oct(box.path.stat().st_mode & 0o777) == "0o600")

# —— 以下是补充的边界 ——
box = Inbox(tmpdir() / "sub" / "inbox.db")
rec = R(1, 100, chat={"id": "g@chatroom", "name": "群名", "kind": "group"}, links=[])
box.add("g1", [rec])
check("get 给回原来的对外记录，不带已读、收藏这些状态", box.get("g@chatroom:1") == rec and box.get("没有这条") is None, box.get("g@chatroom:1"))
check("没有目录会建，重新打开同一个文件数据还在", Inbox(box.path).get("g@chatroom:1") == rec)
check("list 每项 = 记录 + read、starred、groups、deliveries",
      box.list(None, "all", None, 50)["items"] == [{**rec, "read": False, "starred": False, "groups": ["g1"], "deliveries": []}],
      box.list(None, "all", None, 50)["items"])
check("star 不存在的消息报错", raises(lambda: box.star("没有这条", True), ValueError, "这条消息不在监控记录里"))
check("视图写错报错", raises(lambda: box.list(None, "bogus", None, 50), ValueError, "视图"))

# 已读：按组只标这个组的，按 id、全部
box = Inbox(tmpdir() / "inbox.db")
box.add("a", [R(1, 10), R(2, 20)]); box.add("b", [R(2, 20), R(3, 30)])
box.mark_read(group_id="a")
check("组里全部标为已读只标这个组的消息（共有的那条连着别的组一起已读）", box.unread_counts() == {"all": 1, "a": 0, "b": 1}, box.unread_counts())
box.mark_read(everything=True)
check("全部标为已读", box.unread_counts() == {"all": 0, "a": 0, "b": 0} and box.list(None, "unread", None, 50)["items"] == [])
box.add("a", [R(4, 40)])
box.star("g@chatroom:4", True); box.star("g@chatroom:4", False)
check("取消收藏", box.list(None, "starred", None, 50)["items"] == [])
check("已有的只补组（对这个组算新的），已读状态不丢", box.add("c", [R(1, 10)]) == ["g@chatroom:1"] and box.add("c", [R(1, 10)]) == [] and box.list("c", "unread", None, 50)["items"] == []
      and box.list(None, "all", None, 50)["items"][-1]["groups"] == ["a", "c"])

# 分页：limit、has_more；同一秒的消息不能被页边界切开
box = Inbox(tmpdir() / "inbox.db")
box.add("g", [R(i, 1000 + i) for i in range(1, 6)])
page = box.list("g", "all", None, 2)
check("分页：limit 条、还有更多", [x["id"] for x in page["items"]] == ["g@chatroom:5", "g@chatroom:4"] and page["has_more"] is True)
page = box.list("g", "all", 1004, 2)
check("分页：往后翻 before 不含这秒", [x["id"] for x in page["items"]] == ["g@chatroom:3", "g@chatroom:2"] and page["has_more"] is True)
page = box.list("g", "all", 1002, 2)
check("分页：最后一页没有更多", [x["id"] for x in page["items"]] == ["g@chatroom:1"] and page["has_more"] is False)
box = Inbox(tmpdir() / "inbox.db")
box.add("g", [R(1, 50), R(2, 100), R(3, 100), R(4, 100), R(5, 100), R(6, 200)])
page = box.list("g", "all", None, 3)
check("同一秒的消息跨过页边界时，这一秒的整批都给（不然下一页 ts < before 会漏）",
      [x["id"] for x in page["items"]] == ["g@chatroom:6", "g@chatroom:5", "g@chatroom:4", "g@chatroom:3", "g@chatroom:2"] and page["has_more"] is True,
      [x["id"] for x in page["items"]])
page = box.list("g", "all", 100, 3)
check("……下一页接得上", [x["id"] for x in page["items"]] == ["g@chatroom:1"] and page["has_more"] is False)
page = box.list("g", "all", 201, 5)
check("limit 刚好落在这一秒的最后一条时不多给，后面还有就还有更多", [x["id"] for x in page["items"]] == ["g@chatroom:6", "g@chatroom:5", "g@chatroom:4", "g@chatroom:3", "g@chatroom:2"] and page["has_more"] is True)
check("同一秒按 id 倒序", [x["id"] for x in box.list("g", "all", 101, 50)["items"]][:4] == ["g@chatroom:5", "g@chatroom:4", "g@chatroom:3", "g@chatroom:2"])

# 投递结果：按组记；「全部」里同一目的地只留最新
box = Inbox(tmpdir() / "inbox.db")
box.add("g1", [R(1, 10)]); box.add("g2", [R(1, 10)])
box.record_delivery(["g@chatroom:1", "g@chatroom:没有"], "g1", [{"id": "d1", "name": "前哨", "ok": True, "detail": "已上传", "time": "t1"},
                                                              {"id": "d2", "name": "表格", "ok": False, "detail": "超时", "time": "t1"}])
box.record_delivery(["g@chatroom:1"], "g2", [{"id": "d1", "name": "前哨", "ok": False, "detail": "连接失败", "time": "t2"}])
dels = lambda gid: [(d["id"], d["name"], d["ok"], d["detail"], d["time"]) for d in box.list(gid, "all", None, 50)["items"][0]["deliveries"]]
check("组里只看这个组的投递", dels("g1") == [("d1", "前哨", True, "已上传", "t1"), ("d2", "表格", False, "超时", "t1")] and dels("g2") == [("d1", "前哨", False, "连接失败", "t2")],
      (dels("g1"), dels("g2")))
check("「全部」里同一目的地只留最新", sorted(dels(None)) == [("d1", "前哨", False, "连接失败", "t2"), ("d2", "表格", False, "超时", "t1")], dels(None))
check("不在收件箱里的消息不记投递", box.get("g@chatroom:没有") is None)
box.forget_group("g2")
check("删组连这个组的投递一起删，别的组的留着", dels(None) == [("d1", "前哨", True, "已上传", "t1"), ("d2", "表格", False, "超时", "t1")], dels(None))

# 手动发送记在组 "manual" 下：看哪个组都带上，同一目的地仍只留最新的（按写入先后，不管是哪个组）
box = Inbox(tmpdir() / "inbox.db")
box.add("g1", [R(1, 10)]); box.add("g2", [R(1, 10), R(2, 20)])
d = lambda i, ok, t, name="前哨": {"id": i, "name": name, "ok": ok, "detail": "好" if ok else "坏", "time": t}
box.record_delivery(["g@chatroom:1"], "g1", [d("d1", False, "t1")])
box.record_delivery(["g@chatroom:1"], "manual", [d("d1", True, "t2"), d("d2", True, "t2", "表格")])
dels = lambda gid, i=1: [(x["id"], x["ok"], x["time"]) for x in next(m for m in box.list(gid, "all", None, 50)["items"] if m["id"] == f"g@chatroom:{i}")["deliveries"]]
check("看组：这个组的投递加上手动发的，同一目的地留最新（手动的比组里的新就用手动的）",
      sorted(dels("g1")) == [("d1", True, "t2"), ("d2", True, "t2")], dels("g1"))
check("别的组里这条消息的手动发送也看得到（手动发送不属于哪个组）", dels("g2") == [("d1", True, "t2"), ("d2", True, "t2")] and dels(None) == dels("g2"), dels("g2"))
check("没发过的消息仍然没有投递", dels("g2", 2) == [], dels("g2", 2))
grp = lambda gid: sorted((x["id"], x["group_id"]) for x in next(m for m in box.list(gid, "all", None, 50)["items"] if m["id"] == "g@chatroom:1")["deliveries"])
check("投递结果带 group_id，页面靠它分出手动发送（手动的不重试）", grp("g1") == [("d1", "manual"), ("d2", "manual")], grp("g1"))
box.record_delivery(["g@chatroom:1"], "g1", [d("d1", False, "t3")])
check("组里后来的投递盖过更早的手动发送", sorted(dels("g1")) == [("d1", False, "t3"), ("d2", True, "t2")]
      and sorted(dels("g2")) == [("d1", True, "t2"), ("d2", True, "t2")], (dels("g1"), dels("g2")))
box.record_delivery(["g@chatroom:1"], "manual", [d("d1", False, "t4")])
check("再手动发一次：只留最新一次，各视图都是它", sorted(dels("g1")) == [("d1", False, "t4"), ("d2", True, "t2")]
      and sorted(dels(None)) == [("d1", False, "t4"), ("d2", True, "t2")], (dels("g1"), dels(None)))
box.forget_group("g1")
check("删组只删这个组记的投递，手动发送的留着（消息还在别的组里）", sorted(dels("g2")) == [("d1", False, "t4"), ("d2", True, "t2")], dels("g2"))

# 事件
box = Inbox(tmpdir() / "inbox.db")
check("没有事件时游标是 0", box.events_after(None) == {"seq": 0, "events": []})
s1 = box.add_event("message", "甲")
s2 = box.add_event("error", "乙", "g1", "g@chatroom:1")
ev = box.events_after(0)
check("事件：序号递增、字段齐全、quiet 默认 False", s2 == s1 + 1 and ev["seq"] == s2 and [e["text"] for e in ev["events"]] == ["甲", "乙"]
      and set(ev["events"][1]) == {"seq", "kind", "group_id", "msg_id", "text", "time", "quiet"}
      and (ev["events"][1]["group_id"], ev["events"][1]["msg_id"], ev["events"][1]["quiet"]) == ("g1", "g@chatroom:1", False), ev)
check("事件：没有新的就是空，游标不变", box.events_after(s2) == {"seq": s2, "events": []})
check("事件种类只有 message、error", raises(lambda: box.add_event("bogus", "x"), ValueError, "message"))
box.purge(0, time.time() + 8 * 86400)
check("清理：事件只留 7 天", box.events_after(0)["events"] == [], box.events_after(0))
check("清理后游标不回退，新事件接着编号", box.events_after(None)["seq"] == s2 and box.add_event("message", "丙") == s2 + 1)
box = Inbox(tmpdir() / "inbox.db")
box.add_event("message", "新的")
box.purge(30, time.time() + 6 * 86400)
check("7 天内的事件留着", len(box.events_after(0)["events"]) == 1)

# 删组：收藏的孤儿留着；清理连组关系一起删
box = Inbox(tmpdir() / "inbox.db")
box.add("g1", [R(1, 100), R(2, 200)]); box.star("g@chatroom:1", True)
box.forget_group("g1")
check("删组：收藏的留着（没有组了）、没收藏的删", box.get("g@chatroom:1") is not None and box.get("g@chatroom:2") is None
      and box.list(None, "starred", None, 50)["items"][0]["groups"] == [])
box.add("g1", [R(5, 100)]); box.purge(7, 100 + 8 * 86400)
check("清理：过期的消息连组关系一起删，不留孤儿行", box.get("g@chatroom:5") is None and box.unread_counts() == {"all": 1}, box.unread_counts())

# 多线程同时写
box = Inbox(tmpdir() / "inbox.db")
errs = []
def work(n):
    try:
        for i in range(25):
            box.add(f"g{n}", [R(n * 100 + i, n * 100 + i)])
            box.add_event("message", f"{n}-{i}")
    except Exception as e:
        errs.append(e)
ts = [threading.Thread(target=work, args=(n,)) for n in range(4)]
[t.start() for t in ts]; [t.join() for t in ts]
check("四个线程同时写不丢不报错", not errs and len(box.list(None, "all", None, 500)["items"]) == 100 and len(box.events_after(0)["events"]) == 100, errs)

# 元宝的回答（视频号页给下载的视频配总结用）：有回答、有视频号的才算，新的在前，最多 limit 条
box = Inbox(tmpdir() / "inbox.db")
yb = lambda answer, channels=(): {"url": "https://yb.tencent.com/wx/ct/f/T1", "answer": answer, "channels": list(channels)}
ch = lambda author, desc: {"export_id": "export/x", "author": author, "description": desc, "duration": 9, "cover_url": ""}
check("元宝回答：空库返回空列表", box.yuanbao_answers() == [])
box.add("g1", [R(1, 100, yuanbao=yb("旧要点", [ch("作者乙", "讲推理芯片")])), R(2, 300, yuanbao=yb("新要点", [ch("作者乙", "讲推理芯片")])),
               R(3, 200, yuanbao=yb("", [ch("作者丙", "答案还没出来")])), R(4, 250, yuanbao=yb("没有视频号")),
               R(5, 260, yuanbao={"url": "https://yb.tencent.com/wx/ct/f/T5", "error": "元宝回复页打不开（HTTP 500）"}), R(6, 270),
               R(7, 280, text="聊到 \"yuanbao\" 这个词"), R(8, 150, yuanbao=yb(" \n ", [ch("作者丁", "只有空白的回答")]))])
got = box.yuanbao_answers()
check("元宝回答：只要有回答又有视频号的，新的在前",
      [(r["id"], r["timestamp"], r["yuanbao"]["answer"]) for r in got] == [("g@chatroom:2", 300, "新要点"), ("g@chatroom:1", 100, "旧要点")], got)
check("元宝回答：给回完整的记录（带视频号信息）", got[0]["yuanbao"]["channels"] == [ch("作者乙", "讲推理芯片")] and got[0]["text"] == "第2条", got[0])
check("元宝回答：limit 只取最新的几条", [r["timestamp"] for r in box.yuanbao_answers(limit=1)] == [300] and box.yuanbao_answers(limit=0) == [])
box.add("g1", [R(9, 400, yuanbao="坏的"), R(10, 410, yuanbao={"answer": 5, "channels": [ch("作者乙", "x")]}),
               R(11, 420, yuanbao={"answer": "有回答", "channels": "不是列表"}), R(12, 430, yuanbao=None)])
check("元宝回答：yuanbao 字段格式不对的跳过，不报错", [r["timestamp"] for r in box.yuanbao_answers()] == [300, 100], box.yuanbao_answers())
box.add("g2", [R(13, 500, yuanbao=yb("别的组的要点", [ch("作者甲", "别的视频")]))])
check("元宝回答：不分组，所有组的都算", [r["timestamp"] for r in box.yuanbao_answers()] == [500, 300, 100])

# 总未读数：一条 COUNT，走 (read, id) 索引；索引重复建不报错
box = Inbox(tmpdir() / "inbox.db")
box.add("a", [R(1, 10), R(2, 20)]); box.add("b", [R(2, 20), R(3, 30)])
box.mark_read(ids=["g@chatroom:1"])
check("总未读数（同一条在两个组里只算一次）", hasattr(box, "unread_total") and box.unread_total() == 2, box.unread_counts())
with sqlite3.connect(box.path) as db:
    plan = " ".join(str(r[-1]) for r in db.execute("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages WHERE read = 0"))
check("未读数走 (read, id) 索引", "INDEX" in plan and "read" in plan, plan)
check("重新打开同一个库，索引已在也不报错", hasattr(Inbox(box.path), "unread_total") and Inbox(box.path).unread_total() == 2)

# 库坏了（不是 SQLite 文件）：改名留着，新建一个空的，控制台照常起来
bad_dir = tmpdir()
bad = bad_dir / "inbox.db"
bad.write_bytes(b"not a database" * 100)
(bad_dir / "inbox.db-wal").write_bytes(b"junk wal")
try:
    box, opened = Inbox(bad), True
except Exception as e:
    opened = repr(e)
kept = sorted(p.name for p in bad_dir.iterdir() if ".broken-" in p.name)
check("库坏了：照样打开，不抛", opened is True, opened)
# SQLite 关掉打开失败的连接时会自己删掉认不出的 -wal、-shm；还在的跟着改名，不能留给新库
check("坏的库改名留着：inbox.db.broken-<年月日-时分秒>，旁边不留旧的 -wal", kept and re.fullmatch(r"inbox\.db\.broken-\d{8}-\d{6}", kept[0])
      and all(k.startswith(kept[0]) for k in kept) and (bad_dir / kept[0]).read_bytes() == b"not a database" * 100
      and (not (bad_dir / "inbox.db-wal").exists() or (bad_dir / "inbox.db-wal").read_bytes() != b"junk wal"), sorted(p.name for p in bad_dir.iterdir()))
check("新建的是空的、能用、权限 600", opened is True and box.add("g1", [R(1, 100)]) == ["g@chatroom:1"]
      and oct(bad.stat().st_mode & 0o777) == "0o600", sorted(p.name for p in bad_dir.iterdir()))
check("换了新库能看出来（给控制台记日志）：recovered 写明改成了什么名字", opened is True and kept and kept[0] in getattr(box, "recovered", ""),
      getattr(box, "recovered", None))
check("好好的库 recovered 是空的", getattr(Inbox(tmpdir() / "inbox.db"), "recovered", None) == "")
# 库坏了（内容损坏，扩展错误码）：一样改名重建
mal = tmpdir() / "inbox.db"
good = Inbox(mal); good.add("g", [R(i, i) for i in range(1, 50)])
raw = bytearray(mal.read_bytes()); raw[100:200] = b"\xff" * 100  # 文件头还在，第一页（表结构）坏了
mal.write_bytes(bytes(raw))
for side in ("-wal", "-shm"):
    mal.with_name("inbox.db" + side).unlink(missing_ok=True)
try:
    box, opened = Inbox(mal), True
except Exception as e:
    opened = repr(e)
check("库内容坏了（malformed）：改名留着、新建", opened is True and "broken" in box.recovered
      and len([p for p in mal.parent.iterdir() if ".broken-" in p.name]) >= 1 and box.unread_total() == 0, (opened, sorted(p.name for p in mal.parent.iterdir())))

# 没坏、只是现在写不进去（旧版的库、只读）：不改名、不抛，原样读得出来，recovered 里说一声
OLD_SCHEMA = SCHEMA_V1 = """CREATE TABLE messages (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, chat_id TEXT NOT NULL, record TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0, starred INTEGER NOT NULL DEFAULT 0, added REAL NOT NULL);
CREATE INDEX messages_ts ON messages (ts, id);
CREATE TABLE memberships (msg_id TEXT NOT NULL, group_id TEXT NOT NULL, PRIMARY KEY (msg_id, group_id));
CREATE TABLE deliveries (msg_id TEXT NOT NULL, group_id TEXT NOT NULL, dest_id TEXT NOT NULL, dest_name TEXT NOT NULL,
    ok INTEGER NOT NULL, detail TEXT NOT NULL, time TEXT NOT NULL, PRIMARY KEY (msg_id, group_id, dest_id));
CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, group_id TEXT NOT NULL, msg_id TEXT NOT NULL,
    text TEXT NOT NULL, time TEXT NOT NULL, quiet INTEGER NOT NULL DEFAULT 0);"""
def old_db():
    path = tmpdir() / "inbox.db"
    with sqlite3.connect(path) as db:
        db.executescript(OLD_SCHEMA)
        db.execute("INSERT INTO messages VALUES ('g@chatroom:1', 100, 'g@chatroom', '{\"id\": \"g@chatroom:1\"}', 0, 0, 1)")
        db.execute("INSERT INTO memberships VALUES ('g@chatroom:1', 'g1')")
    return path
ro = old_db()
os.chmod(ro, 0o400)
try:
    box, opened = Inbox(ro), True
except Exception as e:
    opened = repr(e)
check("只读的旧库：不抛、不改名", opened is True and sorted(p.name for p in ro.parent.iterdir()) == ["inbox.db"], (opened, sorted(p.name for p in ro.parent.iterdir())))
check("只读的旧库：原样读得出来，recovered 里说一声", opened is True and [x["id"] for x in box.list(None, "all", None, 50)["items"]] == ["g@chatroom:1"]
      and box.unread_total() == 1 and box.recovered != "" and "broken" not in box.recovered, (opened, getattr(box, "recovered", None)))
check("只读的旧库：权限不改", oct(ro.stat().st_mode & 0o777) == "0o400")
os.chmod(ro, 0o600)
check("能写了再打开：补上新索引", Inbox(ro).recovered == "" and Inbox(ro).unread_total() == 1)

# 别的连接正在写（库被锁住，要补索引的旧库）：不改名、不抛，记一句；锁放开后照常
busy = old_db()
holder = sqlite3.connect(busy, isolation_level=None)
holder.execute("PRAGMA journal_mode=WAL"); holder.execute("BEGIN IMMEDIATE")
try:
    box, opened = Inbox(busy), True
except Exception as e:
    opened = repr(e)
holder.close()
check("库被锁住不当成坏了：不抛、不改名，recovered 里说一声", opened is True and box.recovered != ""
      and sorted(p.name for p in busy.parent.iterdir() if ".broken-" in p.name) == [], (opened, sorted(p.name for p in busy.parent.iterdir())))
check("锁放开后照常读写", opened is True and box.add("g1", [R(2, 200)]) == ["g@chatroom:2"] and box.unread_total() == 2)

# 投递状态 state：queued（排进发件流）/ sent / taken（被拉取口取走）/ failed；结果没带 state 的（旧投递、老行）按 ok 补
box = Inbox(tmpdir() / "inbox.db")
box.add("g1", [R(1, 10), R(2, 20)])
res = lambda i, ok, t, state=None, detail="": {"id": i, "name": "目的地" + i, "ok": ok, "detail": detail, "time": t, **({"state": state} if state else {})}
st = lambda n=1, gid="g1": sorted((d["id"], d["state"], d["ok"]) for d in next(x for x in box.list(gid, "all", None, 50)["items"]
                                                                          if x["id"] == f"g@chatroom:{n}")["deliveries"])
box.record_delivery(["g@chatroom:1"], "g1", [res("d1", False, "t1", "queued"), res("d2", True, "t1"), res("d3", False, "t1"), res("d4", True, "t1", "乱写")])
check("投递带 state；没带的、写错的按 ok 补成 sent / failed", st() == [("d1", "queued", False), ("d2", "sent", True), ("d3", "failed", False), ("d4", "sent", True)], st())
box.record_delivery(["g@chatroom:1"], "g1", [res("d1", True, "t2", "sent")])
box.record_delivery(["g@chatroom:1"], "g1", [res("d1", False, "t3", "queued")])
check("排队中不盖过已经有的结果（发送线程抢在入队那边记「排队中」之前记了已发）", st()[0] == ("d1", "sent", True), st())
box.record_delivery(["g@chatroom:1"], "g1", [res("d3", False, "t2", "queued")])
check("……旧投递记的失败（没有 state）可以被排队中盖过：现在走发件流重发了", ("d3", "queued", False) in st(), st())
box.record_delivery(["g@chatroom:2"], "g1", [res("d5", False, "t1", "queued")])
box.record_delivery(["g@chatroom:2"], "g1", [res("d5", True, "t2", "taken")])
box.record_delivery(["g@chatroom:2"], "g1", [res("d6", False, "t1", "queued")])
box.record_delivery(["g@chatroom:2"], "g1", [res("d6", False, "t2", "failed", "令牌不对")])
box.record_delivery(["g@chatroom:2"], "g1", [res("d6", False, "t3", "queued")])
check("排队中 → 被取走、排队中 → 搁置（失败）；失败之后的排队中也不盖", st(2) == [("d5", "taken", True), ("d6", "failed", False)], st(2))
box.record_delivery(["g@chatroom:2"], "g1", [res("d6", False, "t4", "queued", "已排进发件流（重试）")], force=True)
check("force：搁置的批次重试时，排队中照样盖过失败（页面又显示排队中）", st(2) == [("d5", "taken", True), ("d6", "queued", False)], st(2))
box.record_delivery(["g@chatroom:没有"], "g1", [res("d6", False, "t4", "queued")], force=True)
check("force 也不给已经清掉的消息记投递", box.get("g@chatroom:没有") is None and st(2)[1] == ("d6", "queued", False), st(2))

# 老库（deliveries 没有 state 列）：打开时补列，老行按 ok 给 sent / failed；只读的老库照样读得出来
legacy = old_db()
with sqlite3.connect(legacy) as db:
    db.execute("INSERT INTO deliveries VALUES ('g@chatroom:1', 'g1', 'd1', '前哨', 1, '已上传 1 条', 't1')")
    db.execute("INSERT INTO deliveries VALUES ('g@chatroom:1', 'g1', 'd2', '表格', 0, '超时', 't1')")
box = Inbox(legacy)
cols = [r[1] for r in sqlite3.connect(legacy).execute("PRAGMA table_info(deliveries)")]
check("老库打开时 deliveries 补上 state 列", "state" in cols and box.recovered == "", (cols, box.recovered))
dl = box.list("g1", "all", None, 50)["items"][0]["deliveries"]
check("老行的 state 按 ok 补成 sent / failed，别的字段照旧", sorted((d["id"], d["state"], d["ok"], d["detail"]) for d in dl)
      == [("d1", "sent", True, "已上传 1 条"), ("d2", "failed", False, "超时")], dl)
check("补过列的库再打开不报错", Inbox(legacy).recovered == "")
box.record_delivery(["g@chatroom:1"], "g1", [{"id": "d3", "name": "收件", "ok": False, "detail": "已排进发件流", "time": "t2", "state": "queued"}])
check("补列后记得下新的 state", ("d3", "queued") in [(d["id"], d["state"]) for d in box.list("g1", "all", None, 50)["items"][0]["deliveries"]])
ro = old_db()
with sqlite3.connect(ro) as db:
    db.execute("INSERT INTO deliveries VALUES ('g@chatroom:1', 'g1', 'd1', '前哨', 0, '超时', 't1')")
os.chmod(ro, 0o400)
try:
    box = Inbox(ro)
    got = [(d["id"], d["state"]) for d in box.list(None, "all", None, 50)["items"][0]["deliveries"]]
except Exception as e:
    got = repr(e)
os.chmod(ro, 0o600)
check("只读的老库补不了列：投递照样读得出来，state 按 ok 补", got == [("d1", "failed")], got)
busy = old_db()
holder = sqlite3.connect(busy, isolation_level=None)
holder.execute("PRAGMA journal_mode=WAL"); holder.execute("BEGIN IMMEDIATE")
box = Inbox(busy)
holder.close()
try:
    box.record_delivery(["g@chatroom:1"], "g1", [{"id": "d1", "name": "收件", "ok": False, "detail": "已排进发件流", "time": "t1", "state": "queued"}])
    got = [(d["id"], d["state"]) for d in box.list(None, "all", None, 50)["items"][0]["deliveries"]]
except Exception as e:
    got = repr(e)
check("打开时被锁住没补上列的老库：锁放开后记投递时补上", got == [("d1", "queued")], got)

# add(read=True)（回填用）：只在第一次插入消息时算已读；已有的消息不动它的已读（读状态跟着消息走，别的组没读的还是没读）
box = Inbox(tmpdir() / "inbox.db")
box.add("A", [R(1, 10)])
check("add(read=True)：新消息直接已读，返回值照旧", box.add("B", [R(1, 10), R(2, 20)], read=True) == ["g@chatroom:1", "g@chatroom:2"]
      and [(x["id"], x["read"]) for x in box.list("B", "all", None, 50)["items"]] == [("g@chatroom:2", True), ("g@chatroom:1", False)],
      box.list("B", "all", None, 50)["items"])
check("……A 组里那条没读的还是没读", box.unread_counts() == {"all": 1, "A": 1, "B": 1}, box.unread_counts())
box.add("C", [R(3, 30)])
box.add("C", [R(3, 30)], read=True)
check("……已有的消息再 read=True 也不动它", box.list("C", "unread", None, 50)["items"][0]["id"] == "g@chatroom:3", box.list("C", "all", None, 50)["items"])

# members：只读地查这些 id 里哪些已经在这个组里（回填先存 JSON 再进收件箱用）
check("members：已经在这个组里的 id", box.members("B", ["g@chatroom:1", "g@chatroom:3", "没有这条"]) == {"g@chatroom:1"}
      and box.members("C", ["g@chatroom:3"]) == {"g@chatroom:3"} and box.members("B", []) == set(), box.members("B", ["g@chatroom:1", "g@chatroom:3"]))
many = ["g@chatroom:%d" % i for i in range(1200)]
box.add("D", [R(i, i) for i in range(1200)])
check("members：一次超过 500 个也行", box.members("D", many) == set(many), len(box.members("D", many)))

# 按会话：筛、汇总（最新一条、未读数、所属组）、标回未读、按会话标已读
box = Inbox(tmpdir() / "inbox.db")
CH = lambda cid, i, ts, name=None, kind="group", **kw: {"id": f"{cid}:{i}", "timestamp": ts, "type": "text", "text": f"第{i}条",
                                                       "chat": {"id": cid, "name": cid if name is None else name, "kind": kind},
                                                       "sender": {"name": "张三"}, **kw}
box.add("g1", [CH("a@chatroom", 1, 100, "旧群名"), CH("a@chatroom", 2, 300, "群A"), CH("b@chatroom", 3, 200, "群B")])
box.add("g1", [CH("wxid_p", 4, 250, "小王", "private")], read=True)
box.add("g2", [CH("a@chatroom", 2, 300, "群A"), CH("b@chatroom", 5, 400, "群B"), CH("x@chatroom", 6, 150, "")])
box.mark_read(ids=["a@chatroom:1"])
by_chat = lambda cid: [x["id"] for x in box.list(None, "all", None, 50, chat_id=cid)["items"]]
check("按会话筛：只有这个会话的，新的在前", by_chat("a@chatroom") == ["a@chatroom:2", "a@chatroom:1"] and by_chat("没有这个会话") == [], by_chat("a@chatroom"))
page, first = box.list("g2", "unread", None, 50, chat_id="b@chatroom"), box.list(None, "all", None, 1, chat_id="a@chatroom")
check("按会话筛可以和组、视图一起用，也能分页", [x["id"] for x in page["items"]] == ["b@chatroom:5"]
      and [x["id"] for x in first["items"]] == ["a@chatroom:2"] and first["has_more"] is True, (page, first))
got = [(c["id"], c["name"], c["kind"], c["timestamp"], c["unread"], c["groups"]) for c in box.chats()]
check("会话汇总：新的在前，带名字（取最新一条记录的）、类别、时间、未读数、所属组", got == [
    ("b@chatroom", "群B", "group", 400, 2, ["g1", "g2"]), ("a@chatroom", "群A", "group", 300, 1, ["g1", "g2"]),
    ("wxid_p", "小王", "private", 250, 0, ["g1"]), ("x@chatroom", "x@chatroom", "group", 150, 1, ["g2"])], got)
chats = {c["id"]: c for c in box.chats()}
check("会话汇总：last 是这个会话最新一条（同 list 的一项）",
      [c["last"]["id"] for c in box.chats()] == ["b@chatroom:5", "a@chatroom:2", "wxid_p:4", "x@chatroom:6"]
      and chats["a@chatroom"]["last"] == next(x for x in box.list(None, "all", None, 50)["items"] if x["id"] == "a@chatroom:2")
      and chats["a@chatroom"]["last"]["groups"] == ["g1", "g2"], chats["a@chatroom"])
check("会话汇总：按组筛，只留有消息在这个组的会话", {c["id"] for c in box.chats("g2")} == {"a@chatroom", "b@chatroom", "x@chatroom"}
      and {c["id"] for c in box.chats("g1")} == {"a@chatroom", "b@chatroom", "wxid_p"} and box.chats("没有这个组") == [])
g1 = {c["id"]: c for c in box.chats("g1")}
check("会话汇总：按组筛时，未读数、时间、最新一条只算这个组的消息；所属组仍是全部的",
      (g1["b@chatroom"]["unread"], g1["b@chatroom"]["timestamp"], g1["b@chatroom"]["last"]["id"], g1["b@chatroom"]["groups"]) == (1, 200, "b@chatroom:3", ["g1", "g2"]),
      g1["b@chatroom"])
# 按组汇总时每个会话取最新一条的查询：用 IN (SELECT …) 会对每个会话把整个组的 id 重建一遍（15 万条的库里慢到秒级）
conn, ran = box._get_conn(), []
conn.set_trace_callback(ran.append)
try:
    scoped = box.chats("g1")
finally:
    conn.set_trace_callback(None)
latest_sql = [q for q in ran if q.startswith("SELECT * FROM messages")]  # 每个会话一条，带上了实际的组、会话
plans = [" ".join(str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + q)) for q in latest_sql]
check("会话汇总：按组筛时，每个会话取最新一条的查询不重建组的 id 列表（不是 LIST SUBQUERY），走会话索引",
      len(scoped) == len(latest_sql) == 3 and all("LIST SUBQUERY" not in p and "messages_chat_ts" in p for p in plans), plans)
check("会话汇总：只看有未读", all(c["unread"] > 0 for c in box.chats(unread_only=True))
      and {c["id"] for c in box.chats(unread_only=True)} == {"a@chatroom", "b@chatroom", "x@chatroom"}
      and [c["id"] for c in box.chats("g1", unread_only=True)] == ["a@chatroom", "b@chatroom"])
check("会话汇总：名字空就用会话 id", next(c for c in box.chats() if c["id"] == "x@chatroom")["name"] == "x@chatroom")
check("会话汇总：空库是空列表", Inbox(tmpdir() / "inbox.db").chats() == [])
box.add("gone", [CH("y@chatroom", 7, 50, "群Y")]); box.star("y@chatroom:7", True)
box.forget_group("gone")  # 删组只留收藏的消息
check("组删了消息还在：全部里照样列出、按组筛不出现", "y@chatroom" in {c["id"] for c in box.chats()}
      and next(c for c in box.chats() if c["id"] == "y@chatroom")["groups"] == [] and "y@chatroom" not in {c["id"] for c in box.chats("gone")}
      and [c["id"] for c in box.chats()][-1] == "y@chatroom", box.chats())
check("标回未读", (box.mark_unread(["a@chatroom:1", "没有这条"]), next(x for x in box.list(None, "all", None, 50)["items"] if x["id"] == "a@chatroom:1")["read"])[1] is False
      and next(c for c in box.chats() if c["id"] == "a@chatroom")["unread"] == 2, box.chats()[1])
check("标回未读：空列表不报错", box.mark_unread([]) is None)
box.mark_read(chat_id="a@chatroom")
check("按会话标已读：这个会话全部已读，别的会话不动", all(x["read"] for x in box.list(None, "all", None, 50, chat_id="a@chatroom")["items"])
      and next(c for c in box.chats() if c["id"] == "a@chatroom")["unread"] == 0 and next(c for c in box.chats() if c["id"] == "b@chatroom")["unread"] == 2
      and box.unread_counts() == {"all": 4, "g1": 1, "g2": 2}, box.unread_counts())
bare = Inbox(tmpdir() / "inbox.db")
bare.add("g", [{"id": "z@chatroom:1"}])
check("会话汇总：记录里没有 chat、timestamp 也照常（名字用会话 id，类别空，时间按存的）",
      [(c["id"], c["name"], c["kind"], c["timestamp"], c["groups"]) for c in bare.chats()] == [("z@chatroom", "z@chatroom", "", 0, ["g"])], bare.chats())
box_path = box.path
check("会话索引在", "messages_chat_ts" in {r[0] for r in sqlite3.connect(box_path).execute("SELECT name FROM sqlite_master WHERE type='index'")})

# 新消息计数 rev（给页面判断要不要重读组摘要）：收进新消息、已有的消息第一次进某个组才加；标已读、标未读、收藏不变
box = Inbox(tmpdir() / "inbox.db")
check("rev 从 0 起", box.rev == 0, box.rev)
seen = []
box.add("g1", [R(1, 100)]); seen.append(box.rev)
box.add("g1", [R(1, 100)]); seen.append(box.rev)
box.add("g2", [R(1, 100)]); seen.append(box.rev)
box.mark_read(ids=["g@chatroom:1"]); seen.append(box.rev)
box.mark_unread(["g@chatroom:1"]); seen.append(box.rev)
box.star("g@chatroom:1", True); seen.append(box.rev)
check("rev：新消息、已有消息进新组才加", seen == [1, 1, 2, 2, 2, 2], seen)
before = box.rev
box.add("g1", [R(2, 200), R(3, 300), R(4, 400)])
check("rev：一次 add 最多加 1，不管收进几条", box.rev == before + 1, box.rev)
before = box.rev
box.add("g1", [R(2, 200), R(3, 300)]); box.add("g1", []); box.add("g1", [{"没有": "id"}, "不是记录"])
check("rev：全是已有的、空的、不是记录的，不加", box.rev == before, box.rev)
before = box.rev
box.mark_read(group_id="g1"); box.mark_read(chat_id="g@chatroom"); box.mark_read(everything=True); box.forget_group("g2"); box.purge(0, 10**10)
check("rev：标已读（按组、按会话、全部）、删组、清理都不动它", box.rev == before, box.rev)
before = box.rev
check("rev：写失败回滚了就不加（同一事务里前面插进去的也一起回滚）",
      raises(lambda: box.add("g3", [R(7, 700), {"id": "x@chatroom:1", "bad": object()}]), TypeError) and box.rev == before and box.get("g@chatroom:7") is None,
      (box.rev, before))

# 组摘要：「全部」和每个组的最新一条、未读数，按传入顺序；没收过消息的组也在
box = Inbox(tmpdir() / "inbox.db")
box.add("g1", [{"id": "a@chatroom:1", "timestamp": 100, "type": "text", "text": "甲"}])
box.add("g2", [{"id": "b@chatroom:2", "timestamp": 200, "type": "text", "text": "乙"}])
s = box.groups_summary(["g1", "g2", "g3"])
check("组摘要", (s["all"]["last"]["id"], s["all"]["unread"], [(g["id"], g["last"] and g["last"]["id"], g["unread"]) for g in s["groups"]])
      == ("b@chatroom:2", 2, [("g1", "a@chatroom:1", 1), ("g2", "b@chatroom:2", 1), ("g3", None, 0)]), s)
check("组摘要：last 和 chats() 的 last 同形（「全部」的同没按组筛的，各组的同按这个组筛的）",
      s["all"]["last"] == box.chats()[0]["last"] and s["groups"][0]["last"] == box.chats("g1")[0]["last"]
      and s["groups"][1]["last"] == box.chats("g2")[0]["last"], s)
check("组摘要：传入的顺序就是给出的顺序，重复传也各给一份", [g["id"] for g in box.groups_summary(["g3", "g2", "g1", "g2"])["groups"]] == ["g3", "g2", "g1", "g2"])
check("组摘要：空库、不传组", Inbox(tmpdir() / "inbox.db").groups_summary([]) == {"all": {"last": None, "unread": 0}, "groups": []})
box.add("g2", [{"id": "a@chatroom:1", "timestamp": 100, "type": "text", "text": "甲"}, {"id": "a@chatroom:5", "timestamp": 150, "type": "text", "text": "戊"}])
box.add("g1", [{"id": "c@chatroom:9", "timestamp": 200, "type": "text", "text": "己"}])  # 同一秒：按 id 大的为新
box.mark_read(ids=["b@chatroom:2"])
s = box.groups_summary(["g1", "g2"])
check("组摘要：按组取最新一条（同一秒按 id 倒序，和 list 一致）；已读的也算最新；未读数跟着消息的已读走（共有的在两个组里都算）",
      (s["all"]["last"]["id"], s["all"]["unread"], [(g["id"], g["last"]["id"], g["unread"]) for g in s["groups"]])
      == ("c@chatroom:9", 3, [("g1", "c@chatroom:9", 2), ("g2", "b@chatroom:2", 2)]), s)
check("组摘要：未读数就是 unread_counts 里的", (s["all"]["unread"], s["groups"][0]["unread"], s["groups"][1]["unread"]) == (
      box.unread_counts()["all"], box.unread_counts()["g1"], box.unread_counts()["g2"]), box.unread_counts())
# 每个组取最新一条的查询：用 IN (SELECT …) 会把整个组的 id 重建一遍，大库里慢到秒级；要走 EXISTS，按 (ts, id) 索引倒着找
conn, ran = box._get_conn(), []
conn.set_trace_callback(ran.append)
try:
    box.groups_summary(["g1", "g2", "g3"])
finally:
    conn.set_trace_callback(None)
latest_sql = [q for q in ran if q.startswith("SELECT * FROM messages")]  # 「全部」一条、每个有消息的组一条，带上了实际的组
plans = [" ".join(str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + q)) for q in latest_sql]
check("组摘要：每个组取最新一条的查询不重建组的 id 列表（不是 LIST SUBQUERY）", len(latest_sql) >= 3 and all("LIST SUBQUERY" not in p for p in plans), plans)

# 这些消息所在的会话、各会话的未读数（标已读、标未读回复里带，页面就地改数）
box = Inbox(tmpdir() / "inbox.db")
box.add("g1", [{"id": "a@chatroom:1", "timestamp": 100, "type": "text", "text": "甲"}, {"id": "a@chatroom:3", "timestamp": 300, "type": "text", "text": "丙"}])
box.add("g2", [{"id": "b@chatroom:2", "timestamp": 200, "type": "text", "text": "乙"}])
box.mark_read(ids=["a@chatroom:3"])
check("chats_of 去重、按第一次出现排", box.chats_of(["a@chatroom:1", "b@chatroom:2", "a@chatroom:1"]) == ["a@chatroom", "b@chatroom"], box.chats_of(["a@chatroom:1", "b@chatroom:2", "a@chatroom:1"]))
check("chats_of：不在收件箱里的 id 跳过；空的是空的；同一会话的几条只出一次",
      box.chats_of(["没有这条", "b@chatroom:2", "a@chatroom:3", "a@chatroom:1"]) == ["b@chatroom", "a@chatroom"] and box.chats_of([]) == [])
check("chats_of：一次超过 500 个也行", box.chats_of(["a@chatroom:%d" % i for i in range(1200)] + ["b@chatroom:2"]) == ["a@chatroom", "b@chatroom"])
check("chat_unread 每个都给，没有的是 0", box.chat_unread(["a@chatroom", "zzz"]) == {"a@chatroom": 1, "zzz": 0}, box.chat_unread(["a@chatroom", "zzz"]))
check("chat_unread：已读光的是 0，重复的 id 只给一份，空的是空的；不分组（所有组里的都算）",
      box.chat_unread(["b@chatroom", "a@chatroom", "a@chatroom"]) == {"b@chatroom": 1, "a@chatroom": 1} and box.chat_unread([]) == {}
      and (box.mark_read(chat_id="b@chatroom"), box.chat_unread(["b@chatroom"]))[1] == {"b@chatroom": 0})
box.add("g1", [{"id": "n@chatroom:%d" % i, "timestamp": i, "type": "text", "text": "x"} for i in range(1200)])
many_chats = ["n@chatroom"] + ["no%d@chatroom" % i for i in range(1200)]
check("chat_unread：一次超过 500 个也行", box.chat_unread(many_chats) == {**{c: 0 for c in many_chats}, "n@chatroom": 1200} and len(box.chat_unread(many_chats)) == 1201)

summary()
