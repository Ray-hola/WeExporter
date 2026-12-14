"""发件流存储单测：入队去重、两种批次（记录批 / 链接批）的切分和 batch_id、到点的批次、退避和搁置、拉取口的取和确认、
清理、权限 600、回填任务、运行记录。只用临时目录，记录全是造的。

用法：.venv/bin/python tests/test_outbox.py
"""
import hashlib, json, os, random, re, sqlite3, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

import wechat_outbox as ob
from wechat_outbox import Outbox, links_mode, push_record
from wechat_records import SCHEMA

SRC = "wechat-0123456789ab"
G = {"id": "g1", "name": "情报"}
WI = {"id": "wi", "name": "导入", "type": "weimporter", "content": "records"}
WI2 = {"id": "wi2", "name": "另一个导入", "type": "weimporter", "content": "records"}
QS = {"id": "qs", "name": "前哨", "type": "qianshao", "content": "links"}
WH = {"id": "wh", "name": "钩子", "type": "webhook", "content": "records"}
WHL = {"id": "whl", "name": "链接钩子", "type": "webhook", "content": "links"}
PL = {"id": "pl", "name": "拉取", "type": "pull", "content": "records"}
DAY = 86400
T0 = 1_800_000_000.0


def rec(i, **kw):
    return {"id": f"g@chatroom:{i}", "timestamp": 1_700_000_000 + i, "type": "text", "text": f"第{i}条", **kw}


def box_at(name="outbox.db"):
    return Outbox(tmpdir() / name)


def rows(box, sql, *args):
    c = sqlite3.connect(box.path)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def sized(body):
    return len(json.dumps(body, ensure_ascii=False).encode())


def formula(ids):
    return hashlib.sha256(json.dumps({"schema": SCHEMA, "source_id": SRC, "ids": sorted(ids)}, sort_keys=True,
                                     separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def link_formula(urls):
    return hashlib.sha256(json.dumps(sorted(urls), separators=(",", ":")).encode()).hexdigest()


def article(url):
    return {"url": url, "kind": "article", "from": "text"}


# —— 常量、links_mode ——
check("常量照约定", (ob.ENVELOPE_MAX_RECORDS, ob.ENVELOPE_MAX_BYTES, ob.LINKS_MAX, ob.FEED_LIMIT_MAX, ob.KEEP_DONE_DAYS, ob.BACKOFF, ob.GIVE_UP_SEC)
      == (100, 1_000_000, 50, 50, 7, (30, 120, 600, 1800, 3600), 86400))
check("links_mode：前哨一律链接；webhook 看 content；其余不是",
      links_mode(QS) and links_mode({"type": "qianshao"}) and links_mode(WHL) and not links_mode(WH)
      and not links_mode({"type": "webhook"}) and not links_mode(WI) and not links_mode(PL)
      and not links_mode({"type": "pull", "content": "links"}))

# —— push_record ——
src = rec(1, media={"type": "image", "name": "a.jpg", "size": 5, "file": "/Users/x/a.jpg", "url": "/api/media?k=img&p=1", "_ref": {"k": "img", "p": "1"}},
          _secret="内部", links=[article("https://mp.weixin.qq.com/s/aaa")])
pushed = push_record(src)
check("push_record：去掉 media.file、media.url、_ref 和 _ 开头的键，其余原样",
      pushed["media"] == {"type": "image", "name": "a.jpg", "size": 5} and "_secret" not in pushed
      and pushed["links"] == src["links"] and pushed["text"] == "第1条" and pushed["id"] == src["id"])
check("push_record 不改原记录", "file" in src["media"] and "_ref" in src["media"] and "_secret" in src)
check("push_record：没有 media 的记录照常", push_record(rec(2)) == rec(2))

# —— 入队去重 ——
box = box_at()
recs = [rec(i) for i in range(1, 6)]
first = box.enqueue(WI, G, recs, "live", SRC, T0)
check("第一次入队：5 条一批，batch_id 按公式", len(first) == 1 and first[0] == formula([r["id"] for r in recs]), first)
check("同样的记录对同一目的地再入队 → []", box.enqueue(WI, G, recs, "live", SRC, T0 + 1) == [])
check("部分重复：只有新的进批", [r["id"] for r in box.due(T0 + 1)[0]["body"]["records"]] == [r["id"] for r in recs])
more = box.enqueue(WI, G, recs + [rec(6)], "live", SRC, T0 + 2)
check("多一条新的 → 只有新的那条成批", len(more) == 1 and more[0] == formula([rec(6)["id"]]) and box.record_ids(more[0], "wi") == [rec(6)["id"]], more)
other = box.enqueue(WI2, G, recs, "live", SRC, T0 + 3)
check("另一个目的地照样入队，同样的记录同样的 batch_id", other == first, other)
check("同一次传入里重复的 id 只算一次；没有 id 的、不是字典的跳过",
      len(box.enqueue(WH, G, [rec(20), rec(20), {"text": "没 id"}, "x", {"id": 5}], "live", SRC, T0)) == 1
      and box.record_ids(formula([rec(20)["id"]]), "wh") == [rec(20)["id"]])
check("kind 只能是 backfill / live / manual", raises(lambda: box.enqueue(WI, G, [rec(30)], "bogus", SRC, T0), ValueError)
      and all(box.enqueue(WI2, G, [rec(31 + n)], k, SRC, T0) for n, k in enumerate(("backfill", "live", "manual"))))
check("batch_id 与记录顺序无关",
      box_at().enqueue(WI, G, recs, "live", SRC, T0) == box_at().enqueue(WI, G, random.Random(7).sample(recs, 5), "live", SRC, T0)
      == [formula([r["id"] for r in recs])])

# —— 信封 ——
box = box_at()
box.enqueue(WI, G, [rec(1, media={"type": "image", "file": "/x", "url": "/y"}), rec(2)], "backfill", SRC, T0)
d = box.due(T0)[0]
check("信封的键、顺序和值", list(d["body"]) == ["batch_id", "seq", "schema", "source_id", "kind", "group", "records"]
      and d["body"]["schema"] == SCHEMA and d["body"]["source_id"] == SRC and d["body"]["kind"] == "backfill"
      and d["body"]["group"] == {"id": "g1", "name": "情报"} and d["body"]["batch_id"] == d["batch_id"], d["body"])
check("信封里的 seq 就是这行的 seq", d["body"]["seq"] == d["seq"] == rows(box, "SELECT seq FROM batches")[0][0])
check("信封里的记录是推出去的样子（没有 media.file / media.url）", d["body"]["records"][0]["media"] == {"type": "image"})
check("due 的键", set(d) == {"batch_id", "seq", "dest_id", "group_id", "kind", "body", "attempts", "created"}
      and (d["dest_id"], d["group_id"], d["kind"], d["attempts"], d["created"]) == ("wi", "g1", "backfill", 0, T0), d)

def dup_insert():
    c = sqlite3.connect(box.path)
    try:
        c.execute("INSERT INTO batches (batch_id, dest_id, group_id, kind, body, n, created) SELECT batch_id, dest_id, group_id, kind, body, n, created FROM batches")
    finally:
        c.close()


check("(dest_id, batch_id) 唯一：硬插重复的会报错", raises(dup_insert, sqlite3.IntegrityError))

# —— 切批：条数、字节 ——
box = box_at()
ids = box.enqueue(PL, G, [rec(i) for i in range(250)], "backfill", SRC, T0)
check("250 条 → 3 批（100、100、50）", [len(box.record_ids(b, "pl")) for b in ids] == [100, 100, 50], ids)
feed = box.feed_next("pl", 0, 50)["batches"]
check("每批的信封条数和 batch_id 对得上", [len(b["records"]) for b in feed] == [100, 100, 50]
      and all(b["batch_id"] == formula([r["id"] for r in b["records"]]) for b in feed))
check("批次里的记录保持传入顺序，三批接起来就是原顺序", [r["id"] for b in feed for r in b["records"]] == [rec(i)["id"] for i in range(250)])

big = lambda i, kb: rec(i, text="字" * (kb * 1000 // 3))  # 一个汉字 3 字节（ensure_ascii=False），约 kb KB
box = box_at()
ids = box.enqueue(PL, G, [big(1, 600), big(2, 600)], "live", SRC, T0)
b1, b2 = box.feed_next("pl", 0, 50)["batches"]
check("单条 600 KB 的两条 → 2 批（字节上限）", len(ids) == 2 and len(b1["records"]) == len(b2["records"]) == 1 and sized(b1) < 1_000_000, ids)
box = box_at()
ids = box.enqueue(PL, G, [big(i, 100) for i in range(1, 15)], "live", SRC, T0)  # 14 条 × 约 100 KB：每批最多塞 9 条
bodies = box.feed_next("pl", 0, 50)["batches"]
check("字节装得下就尽量装，每批序列化后不超过上限", len(ids) == 2 and [len(b["records"]) for b in bodies] == [9, 5]
      and all(sized(b) <= 1_000_000 for b in bodies), [len(b["records"]) for b in bodies])
check("再多塞一条就会超限（切得不太早）", sized({**bodies[0], "records": bodies[0]["records"] + [bodies[1]["records"][0]]}) > 1_000_000)
# 刚好在边界上：估的大小（信封、两条记录、条间的 ", "，seq 按最宽算）刚好 = 上限就同批，多 1 字节就切开
def estimate(rs):
    return sized({"batch_id": "0" * 64, "seq": 2 ** 63 - 1, "schema": SCHEMA, "source_id": SRC, "kind": "live", "group": {"id": "g1", "name": "情报"},
                  "records": [push_record(r) for r in rs]})
fill = lambda n, i: rec(i, text="a" * n)
n = 1_000_000 - estimate([fill(0, 1), fill(0, 2)])  # 两条各补 n/2 个字节正好顶满
edge = [fill(n // 2, 1), fill(n - n // 2, 2)]
check("刚好顶满上限的两条同批（估的大小 == 上限）", estimate(edge) == 1_000_000 and len(box_at().enqueue(PL, G, edge, "live", SRC, T0)) == 1, estimate(edge))
edge[1] = fill(n - n // 2 + 1, 2)
check("多 1 字节就切成两批", estimate(edge) == 1_000_001 and len(box_at().enqueue(PL, G, edge, "live", SRC, T0)) == 2, estimate(edge))
# 单条本身就超上限：不丢，自己单独一批（接收端愿不愿收是它的事，发出去的结果是 413 → 搁置，界面看得到）
box = box_at()
ids = box.enqueue(PL, G, [rec(1), big(2, 1200), rec(3)], "live", SRC, T0)
bodies = box.feed_next("pl", 0, 50)["batches"]
check("单条超过上限的不丢，单独一批，前后的各自成批", len(ids) == 3 and [len(b["records"]) for b in bodies] == [1, 1, 1]
      and sized(bodies[1]) > 1_000_000 and sized(bodies[0]) < 1_000_000 and bodies[1]["records"][0]["id"] == rec(2)["id"], [sized(b) for b in bodies])
check("单条超限的也进 items（不会再入队）", box.enqueue(PL, G, [big(2, 1200)], "live", SRC, T0) == [])
box = box_at()
check("非 ASCII 按 UTF-8 字节算，不按字符：4 万汉字 ×10 条 = 1.2 MB → 两批",
      len(box.enqueue(PL, G, [rec(i, text="汉" * 40000) for i in range(10)], "live", SRC, T0)) == 2)
check("用最宽的 seq 估算：信封实际大小永远不超过估的", all(sized(b) <= 1_000_000 for b in box.feed_next("pl", 0, 50)["batches"]))

# —— 链接批 ——
box = box_at()
urls = [f"https://mp.weixin.qq.com/s/{i:04d}" for i in range(120)]
recs = [rec(i, links=[article(urls[i])]) for i in range(120)]
ids = box.enqueue(QS, G, recs, "live", SRC, T0)
bodies = [d["body"] for d in box.due(T0)]
check("120 个不同链接 → 3 批（50、50、20）", len(ids) == 3 and sorted(len(box.record_ids(b, "qs")) for b in ids) == [20, 50, 50], ids)
lk = rows(box, "SELECT body, n FROM batches ORDER BY seq")
check("链接批正文的键只有 batch_id、urls；urls 已排序；条数 50/50/20",
      all(list(json.loads(b)) == ["batch_id", "urls"] for b, _ in lk) and [n for _, n in lk] == [50, 50, 20]
      and all(json.loads(b)["urls"] == sorted(json.loads(b)["urls"]) for b, _ in lk))
check("链接批的 batch_id = sha256(排序后 urls 的紧凑 JSON)", all(json.loads(b)["batch_id"] == link_formula(json.loads(b)["urls"]) for b, _ in lk))
check("120 个链接各出现一次，不重不漏", sorted(u for b, _ in lk for u in json.loads(b)["urls"]) == sorted(urls))
check("due 给回的链接批正文就是这两个键", list(bodies[0]) == ["batch_id", "urls"] and bodies[0]["batch_id"] == ids[0])
check("链接批：同样的记录再入队 → []", box.enqueue(QS, G, recs, "live", SRC, T0) == [])
box = box_at()
desc = list(reversed(urls))  # 链接按出现顺序分批，每批里再排序：倒着给，第一批是最后 50 个、批内升序
ids = box.enqueue(QS, G, [rec(i, links=[article(u)]) for i, u in enumerate(desc)], "live", SRC, T0)
lk = [json.loads(b) for (b,) in rows(box, "SELECT body FROM batches ORDER BY seq")]
check("链接批：分批按出现顺序，批内 urls 升序，batch_id 按排序后的算", [x["urls"] for x in lk] == [sorted(desc[:50]), sorted(desc[50:100]), sorted(desc[100:])]
      and [x["batch_id"] for x in lk] == ids == [link_formula(x["urls"]) for x in lk])

box = box_at()
mix = [rec(1, links=[article("https://a/1"), {"url": "https://b/chan", "kind": "channels"}, {"url": "https://c/web", "kind": "web"}, {"url": "https://d/yb", "kind": "yuanbao"}]),
       rec(2),                                              # 没有 links 键
       rec(3, links=[]),                                    # 空
       rec(4, links=[{"url": "https://e/web", "kind": "web"}]),  # 只有非文章链接
       rec(5, links=[article("https://a/1"), article("https://a/5")]),  # 和 1 共用一个链接
       rec(6, links=[{"kind": "article"}, "x", article("")])]  # 坏的
ids = box.enqueue(QS, G, mix, "live", SRC, T0)
body = json.loads(rows(box, "SELECT body FROM batches")[0][0])
check("只取 kind == article 的链接，去重", len(ids) == 1 and body["urls"] == ["https://a/1", "https://a/5"], body)
items = dict(rows(box, "SELECT record_id, batch_id FROM items"))
check("没有文章链接的记录也进 items，batch_id 为空", all(items[rec(i)["id"]] is None for i in (2, 3, 4, 6)) and len(items) == 6, items)
check("有链接的记录指向它的批；record_ids 只给有链接的", items[rec(1)["id"]] == items[rec(5)["id"]] == ids[0]
      and box.record_ids(ids[0], "qs") == [rec(1)["id"], rec(5)["id"]])
check("没链接的记录再入队不会成批", box.enqueue(QS, G, [rec(2), rec(4)], "live", SRC, T0) == [] and len(rows(box, "SELECT 1 FROM batches")) == 1)
check("只有没链接的记录：一个批次都不出", box_at().enqueue(QS, G, [rec(2), rec(3)], "live", SRC, T0) == [])
# 一条记录的链接跨两批：记在最后一批上（它发出去，这条记录才算发完）
box = box_at()
many = rec(1, links=[article(f"https://x/{i:03d}") for i in range(60)])
ids = box.enqueue(QS, G, [many, rec(2, links=[article("https://x/000")])], "live", SRC, T0)
items = dict(rows(box, "SELECT record_id, batch_id FROM items"))
check("链接跨批的记录记在最后一批", len(ids) == 2 and items[many["id"]] == ids[1] and items[rec(2)["id"]] == ids[0], (ids, items))
# 同一批链接在两次入队里撞了：batch_id 一样（重发无害），不重复建批
box = box_at()
check("两次入队撞到同一个链接批：第二次不再建批，记录照样登记",
      len(box.enqueue(QS, G, [rec(1, links=[article("https://same/1")])], "live", SRC, T0)) == 1
      and box.enqueue(QS, G, [rec(2, links=[article("https://same/1")])], "live", SRC, T0) == []
      and len(rows(box, "SELECT 1 FROM batches")) == 1 and len(rows(box, "SELECT 1 FROM items")) == 2)

lr = [rec(1, links=[article("https://l/1")])]
b = box_at(); b.enqueue(WHL, G, lr, "live", SRC, T0)
check("链接型 webhook → 只有 batch_id、urls", list(b.due(T0)[0]["body"]) == ["batch_id", "urls"])
b = box_at(); b.enqueue(WH, G, lr, "live", SRC, T0)
check("记录型 webhook → 信封", "records" in b.due(T0)[0]["body"])
b = box_at(); b.enqueue({**PL, "content": "links"}, G, lr, "live", SRC, T0)
check("拉取口一律记录批，哪怕 content 写了 links", "records" in b.feed_next("pl", 0, 50)["batches"][0])

# —— due ——
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0 + 1)
box.enqueue(WH, G, [rec(1)], "live", SRC, T0 + 2)
box.enqueue(PL, G, [rec(1)], "live", SRC, T0 + 3)
box.enqueue(WI, G, [rec(3)], "live", SRC, T0 + 4)
got = box.due(T0 + 10)
check("每个推送型目的地只给 seq 最小的一批；pull 不出现",
      [(d["dest_id"], [r["id"] for r in d["body"]["records"]]) for d in got] == [("wi", [rec(1)["id"]]), ("wh", [rec(1)["id"]])], got)
first = got[0]
box.begin(first["batch_id"], "wi")
check("开始发（sending）之后，该目的地给下一批", [(d["dest_id"], d["body"]["records"][0]["id"]) for d in box.due(T0 + 10)] == [("wi", rec(2)["id"]), ("wh", rec(1)["id"])])
box.mark_sent(first["batch_id"], "wi", {"batch_id": first["batch_id"], "total": 1}, T0 + 11)
check("发出去的不再出现", box.due(T0 + 12)[0]["body"]["records"][0]["id"] == rec(2)["id"])
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
bid = box.due(T0)[0]["batch_id"]
box.mark_failed(bid, "wi", "连接失败", T0, None)
check("退避中的批次到点才给", box.due(T0 + 29) == [] and len(box.due(T0 + 30)) == 1)

# —— mark_failed：退避、Retry-After、永久、满一天 ——
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
bid = box.due(T0)[0]["batch_id"]
steps = []
for n in range(6):
    box.begin(bid, "wi")
    state = box.mark_failed(bid, "wi", f"第{n + 1}次", T0 + 1000 * n)
    steps.append((state, rows(box, "SELECT next_at - ?, attempts, last_error, status FROM batches", T0 + 1000 * n)[0]))
check("第 1–6 次失败：下次时间依次 +30/+120/+600/+1800/+3600/+3600，仍是 pending",
      [(s[1][0], s[1][1], s[0], s[1][3]) for s in steps] == [(30, 1, "pending", "pending"), (120, 2, "pending", "pending"), (600, 3, "pending", "pending"),
                                                           (1800, 4, "pending", "pending"), (3600, 5, "pending", "pending"), (3600, 6, "pending", "pending")], steps)
check("失败原因记下来", steps[2][1][2] == "第3次")

box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
bid = box.due(T0)[0]["batch_id"]
check("retry_after=90：取 max(90, 退避)", box.mark_failed(bid, "wi", "429", T0, retry_after=90) == "pending"
      and rows(box, "SELECT next_at FROM batches")[0][0] == T0 + 90)
box.mark_failed(bid, "wi", "429", T0, retry_after=10)  # 第 2 次，退避 120 > 10
check("retry_after 比退避短，用退避", rows(box, "SELECT next_at FROM batches")[0][0] == T0 + 120)
check("retry_after=0 / None 当没有", box.mark_failed(bid, "wi", "x", T0, retry_after=0) == "pending" and rows(box, "SELECT next_at FROM batches")[0][0] == T0 + 600)
check("永久失败 → parked，原因留着，不再到点", box.mark_failed(bid, "wi", "令牌不对", T0, permanent=True) == "parked"
      and rows(box, "SELECT status, last_error FROM batches")[0] == ("parked", "令牌不对") and box.due(T0 + 10 ** 7) == [])
check("搁置的不会被后到的失败复活", box.mark_failed(bid, "wi", "又失败", T0) == "parked" and rows(box, "SELECT status FROM batches")[0][0] == "parked")
check("没有这一批 → KeyError", raises(lambda: box.mark_failed("nope", "wi", "x", T0), KeyError))

box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
bid = box.due(T0)[0]["batch_id"]
check("建了两天才第一次失败 → 还是 pending（24 小时从第一次失败算，不从建批算）", box.mark_failed(bid, "wi", "连接失败", T0 + 2 * DAY) == "pending"
      and rows(box, "SELECT first_failed_at FROM batches")[0][0] == T0 + 2 * DAY, rows(box, "SELECT status, first_failed_at FROM batches"))
check("从第一次失败起满 86400 秒再失败 → parked；差一秒还是 pending",
      box.mark_failed(bid, "wi", "超时", T0 + 3 * DAY - 1) == "pending" and box.mark_failed(bid, "wi", "超时", T0 + 3 * DAY) == "parked")
check("满一天搁置的也算好下次时间（第 3 次失败退避 600 秒；发送线程按它挂起目的地）", rows(box, "SELECT next_at FROM batches")[0][0] == T0 + 3 * DAY + 600)
box.retry(bid, "wi")
check("retry 清掉第一次失败的时间", rows(box, "SELECT first_failed_at, attempts, next_at FROM batches")[0] == (None, 0, 0))
check("重试后再失败：从这次重新算一天", box.mark_failed(bid, "wi", "x", T0 + 10 * DAY) == "pending" and box.mark_failed(bid, "wi", "x", T0 + 11 * DAY - 1) == "pending")
box.mark_sent(bid, "wi", {}, T0 + 11 * DAY)
check("发出去也清掉第一次失败的时间", rows(box, "SELECT status, first_failed_at FROM batches")[0] == ("sent", None))
box = box_at()
bid = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
check("Retry-After 封顶 3600 秒（对方写 100 万秒也只等 1 小时）", box.mark_failed(bid, "wi", "429", T0, retry_after=10 ** 6) == "pending"
      and rows(box, "SELECT next_at FROM batches")[0][0] == T0 + 3600, rows(box, "SELECT next_at - ? FROM batches", T0))

# —— begin / mark_sent / retry / discard / sent_recent / status ——
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0 + 1)
box.enqueue(WI, G, [rec(3)], "live", SRC, T0 + 2)
all_ids = [r[0] for r in rows(box, "SELECT batch_id FROM batches ORDER BY seq")]
b1, b2, b3 = all_ids
box.begin(b1, "wi")
check("begin → sending", rows(box, "SELECT status FROM batches WHERE batch_id = ?", b1)[0][0] == "sending")
receipt = {"batch_id": b1, "total": 1, "accepted": 1, "status": "accepted", "imported": 1, "echo": "x" * 500_000}
box.mark_sent(b1, "wi", receipt, T0 + 5)
row = rows(box, "SELECT status, receipt FROM batches WHERE batch_id = ?", b1)[0]
check("mark_sent → sent，回执只存 batch_id、total、status 三项（对方回多大都不照存）", row[0] == "sent"
      and json.loads(row[1]) == {"batch_id": b1, "total": 1, "status": "accepted"}, row[:1] + (row[1][:200],))
check("sent_recent：窗口内发出的批数", box.sent_recent("wi", T0 + 6) == 1 and box.sent_recent("wi", T0 + 65) == 0 and box.sent_recent("wi", T0 + 64) == 1
      and box.sent_recent("wi", T0 + 65, window=100) == 1 and box.sent_recent("wh", T0 + 6) == 0)
box.mark_failed(b2, "wi", "坏了", T0, permanent=True)
st = box.status("wi")
check("status：排队的、搁置的（带原因、条数、建批时间）、最后发出时间",
      st["queued"] == 1 and st["parked"] == [{"batch_id": b2, "seq": 2, "count": 1, "reason": "坏了", "created": T0 + 1}]
      and st["last_sent"] == "2027-01-15 16:00:05", st)
check("status：没发过的目的地 last_sent 是 None，没挂起 hold 是 None", box.status("zzz") == {"queued": 0, "parked": [], "last_sent": None, "hold": None}, box.status("zzz"))
check("retry：只有搁置的能重试（pending 的不行、重试过的不行）", box.retry(b3, "wi") is False and box.retry(b2, "wi") is True and box.retry(b2, "wi") is False
      and rows(box, "SELECT status, next_at, attempts FROM batches WHERE batch_id = ?", b2)[0] == ("pending", 0, 0))
check("重试之后 due 给它", [d["batch_id"] for d in box.due(T0)][0] == b2)
box.mark_failed(b2, "wi", "又坏", T0, permanent=True)
check("discard：只有搁置的能丢；丢了不再出现、记录不会再入队",
      box.discard(b3, "wi") is False and box.discard(b2, "wi") is True and box.discard(b2, "wi") is False
      and rows(box, "SELECT status FROM batches WHERE batch_id = ?", b2)[0][0] == "discarded"
      and box.enqueue(WI, G, [rec(2)], "live", SRC, T0 + 9) == [] and box.status("wi")["parked"] == [])
check("别的目的地的同名批不受影响", box.retry(b2, "wh") is False and box.discard(b2, "wh") is False)

# —— 重开：sending → pending ——
path = tmpdir() / "outbox.db"
box = Outbox(path)
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0)
b1, b2 = [r[0] for r in rows(box, "SELECT batch_id FROM batches ORDER BY seq")]
box.begin(b1, "wi"); box.mark_sent(b1, "wi", {}, T0); box.begin(b2, "wi")
box.enqueue(WI, G, [rec(3)], "live", SRC, T0)
check("重开前一批在 sending、一批已发", [r[0] for r in rows(box, "SELECT status FROM batches ORDER BY seq")] == ["sent", "sending", "pending"])
box = Outbox(path)
check("重开 Outbox：sending 变回 pending，别的状态不动", [r[0] for r in rows(box, "SELECT status FROM batches ORDER BY seq")] == ["sent", "pending", "pending"])
check("重开后数据都在，已入队的不重入", box.enqueue(WI, G, [rec(1), rec(2), rec(3)], "live", SRC, T0) == [] and box.due(T0)[0]["batch_id"] == b2)

# —— feed_next / ack ——
box = box_at()
box.enqueue({"id": "pl2", "name": "第二个拉取", "type": "pull"}, G, [rec(i) for i in range(5)], "live", SRC, T0 - 1)  # seq 最小：ack 按 seq 切的话会误伤它
box.enqueue(PL, G, [rec(i) for i in range(5)], "live", SRC, T0)
box.enqueue(PL, G, [rec(i) for i in range(5, 10)], "live", SRC, T0 + 1)
box.enqueue(PL, G, [rec(i) for i in range(10, 15)], "live", SRC, T0 + 2)
seqs = [r[0] for r in rows(box, "SELECT seq FROM batches WHERE dest_id = 'pl' ORDER BY seq")]
f = box.feed_next("pl", 0, 2)
check("feed_next：按 seq 给 limit 批，has_more，next_after 是给出的最后一批的 seq",
      [b["seq"] for b in f["batches"]] == seqs[:2] and f["has_more"] is True and f["next_after"] == seqs[1], f)
f2 = box.feed_next("pl", f["next_after"], 2)
check("feed_next：after 之后的，最后一页 has_more=False", [b["seq"] for b in f2["batches"]] == seqs[2:] and f2["has_more"] is False and f2["next_after"] == seqs[2])
check("feed_next：没有更多时 next_after 原样给回 after", box.feed_next("pl", seqs[2], 10) == {"batches": [], "next_after": seqs[2], "has_more": False})
check("feed_next：只看这个目的地", {b["seq"] for b in box.feed_next("pl2", 0, 50)["batches"]}.isdisjoint(seqs))
check("feed_next：没确认的再取还是同一个 batch_id", [b["batch_id"] for b in box.feed_next("pl", 0, 50)["batches"]] == [b["batch_id"] for b in f["batches"] + f2["batches"]])
other_seq = rows(box, "SELECT seq FROM batches WHERE dest_id = 'pl2'")[0][0]
acked = box.ack("pl", T0 + 10, through_seq=seqs[1])
check("ack through_seq：确认到这个 seq（含）为止，返回确认的 batch_id", acked == [b["batch_id"] for b in f["batches"]], acked)
check("ack 只动这个目的地的：另一个目的地的批次还在", [b["seq"] for b in box.feed_next("pl2", 0, 50)["batches"]] == [other_seq])
check("确认过的不再给，没确认的还是同一批", [b["seq"] for b in box.feed_next("pl", 0, 50)["batches"]] == seqs[2:])
check("再 ack 同样的 → []", box.ack("pl", T0 + 11, through_seq=seqs[1]) == [])
check("ack 的 seq 属于别的目的地：什么都不动", box.ack("pl", T0 + 11, through_seq=0) == [] and box.ack("pl2", T0 + 11, batch_ids=[f2["batches"][0]["batch_id"]]) == []
      and len(box.feed_next("pl2", 0, 50)["batches"]) == 1)
third = f2["batches"][0]["batch_id"]
check("ack batch_ids：按 id 确认；不认识的 id 忽略", box.ack("pl", T0 + 12, batch_ids=[third, "不存在"]) == [third])
check("什么条件都不给 → 什么都不确认", box.ack("pl", T0 + 12) == [] and len(box.feed_next("pl", 0, 50)["batches"]) == 0 and len(box.feed_next("pl2", 0, 50)["batches"]) == 1)
check("确认后状态是 acked，status 的最后发出时间有了", rows(box, "SELECT status FROM batches WHERE batch_id = ?", third)[0][0] == "acked" and box.status("pl")["last_sent"] is not None
      and box.status("pl")["queued"] == 0)
box = box_at()
box.enqueue(PL, G, [rec(i) for i in range(900)], "live", SRC, T0)  # 9 批
check("limit 夹在 1–50：500 → 9 批全给（上限 50）；0 / 负数按 1", len(box.feed_next("pl", 0, 500)["batches"]) == 9
      and len(box.feed_next("pl", 0, 0)["batches"]) == 1 and len(box.feed_next("pl", 0, -3)["batches"]) == 1)
box = box_at()
for n in range(55):
    box.enqueue(PL, G, [rec(n)], "live", SRC, T0 + n)
f = box.feed_next("pl", 0, 500)
check("limit=500 按 50 给，还有更多", len(f["batches"]) == 50 and f["has_more"] is True and f["next_after"] == f["batches"][-1]["seq"])
box.ack("pl", T0, through_seq=f["next_after"])
check("ack 完这 50 批，剩下 5 批", len(box.feed_next("pl", 0, 500)["batches"]) == 5)
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
bid = box.due(T0)[0]["batch_id"]
box.begin(bid, "wi")
check("ack 只确认 pending 的：sending 的不动", box.ack("wi", T0, through_seq=10 ** 9) == [])
box.mark_failed(bid, "wi", "x", T0, permanent=True)
check("ack 只确认 pending 的：parked 的不动", box.ack("wi", T0, through_seq=10 ** 9) == [])

# —— prune ——
box = box_at()
NOW = T0 + 30 * DAY
for n, dest in enumerate((WI, WI, PL, PL, WI, WH)):
    box.enqueue(dest, G, [rec(n)], "live", SRC, T0 + n)
a, b, c, d, e, f = [r[0] for r in rows(box, "SELECT batch_id FROM batches ORDER BY seq")]
box.begin(a, "wi"); box.mark_sent(a, "wi", {}, NOW - 8 * DAY)  # 8 天前发的
box.begin(b, "wi"); box.mark_sent(b, "wi", {}, NOW - 6 * DAY)  # 6 天前发的
box.ack("pl", NOW - 8 * DAY, batch_ids=[c]); box.ack("pl", NOW - 6 * DAY, batch_ids=[d])
box.mark_failed(e, "wi", "x", NOW - 8 * DAY, permanent=True); box.discard(e, "wi", now=NOW - 8 * DAY)
box.run_log("poll", SRC, "x@chatroom", 3, 10, "", NOW - 8 * DAY)
box.run_log("poll", SRC, "x@chatroom", 4, 10, "", NOW - 6 * DAY)
box.prune(NOW)
check("prune：删 8 天前已发 / 已确认 / 已丢弃的，留 6 天前的和没发完的（f 建了 30 天也还是 pending）",
      [r[0] for r in rows(box, "SELECT batch_id FROM batches ORDER BY seq")] == [b, d, f])
check("prune：items 留着（记录不会再入队）", len(rows(box, "SELECT 1 FROM items")) == 6
      and box.enqueue(WI, G, [rec(0), rec(4)], "live", SRC, NOW) == [] and box.enqueue(PL, G, [rec(2)], "live", SRC, NOW) == [])
check("prune：7 天前的运行记录删掉，留 6 天前的", [r["count"] for r in box.runs()] == [4])
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
x = box.due(T0)[0]; box.begin(x["batch_id"], "wi"); box.mark_sent(x["batch_id"], "wi", {}, T0)
box.prune(T0 + 8 * DAY)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0 + 9 * DAY)
check("prune：seq 不回头（最大 seq 的批次删了，下一批也是新的 seq）", box.due(T0 + 9 * DAY)[0]["seq"] == 2 and box.due(T0 + 9 * DAY)[0]["body"]["seq"] == 2)

# —— 权限 ——
old = os.umask(0)  # 不靠 umask 碰巧收紧：库文件必须自己带 600
try:
    box = box_at("sub/outbox.db")
    box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
    held = sqlite3.connect(box.path)  # 留一个连接开着，-wal、-shm 才不会被关库时清掉
    held.execute("SELECT count(*) FROM batches").fetchone()
    names = [box.path.name + s for s in ("", "-wal", "-shm")]
    modes = {n: oct((box.path.parent / n).stat().st_mode & 0o777) if (box.path.parent / n).exists() else None for n in names}
    mode = held.execute("PRAGMA journal_mode").fetchone()[0]
    held.close()
finally:
    os.umask(old)
check("库文件和 -wal、-shm 权限都是 600（umask 0 也一样）", set(modes.values()) == {"0o600"} and len(modes) == 3, modes)
check("WAL 模式", mode == "wal", mode)
check("建在不存在的子目录里也行", box.path.exists())

# —— 回填任务 ——
box = box_at()
jid = box.job_create("g1", 1_700_000_000, True, T0)
j = box.job(jid)
check("job_create：新任务在 scanning，字段齐全", j == {"id": jid, "group_id": "g1", "start_ts": 1_700_000_000, "then_run": True, "state": "scanning",
                                                   "chats": [], "total": 0, "queued": 0, "zip": "", "error": "", "created": T0}, j)
check("scanning 的任务算在跑", [x["id"] for x in box.jobs_active()] == [jid])
box.job_save(jid, state="running", chats=[{"id": "a@chatroom", "name": "群", "count": 3, "done": 0}], total=3)
j = box.job(jid)
check("job_save：chats 存成 JSON 列表，读回来是列表", j["state"] == "running" and j["chats"] == [{"id": "a@chatroom", "name": "群", "count": 3, "done": 0}] and j["total"] == 3, j)
check("running 的在 jobs_active 里", [x["id"] for x in box.jobs_active()] == [jid])
box.job_save(jid, queued=2, zip="/tmp/x.zip", error="一个会话失败")
j = box.job(jid)
check("job_save：queued、zip、error", (j["queued"], j["zip"], j["error"], j["state"]) == (2, "/tmp/x.zip", "一个会话失败", "running"), j)
box.job_save(jid, state="ready")
check("ready 的也算 active", [x["id"] for x in box.jobs_active()] == [jid])
box.job_save(jid, state="done")
check("state=done 之后 jobs_active 没有它，job() 还查得到", box.jobs_active() == [] and box.job(jid)["state"] == "done")
j2 = box.job_create("g1", None, False, T0 + 5)
j3 = box.job_create("g2", None, False, T0 + 6)
check("job_for_group：这个组最新的一个；start_ts 可以是空、then_run 是 bool", box.job_for_group("g1")["id"] == j2 and box.job_for_group("g1")["start_ts"] is None
      and box.job_for_group("g1")["then_run"] is False and box.job_for_group("g2")["id"] == j3 and box.job_for_group("zzz") is None)
box.job_save(j2, state="cancelled"); box.job_save(j3, state="failed")
check("cancelled / failed 不算 active", box.jobs_active() == [])
box.job_save(j2, state="scanning"); box.job_save(jid, state="running")
check("jobs_active 按 id 排", [x["id"] for x in box.jobs_active()] == [jid, j2])
check("job() 查不到的任务是 None", box.job(9999) is None)
check("job_save 认不得的字段 → ValueError，不动库", raises(lambda: box.job_save(jid, bogus=1), ValueError) and raises(lambda: box.job_save(jid, state="done", group_id="x"), ValueError)
      and box.job(jid)["state"] == "running" and box.job(jid)["group_id"] == "g1")
check("任务跨重开还在", Outbox(box.path).job(jid)["state"] == "running" and len(Outbox(box.path).jobs_active()) == 2)

# —— 运行记录 ——
box = box_at()
box.run_log("poll", SRC, "a@chatroom", 3, 120, "", T0)
box.run_log("push", SRC, "b@chatroom", 0, 5, "连接失败", T0 + 1)
box.run_log("poll", SRC, "c@chatroom", 1, 7, now=T0 + 2)
rs = box.runs()
check("runs：新的在前，字段齐全", [r["chat"] for r in rs] == ["c@chatroom", "b@chatroom", "a@chatroom"] and rs[1] == {"id": rs[1]["id"], "time": T0 + 1, "kind": "push",
      "source_id": SRC, "chat": "b@chatroom", "count": 0, "ms": 5, "error": "连接失败"}, rs)
check("runs(limit)", len(box.runs(2)) == 2 and len(box.runs(limit=1)) == 1 and len(box.runs()) == 3)
box = box_at()
box.run_log("poll", SRC, "a@chatroom", 1, 7)
check("run_log 的 now 缺省取当前时间，error 缺省为空", abs(box.runs()[0]["time"] - time.time()) < 60 and box.runs()[0]["error"] == "")

# —— 事务：入队中途出错，什么都不留 ——
box = box_at()
check("入队中途出错（有条记录序列化不了）→ 抛出来，一条都没进 items / batches",
      raises(lambda: box.enqueue(WI, G, [rec(1), rec(2, text=b"bytes can not be serialized"), rec(3)], "live", SRC, T0), TypeError)
      and rows(box, "SELECT COUNT(*) FROM items")[0][0] == 0 and rows(box, "SELECT COUNT(*) FROM batches")[0][0] == 0)
check("出错之后同样的好记录还能入队（游标没动，下一轮重来）", len(box.enqueue(WI, G, [rec(1), rec(2), rec(3)], "live", SRC, T0)) == 1)
# —— 多线程、多个对象同时入队有重叠的记录：每条只进一个批次 ——
box = box_at()
box2 = Outbox(box.path)  # 同一个文件的第二个对象：两把锁互不认识，靠库里的写事务挡
errors = []
def worker(which, lo):
    try:
        which.enqueue(WI, G, [rec(i) for i in range(lo, lo + 50)], "live", SRC, T0)
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e))
ts = [threading.Thread(target=worker, args=(b, n * 10)) for n, b in enumerate((box, box2) * 6)]  # 12 个窗口：[0,50) [10,60) … [110,160)
[t.start() for t in ts]; [t.join() for t in ts]
sent = [r["id"] for (b,) in rows(box, "SELECT body FROM batches") for r in json.loads(b)["records"]]
check("12 个线程、两个对象同时入队有重叠的记录：没有报错，160 条每条只在一个批次里", not errors and len(sent) == 160 == len(set(sent))
      and rows(box, "SELECT COUNT(*) FROM items")[0][0] == 160, (errors, len(sent), len(set(sent))))
check("另开一个 Outbox 对象再入队同样的：[]", Outbox(box.path).enqueue(WI, G, [rec(i) for i in range(160)], "live", SRC, T0) == [])


# —— 控制台用的查：按号取一批（batch）、一条记录记在哪一批（item_batch）；删目的地时丢掉它还没发完的批次（drop_dest） ——
box = box_at()
b1 = box.enqueue(WI, G, [rec(1), rec(2)], "live", SRC, T0)[0]
b2 = box.enqueue(WI, {"id": "g2", "name": "别的组"}, [rec(3)], "manual", SRC, T0 + 1)[0]
got = box.batch(b1, "wi")
check("batch：按 batch_id + 目的地取一批的状态、组、种类、条数、原因、建批时间、失败次数、下次时间（不带正文）",
      got == {"batch_id": b1, "seq": got["seq"], "dest_id": "wi", "group_id": "g1", "kind": "live", "status": "pending", "n": 2,
              "last_error": "", "created": T0, "attempts": 0, "next_at": 0} and box.batch(b2, "wi")["group_id"] == "g2", got)
full = box.batch(b1, "wi", body=True)
check("batch(body=True)：多带解析好的正文，和 due 给的一样", full["body"] == box.due(T0)[0]["body"] and {k: v for k, v in full.items() if k != "body"} == got, full)
check("TAIPEI 引自 wechat_records（不另写一份）", ob.TAIPEI is __import__("wechat_records").TAIPEI)
check("batch：没有这一批（别的目的地、乱写的号）→ None", box.batch(b1, "wh") is None and box.batch("x" * 64, "wi") is None)
box.mark_failed(b2, "wi", "令牌不对", T0 + 2, permanent=True)
check("batch：搁置的带原因", (box.batch(b2, "wi")["status"], box.batch(b2, "wi")["last_error"]) == ("parked", "令牌不对"), box.batch(b2, "wi"))
lk = box.enqueue(QS, G, [rec(5, links=[{"url": "https://mp.weixin.qq.com/s/a", "kind": "article"}]), rec(6)], "live", SRC, T0)[0]
check("item_batch：入过队的给 (True, 它记在的 batch_id)；链接型目的地没文章链接的给 (True, None)；没入过的 (False, None)",
      box.item_batch("wi", "g@chatroom:1") == (True, b1) and box.item_batch("qs", "g@chatroom:5") == (True, lk)
      and box.item_batch("qs", "g@chatroom:6") == (True, None) and box.item_batch("wi", "g@chatroom:5") == (False, None)
      and box.item_batch("wh", "g@chatroom:1") == (False, None),
      [box.item_batch(*a) for a in (("wi", "g@chatroom:1"), ("qs", "g@chatroom:5"), ("qs", "g@chatroom:6"), ("wi", "g@chatroom:5"))])
# 回填数「还没进过发件流的」：一个目的地一窗问一次（不是每条开一次连接）
check("queued：这些 id 里对这个目的地入过队的（链接型没文章链接、只登记的也算）；没入过的、别的目的地的不算；空列表是空集",
      box.queued("wi", ["g@chatroom:1", "g@chatroom:2", "g@chatroom:5", "nope"]) == {"g@chatroom:1", "g@chatroom:2"}
      and box.queued("qs", ["g@chatroom:5", "g@chatroom:6", "g@chatroom:1"]) == {"g@chatroom:5", "g@chatroom:6"}
      and box.queued("wh", ["g@chatroom:1"]) == set() and box.queued("wi", []) == set(),
      [box.queued("wi", ["g@chatroom:1", "g@chatroom:2", "g@chatroom:5", "nope"]), box.queued("qs", ["g@chatroom:5", "g@chatroom:6", "g@chatroom:1"])])
many = ["g@chatroom:%d" % n for n in range(2500)]
check("queued：几千个 id 也行（分块问，不超过 SQLite 的变量个数上限），重复的 id 不碍事",
      box.queued("wi", many + many) == {"g@chatroom:1", "g@chatroom:2", "g@chatroom:3"}, len(box.queued("wi", many)))
b4 = box.enqueue(WI, G, [rec(7)], "live", SRC, T0 + 3)[0]
box.begin(b4, "wi")  # 正在发的
b5 = box.enqueue(WI, G, [rec(8)], "live", SRC, T0 + 4)[0]
box.mark_sent(b5, "wi", {}, T0 + 5)  # 发完的不动
other = box.enqueue(WH, G, [rec(1)], "live", SRC, T0)[0]
dropped = box.drop_dest("wi", T0 + 10)
check("drop_dest：这个目的地排队的、正在发的、搁置的都改成丢弃，按 seq 返回 batch_id 和组",
      dropped == [{"batch_id": b1, "group_id": "g1"}, {"batch_id": b2, "group_id": "g2"}, {"batch_id": b4, "group_id": "g1"}]
      and [box.batch(b, "wi")["status"] for b in (b1, b2, b4, b5)] == ["discarded", "discarded", "discarded", "sent"], dropped)
check("drop_dest：之后 due、status 里都没有它；别的目的地不动；再丢一次是空的",
      not [d for d in box.due(T0 + 99999) if d["dest_id"] == "wi"] and box.status("wi")["queued"] == 0 and box.status("wi")["parked"] == []
      and box.batch(other, "wh")["status"] == "pending" and box.drop_dest("wi", T0 + 11) == [], box.status("wi"))
check("drop_dest：丢弃的按发完的一样 7 天后清（done_at 记的是丢的时候）", rows(box, "SELECT done_at FROM batches WHERE batch_id = ? AND dest_id = 'wi'", b1)[0][0] == T0 + 10)
box.hold("wh", 0, "令牌不对", True)
box.drop_dest("wh", T0 + 12)
check("drop_dest：目的地的挂起一起去掉", "wh" not in box.holds(), box.holds())

# —— 目的地挂起（hold / release / holds）：发送线程按目的地记「不早于」，到点前 due 不给这个目的地 ——
box = box_at()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0)
box.enqueue(WH, G, [rec(3)], "live", SRC, T0)
check("一开始没有挂起", box.holds() == {} and box.status("wi")["hold"] is None)
box.hold("wi", T0 + 100, "对方出错（HTTP 503）", False)
check("挂起到 until：之前 due 不给这个目的地（它后面的批次也不给），别的目的地照给",
      [d["dest_id"] for d in box.due(T0 + 99)] == ["wh"] and [d["dest_id"] for d in box.due(T0 + 100)] == ["wi", "wh"], box.due(T0 + 99))
check("holds：{目的地: {until, reason, permanent}}", box.holds() == {"wi": {"until": T0 + 100, "reason": "对方出错（HTTP 503）", "permanent": False}}, box.holds())
check("status 带 hold（没过期的）", box.status("wi")["hold"] == {"until": T0 + 100, "reason": "对方出错（HTTP 503）", "permanent": False}, box.status("wi"))
box.hold("wi", 0, "令牌不对：到目的地里点「更新令牌」，然后「全部重试」", True)
check("再挂一次覆盖原来的；永久挂起多久以后都不给", "wi" not in [d["dest_id"] for d in box.due(T0 + 10 ** 7)]
      and box.holds()["wi"]["permanent"] is True and len(box.holds()) == 1)
check("永久挂起：status 的 hold 里看得到原因", box.status("wi")["hold"]["reason"].startswith("令牌不对") and box.status("wi")["hold"]["permanent"] is True)
box.release("wi")
check("release：照常给，holds 空了", [d["dest_id"] for d in box.due(T0)] == ["wi", "wh"] and box.holds() == {})
check("release 没挂起的目的地不出错", box.release("zzz") is None)
box.hold("wi", 1.0, "早就过期了", False)
check("过期的挂起：due 照给，status 里不算挂起", "wi" in [d["dest_id"] for d in box.due(T0)] and box.status("wi")["hold"] is None)
box.hold("wi", 0, "令牌不对", True)
b_wi = [r[0] for r in rows(box, "SELECT batch_id FROM batches WHERE dest_id = 'wi' ORDER BY seq")]
box.mark_failed(b_wi[0], "wi", "令牌不对", T0, permanent=True)
check("单批 retry 也解除这个目的地的挂起（用户改好了才会点重试）", box.retry(b_wi[0], "wi") is True and box.holds() == {}, box.holds())

# retry_all：搁置的全部放回 pending、重置计时、解除挂起；退避中的也马上到点
box = box_at()
ids = [box.enqueue(WI, G, [rec(i)], "live", SRC, T0 + i)[0] for i in range(4)]
box.mark_failed(ids[0], "wi", "令牌不对", T0 + 10, permanent=True)
box.mark_failed(ids[1], "wi", "对方不收这批（HTTP 422）", T0 + 10, permanent=True)
box.mark_failed(ids[2], "wi", "连接失败", T0 + 10)
box.hold("wi", 0, "令牌不对", True)
ow = box.enqueue(WH, G, [rec(9)], "live", SRC, T0)[0]
box.mark_failed(ow, "wh", "x", T0, permanent=True)
box.hold("wh", 0, "x", True)
back = box.retry_all("wi")
check("retry_all：这个目的地搁置的都放回 pending，按 seq 返回 batch_id 和组", back == [{"batch_id": ids[0], "group_id": "g1"}, {"batch_id": ids[1], "group_id": "g1"}], back)
check("retry_all：失败次数、下次时间、第一次失败时间都清零（退避中的也马上到点）",
      rows(box, "SELECT status, attempts, next_at, first_failed_at FROM batches WHERE dest_id = 'wi' ORDER BY seq") == [("pending", 0, 0, None)] * 4,
      rows(box, "SELECT status, attempts, next_at, first_failed_at FROM batches WHERE dest_id = 'wi' ORDER BY seq"))
check("retry_all：只解除这个目的地的挂起，别的目的地不动", list(box.holds()) == ["wh"] and box.batch(ow, "wh")["status"] == "parked")
check("retry_all：没有搁置的 → []", box.retry_all("wi") == [])
# discard_all：搁置的、排队的都丢弃（记录不再入队），正在发的不动，解除挂起
box = box_at()
ids = [box.enqueue(WI, G, [rec(i)], "live", SRC, T0 + i)[0] for i in range(4)]
box.mark_failed(ids[0], "wi", "令牌不对", T0, permanent=True)
box.begin(ids[3], "wi")
box.hold("wi", 0, "令牌不对", True)
ow = box.enqueue(WH, G, [rec(9)], "live", SRC, T0)[0]
gone = box.discard_all("wi", T0 + 50)
check("discard_all：搁置的、排队的改成丢弃，按 seq 返回 batch_id 和组；正在发的不动",
      gone == [{"batch_id": b, "group_id": "g1"} for b in ids[:3]]
      and [box.batch(b, "wi")["status"] for b in ids] == ["discarded", "discarded", "discarded", "sending"], gone)
check("discard_all：挂起解除，丢弃的 done_at 是丢的时候，记录不会再入队，别的目的地不动",
      box.holds() == {} and rows(box, "SELECT DISTINCT done_at FROM batches WHERE status = 'discarded'") == [(T0 + 50,)]
      and box.enqueue(WI, G, [rec(0), rec(1)], "live", SRC, T0 + 60) == [] and box.batch(ow, "wh")["status"] == "pending")
check("discard_all：没有可丢的 → []", box.discard_all("wh2", T0) == [])

# —— 卡在 sending 的批次（mark_failed 出错、线程死了）：超过 10 分钟放回 pending ——
box = box_at()
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
b = box.enqueue(WH, G, [rec(2)], "live", SRC, T0)[0]
box.begin(a, "wi", now=T0)
box.begin(b, "wh", now=T0 + 500)
check("reset_sending：sending 超过 10 分钟的放回 pending，返回放回了几批；没超过的不动",
      box.reset_sending(T0 + 700) == 1 and (box.batch(a, "wi")["status"], box.batch(b, "wh")["status"]) == ("pending", "sending"))
check("reset_sending：放回的照常到点", a in [d["batch_id"] for d in box.due(T0 + 700)] and box.reset_sending(T0 + 700) == 0)

# —— 链接批撞上已丢弃的同一批：重开成 pending（不然新消息的链接永远发不出去） ——
box = box_at()
[lb] = box.enqueue(QS, G, [rec(1, links=[article("https://same/x")])], "live", SRC, T0)
box.mark_failed(lb, "qs", "对方不收这批（HTTP 400）", T0 + 1, permanent=True)
box.discard(lb, "qs", T0 + 2)
again = box.enqueue(QS, G, [rec(2, links=[article("https://same/x")])], "live", SRC, T0 + 3)
got = box.batch(lb, "qs")
check("撞上已丢弃的链接批：重开成 pending，算这次新建的批，计时清零", again == [lb] and (got["status"], got["attempts"], got["next_at"], got["last_error"]) == ("pending", 0, 0, "")
      and lb in [d["batch_id"] for d in box.due(T0 + 3)] and box.item_batch("qs", rec(2)["id"]) == (True, lb), (again, got))
[sb] = box.enqueue(QS, G, [rec(3, links=[article("https://sent/y")])], "live", SRC, T0)
box.begin(sb, "qs"); box.mark_sent(sb, "qs", {}, T0 + 1)
check("撞上已发出的链接批：不重开（发过了），也不算新建", box.enqueue(QS, G, [rec(4, links=[article("https://sent/y")])], "live", SRC, T0 + 2) == []
      and box.batch(sb, "qs")["status"] == "sent")

# —— status 只读要的列：不读搁置批次的正文（1500 批搁置时一次要 1.5 秒，页面每 1.5 秒问一次） ——
box = box_at()
for i in range(3):
    x = box.enqueue(WI, G, [rec(i, text="字" * 1000)], "live", SRC, T0)[0]
    box.mark_failed(x, "wi", "对方不收这批（HTTP 413）", T0, permanent=True)
traced, real_connect = [], sqlite3.connect


def tracing(*a, **kw):
    conn = real_connect(*a, **kw)
    conn.set_trace_callback(traced.append)
    return conn


sqlite3.connect = tracing
try:
    st = box.status("wi")
finally:
    sqlite3.connect = real_connect
check("status：不 SELECT *、不读 body", traced and not [q for q in traced if "SELECT *" in q or "body" in q], traced)
check("status：搁置的三批照样都在", len(st["parked"]) == 3 and set(st["parked"][0]) == {"batch_id", "seq", "count", "reason", "created"}, st)
plans = []
for q in [q for q in traced if q.lstrip().upper().startswith("SELECT")]:
    c = sqlite3.connect(box.path)
    plans.append((q, " ".join(r[-1] for r in c.execute("EXPLAIN QUERY PLAN " + q.replace("?", "'wi'")))))
    c.close()
check("status：每个查询都只走覆盖索引，不碰表里的行（正文在行里，排在它后面的列要顺着溢出页读过去）",
      plans and all("COVERING INDEX" in p or "PRIMARY KEY" in p for _, p in plans), plans)

traced.clear()
sqlite3.connect = tracing
try:
    box.due(T0)
finally:
    sqlite3.connect = real_connect
c = sqlite3.connect(box.path)
due_plan = [" ".join(r[-1] for r in c.execute("EXPLAIN QUERY PLAN " + q.replace("?", "0"))) for q in traced if q.lstrip().upper().startswith("SELECT")]
c.close()
check("due（每 2 秒一次）：找哪些批到点只走覆盖索引，只有选中的那几批才读行（积压 1500 批时不用每轮顺着溢出页读一遍）",
      due_plan and "COVERING INDEX batches_due" in due_plan[0] and "USING INDEX batches" not in due_plan[0]
      and not re.search(r"SCAN batches(?! USING)", due_plan[0]), due_plan)

# —— prune(now, retention_days)：保留期设了的话，过期没发出去的（拉取口排队的、搁置的）也删 ——
box = box_at()
NOW = T0 + 100 * DAY
old_pull = box.enqueue(PL, G, [rec(1)], "live", SRC, T0)[0]
new_pull = box.enqueue(PL, G, [rec(2)], "live", SRC, NOW - DAY)[0]
old_push = box.enqueue(WI, G, [rec(3)], "live", SRC, T0)[0]
old_park = box.enqueue(WI, G, [rec(4)], "live", SRC, T0)[0]
new_park = box.enqueue(WH, G, [rec(5)], "live", SRC, NOW - DAY)[0]
box.mark_failed(old_park, "wi", "x", T0, permanent=True)
box.mark_failed(new_park, "wh", "x", NOW, permanent=True)
alive = lambda: sorted(r[0] for r in rows(box, "SELECT batch_id || '@' || dest_id FROM batches"))
before = alive()
check("prune 不给保留期 / 保留期 0（一直留）：没发出去的一批都不删，返回 0", box.prune(NOW) == 0 and box.prune(NOW, None) == 0 and box.prune(NOW, 0) == 0 and alive() == before)
check("prune 保留期 30 天：删过期的拉取口排队批、过期的搁置批，返回删了几批",
      box.prune(NOW, 30) == 2 and alive() == sorted([new_pull + "@pl", old_push + "@wi", new_park + "@wh"]), alive())
check("prune：没发出去就过期删掉的，「已入队」登记一起删——回填、「发到…」还能重新放进来（Ruling 9）",
      len(box.enqueue(PL, G, [rec(1)], "live", SRC, NOW)) == 1 and len(box.enqueue(WI, G, [rec(4)], "live", SRC, NOW)) == 1)
check("prune：还活着的批次的登记不动（不会重复入队）", box.enqueue(PL, G, [rec(2)], "live", SRC, NOW) == [] and box.enqueue(WH, G, [rec(5)], "live", SRC, NOW) == [])

# —— 旧库（没有 first_failed_at / sending_at / holds）打开时补上 ——
path = tmpdir() / "outbox.db"
c = sqlite3.connect(path)
c.executescript("""CREATE TABLE batches (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, dest_id TEXT NOT NULL, group_id TEXT NOT NULL,
    kind TEXT NOT NULL, body TEXT NOT NULL, n INTEGER NOT NULL, pull INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '', created REAL NOT NULL, done_at REAL,
    UNIQUE (dest_id, batch_id));
INSERT INTO batches (batch_id, dest_id, group_id, kind, body, n, created) VALUES ('old', 'wi', 'g1', 'live', '{"batch_id": "old"}', 1, 1.0);""")
c.commit(); c.close()
os.chmod(path, 0o600)
old = Outbox(path)
check("旧库打开：补上新列和挂起表，旧批次照常失败、挂起、到点", old.mark_failed("old", "wi", "x", T0) == "pending"
      and rows(old, "SELECT first_failed_at FROM batches")[0][0] == T0 and old.hold("wi", 0, "x", True) is None and old.holds()["wi"]["permanent"] is True
      and old.release("wi") is None and old.due(T0 + 30)[0]["batch_id"] == "old")

summary()
