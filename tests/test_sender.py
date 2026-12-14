"""发送线程单测：到点的批次推给目的地，结果记回发件流和收件箱（发出 / 稍后重试 / 搁置），一个目的地出错不挡别的，
前哨链接网关每分钟 20 批，目的地已删，手动 send_now，一个目的地同一时刻只发一批，线程不因出错而死。
发件流用真 Outbox（临时目录），目的地、收件箱是假的（不碰网络、钥匙串），记录全是造的。

用法：.venv/bin/python tests/test_sender.py
"""
import os, sqlite3, sys, threading, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ["HOME"] = str(HOME)
os.environ["XDG_CONFIG_HOME"] = str(HOME / "config")

import wechat_sender as ws
from wechat_destinations import DestinationError, PushError
from wechat_outbox import TAIPEI, TIME_FMT, Outbox

SRC = "wechat-0123456789ab"
G = {"id": "g1", "name": "情报"}
WI = {"id": "wi", "name": "导入", "type": "weimporter", "content": "records"}
WH = {"id": "wh", "name": "钩子", "type": "webhook", "content": "records"}
QS = {"id": "qs", "name": "前哨", "type": "qianshao", "content": "links"}
T0 = 1_800_000_000.0
RESULT_KEYS = {"id", "name", "ok", "detail", "time", "state"}


def rec(i, **kw):
    return {"id": f"g@chatroom:{i}", "timestamp": 1_700_000_000 + i, "type": "text", "text": f"第{i}条", **kw}


def link_rec(i):
    return rec(i, links=[{"url": f"https://mp.weixin.qq.com/s/L{i}", "kind": "article", "from": "text"}])


class Dests:
    """假的 DestinationStore：get 找不到抛 DestinationError；push 按目的地 id 走 behavior（缺省成功，回执对得上这一批）。"""

    def __init__(self, dests):
        self.rows = {d["id"]: d for d in dests}
        self.behavior = {}
        self.calls = []  # (dest_id, batch_id)

    def get(self, dest_id):
        if dest_id not in self.rows:
            raise DestinationError("没有这个目的地")
        return dict(self.rows[dest_id])

    def push(self, dest, body):
        self.calls.append((dest["id"], body["batch_id"]))
        fn = self.behavior.get(dest["id"])
        if fn is not None:
            return fn(dest, body)
        return {"batch_id": body["batch_id"]}


class Inbox:
    def __init__(self):
        self.calls = []

    def record_delivery(self, msg_ids, group_id, results):
        self.calls.append({"ids": list(msg_ids), "group": group_id, "results": [dict(r) for r in results]})


def fail(reason="对方出错（HTTP 500）", permanent=False, retry_after=None, wide=False):
    def push(dest, body):
        raise PushError(reason, permanent=permanent, retry_after=retry_after, dest_wide=wide)
    return push


def boom(dest, body):
    raise RuntimeError("secret-token-xyz")


def make(dests=(WI, WH), inbox=True, retention=None):
    box = Outbox(tmpdir() / "outbox.db")
    ds = Dests(dests)
    ib = Inbox() if inbox else None
    logs, alerts = [], []
    sender = ws.Sender(box, ds, ib, log=lambda kind, text: logs.append((kind, text)), alert=lambda text, key: alerts.append((text, key)),
                       retention=retention)
    return box, ds, ib, sender, logs, alerts


def rows(box, sql, *args):
    c = sqlite3.connect(box.path)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def state(box, dest_id, batch_id=None):
    sql = "SELECT status, attempts, next_at, last_error FROM batches WHERE dest_id = ?" + (" AND batch_id = ?" if batch_id else "") + " ORDER BY seq"
    return rows(box, sql, dest_id, *([batch_id] if batch_id else []))


def stamp(now):
    return datetime.fromtimestamp(now, TAIPEI).strftime(TIME_FMT)


# —— 常量 ——
check("常量照约定", (ws.QIANSHAO_PER_MIN, ws.TICK) == (20, 2), (ws.QIANSHAO_PER_MIN, ws.TICK))

# —— 成功 ——
box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1), rec(2)], "live", SRC, T0)
body = box.due(T0)[0]["body"]
check("没有到点的批次：step 返回 0，什么都不发", make()[3].step(T0) == 0)
n = sender.step(T0 + 5)
check("成功：step 返回 1，push 收到的就是这一批的信封", n == 1 and ds.calls == [("wi", bid)], (n, ds.calls))
check("成功：发件流里这批是 sent，回执记下了", state(box, "wi")[0][0] == "sent" and bid in rows(box, "SELECT receipt FROM batches")[0][0], state(box, "wi"))
check("成功：不再排队，最后发出时间有了", box.status("wi")["queued"] == 0 and box.status("wi")["last_sent"] == stamp(T0 + 5), box.status("wi"))
check("成功：收件箱写一次 state=sent，记录 id 是这批的", len(ib.calls) == 1 and ib.calls[0]["ids"] == [rec(1)["id"], rec(2)["id"]] and ib.calls[0]["group"] == "g1", ib.calls)
r = ib.calls[0]["results"][0]
check("成功：结果的键、值（id、名字、ok、台北时间、state）", set(r) == RESULT_KEYS and (r["id"], r["name"], r["ok"], r["state"], r["time"]) == ("wi", "导入", True, "sent", stamp(T0 + 5)) and r["detail"], r)
check("成功：记一条 sent 活动，没有搁置提醒", [k for k, _ in logs] == ["sent"] and not alerts, (logs, alerts))
check("发完的不再发", sender.step(T0 + 10) == 0 and len(ds.calls) == 1)

# —— 回填批的成功不刷活动，失败要记 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "backfill", SRC, T0)
sender.step(T0)
check("回填批发出：收件箱照写，活动里不记（一次回填几千批会把别的活动挤掉）", len(ib.calls) == 1 and not logs, (ib.calls, logs))

# —— 没有收件箱、日志、提醒也能跑 ——
box = Outbox(tmpdir() / "outbox.db")
ds = Dests([WI])
bare = ws.Sender(box, ds)
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
check("不接收件箱 / 日志 / 提醒：照发", bare.step(T0) == 1 and state(box, "wi")[0][0] == "sent")
box.enqueue(WI, G, [rec(2)], "live", SRC, T0)
ds.behavior["wi"] = fail(permanent=True)
check("不接提醒：搁置也不报错", bare.step(T0) == 1 and state(box, "wi")[1][0] == "parked")

# —— 永久失败：搁置 ——
box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
ds.behavior["wi"] = fail("令牌不对", permanent=True)
check("永久失败：step 返回 1", sender.step(T0) == 1)
check("永久失败：搁置，原因记下，失败次数 1", state(box, "wi")[0][0] == "parked" and state(box, "wi")[0][3] == "令牌不对" and state(box, "wi")[0][1] == 1, state(box, "wi"))
check("永久失败：收件箱写 state=failed、ok=False、带原因", len(ib.calls) == 1 and ib.calls[0]["results"][0]["state"] == "failed"
      and ib.calls[0]["results"][0]["ok"] is False and ib.calls[0]["results"][0]["detail"] == "令牌不对", ib.calls)
check("永久失败：提醒一次，key = (\"park\", dest_id)，文字有目的地名和原因",
      len(alerts) == 1 and alerts[0][1] == ("park", "wi") and "导入" in alerts[0][0] and "令牌不对" in alerts[0][0], alerts)
check("永久失败：记一条 error 活动", [k for k, _ in logs] == ["error"] and "令牌不对" in logs[0][1], logs)
check("搁置的不再重发", sender.step(T0 + 100000) == 0 and len(ds.calls) == 1)

# —— 暂时失败：按退避等，不写收件箱 ——
box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
ds.behavior["wi"] = fail(retry_after=90)
sender.step(T0)
st = state(box, "wi")[0]
check("429 带 Retry-After 90：仍是 pending，next_at ≥ now+90，失败次数 1", st[0] == "pending" and st[2] >= T0 + 90 and st[1] == 1, st)
check("重试中：收件箱不写（保持 queued），不提醒，只记一条 error 活动", not ib.calls and not alerts and [k for k, _ in logs] == ["error"], (ib.calls, alerts, logs))
check("等待期里不重发", sender.step(T0 + 89) == 0 and len(ds.calls) == 1)
ds.behavior["wi"] = None
check("到点重发，成功后收件箱只写这一次、state=sent", sender.step(T0 + 90) == 1 and len(ds.calls) == 2 and len(ib.calls) == 1
      and ib.calls[0]["results"][0]["state"] == "sent" and state(box, "wi")[0][0] == "sent", (ds.calls, ib.calls))

box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
ds.behavior["wi"] = fail()
sender.step(T0)
check("5xx 没有 Retry-After：按退避第一档 30 秒", state(box, "wi")[0][2] == T0 + 30, state(box, "wi"))
sender.step(T0 + 30)
check("再失败一次：退避第二档 120 秒", state(box, "wi")[0][2] == T0 + 30 + 120 and state(box, "wi")[0][1] == 2, state(box, "wi"))

# —— 满 24 小时搁置：从第一次失败算 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0)
ds.behavior["wi"] = fail()
W = T0 + 2 * 86400
sender.step(W)
check("建批两天后才第一次失败（睡醒了网还没好）：不搁置，按退避等", state(box, "wi")[0][0] == "pending" and not alerts and not ib.calls, state(box, "wi"))
sender.step(W + 86400)
check("从第一次失败起满 24 小时：可重试的失败也搁置，收件箱写 failed，提醒一次",
      state(box, "wi")[0][0] == "parked" and ib.calls[0]["results"][0]["state"] == "failed" and len(alerts) == 1, (state(box, "wi"), ib.calls, alerts))
n = len(ds.calls)
check("满一天搁置之后：目的地照样按这批的下次时间挂起，后面的批次不马上接着撞", sender.step(W + 86401) == 0 and len(ds.calls) == n
      and sender.step(state(box, "wi")[0][2]) == 1 and len(ds.calls) == n + 1, (ds.calls, state(box, "wi")))

# —— 一个目的地一直失败，不影响另一个 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)  # 失败的先入队，seq 小，排在前面
box.enqueue(WH, G, [rec(2)], "live", SRC, T0)
ds.behavior["wi"] = fail("对方出错（HTTP 500）")
check("一个目的地 500：另一个这一轮照样发出，step 返回 2", sender.step(T0) == 2, ds.calls)
check("失败的退避，成功的 sent", state(box, "wi")[0][0] == "pending" and state(box, "wh")[0][0] == "sent")
box.enqueue(WH, G, [rec(3)], "live", SRC, T0 + 1)
sender.step(T0 + 1)
check("失败的还在退避期，另一个新批次照样发出", state(box, "wh")[1][0] == "sent" and state(box, "wi")[0][1] == 1)
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WH, G, [rec(2)], "live", SRC, T0)
ds.behavior["wi"] = boom
check("一个目的地 push 抛任意异常：另一个照样发出", sender.step(T0) == 2 and state(box, "wh")[0][0] == "sent", state(box, "wh"))

# —— 只是这一批不收（422）：搁置这一批，后面的照发；暂时失败：挂起整个目的地到下次时间，后面的不插队 ——
box, ds, ib, sender, logs, alerts = make()
ids = [box.enqueue(WI, G, [rec(i)], "live", SRC, T0 + i)[0] for i in (1, 2, 3)]
ds.behavior["wi"] = fail("对方不收这批（HTTP 422）", permanent=True)
sender.step(T0 + 10)
check("这一批不收：只搁置这一批，目的地不挂起", state(box, "wi")[0][0] == "parked" and box.holds() == {}, box.holds())
ds.behavior["wi"] = fail()
sender.step(T0 + 11)
ds.behavior["wi"] = None
check("暂时失败：目的地挂起到这批的下次时间（30 秒），这期间后面的批次也不发", sender.step(T0 + 12) == 0 and sender.step(T0 + 40) == 0
      and box.holds()["wi"] == {"until": T0 + 41, "reason": "对方出错（HTTP 500）", "permanent": False}, (box.holds(), state(box, "wi")))
sender.step(T0 + 41)
sender.step(T0 + 42)
check("到点：先重发退避的那批，再发后面的；发出去挂起就解除", [s[0] for s in state(box, "wi")] == ["parked", "sent", "sent"] and box.holds() == {}
      and [c[1] for c in ds.calls[-2:]] == ids[1:], (state(box, "wi"), box.holds()))

# —— push 抛任意异常：不抛出来，按非永久失败处理，不泄露异常信息 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
ds.behavior["wi"] = boom
check("push 抛 RuntimeError：step 不抛", raises(lambda: sender.step(T0), Exception) is False)
st = state(box, "wi")[0]
check("按非永久失败处理：pending、失败 1 次、退避 30 秒", st[0] == "pending" and st[1] == 1 and st[2] == T0 + 30, st)
check("原因只写异常类型，不带异常信息", st[3] == "发送出错：RuntimeError" and "secret-token-xyz" not in st[3], st)
check("活动里记了，也不带异常信息；收件箱没写", logs and all("secret-token-xyz" not in t for _, t in logs) and not ib.calls, (logs, ib.calls))
check("挂过一次之后好了还能发", ds.behavior.update(wi=None) is None and sender.step(T0 + 30) == 1 and state(box, "wi")[0][0] == "sent")

# —— 前哨链接网关：每分钟 20 批 ——
box, ds, ib, sender, logs, alerts = make((QS, WI))
box.enqueue(QS, G, [link_rec(i) for i in range(1050)], "backfill", SRC, T0)  # 1050 个链接 = 21 批
check("1050 个文章链接是 21 批", len(state(box, "qs")) == 21, len(state(box, "qs")))
sent = 0
for i in range(30):  # 同一分钟里一直 step
    sent += sender.step(T0 + i)
check("前哨第 21 批在同一分钟里不发：只发了 20 批", sent == 20 and len(ds.calls) == 20 and box.sent_recent("qs", T0 + 30) == 20, (sent, len(ds.calls)))
check("没发的那批还是 pending、没动过", [s[0] for s in state(box, "qs")].count("pending") == 1 and state(box, "qs")[-1][1] == 0, state(box, "qs")[-1])
check("跳过不记活动、不报错、收件箱只写了发出的 20 批", len(ib.calls) == 20 and not alerts, (len(ib.calls), alerts))
check("过了这一分钟：第 21 批发出", sender.step(T0 + 61) == 1 and state(box, "qs")[-1][0] == "sent")

box, ds, ib, sender, logs, alerts = make((QS, WI))
box.enqueue(QS, G, [link_rec(i) for i in range(1050)], "backfill", SRC, T0)
box.enqueue(WI, G, [rec(i) for i in range(2500)], "backfill", SRC, T0)  # 25 批
for i in range(30):
    sender.step(T0 + i)
check("前哨限速只管前哨：别的目的地同一分钟发了 25 批", len([c for c in ds.calls if c[0] == "wi"]) == 25 and len([c for c in ds.calls if c[0] == "qs"]) == 20)

# —— 目的地已删 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WH, G, [rec(2)], "live", SRC, T0)
del ds.rows["wi"]
check("目的地已删：step 不抛，别的目的地照发", raises(lambda: sender.step(T0), Exception) is False and state(box, "wh")[0][0] == "sent")
check("目的地已删：搁置、原因「目的地已删除」，没推过", state(box, "wi")[0][0] == "parked" and state(box, "wi")[0][3] == "目的地已删除" and not [c for c in ds.calls if c[0] == "wi"], state(box, "wi"))
failed = [c for c in ib.calls if c["results"][0]["id"] == "wi"]
check("目的地已删：收件箱写 failed 带原因，提醒一次", len(failed) == 1 and failed[0]["results"][0]["state"] == "failed" and failed[0]["results"][0]["detail"] == "目的地已删除"
      and [a[1] for a in alerts] == [("park", "wi")], (ib.calls, alerts))
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
sender.step(T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0 + 1)
del ds.rows["wi"]
sender.step(T0 + 1)
check("见过名字的目的地删了：收件箱里还用原来的名字", ib.calls[-1]["results"][0]["name"] == "导入", ib.calls[-1])

# —— 收件箱出错不拖垮发送 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WH, G, [rec(2)], "live", SRC, T0)


def bad_inbox(*a):
    raise sqlite3.OperationalError("database is locked")


ib.record_delivery = bad_inbox
check("收件箱写不进去：step 不抛，批次照样记发出，别的目的地照发，活动里记一条",
      sender.step(T0) == 2 and state(box, "wi")[0][0] == "sent" and state(box, "wh")[0][0] == "sent" and any(k == "error" for k, _ in logs), (state(box, "wi"), logs))
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)


def bad_log(kind, text):
    raise RuntimeError("日志坏了")


sender2 = ws.Sender(box, ds, ib, log=bad_log, alert=bad_log)
ds.behavior["wi"] = fail(permanent=True)
check("日志 / 提醒回调抛错：不影响发送", sender2.step(T0) == 1 and state(box, "wi")[0][0] == "parked" and len(ib.calls) == 1)

# —— send_now ——
box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1)], "manual", SRC, T0)
res = sender.send_now("wi", [bid], T0 + 1)
check("send_now：立刻发，返回结果", res["ok"] is True and res["state"] == "sent" and set(res) == RESULT_KEYS and (res["id"], res["name"], res["time"]) == ("wi", "导入", stamp(T0 + 1)), res)
check("send_now：发件流 sent，收件箱写 sent", state(box, "wi")[0][0] == "sent" and len(ib.calls) == 1 and ib.calls[0]["results"][0]["state"] == "sent", ib.calls)
check("send_now 再发同一批：不重推，回「已发出」", sender.send_now("wi", [bid], T0 + 2)["state"] == "sent" and len(ds.calls) == 1 and len(ib.calls) == 1)

box, ds, ib, sender, logs, alerts = make()
old = box.enqueue(WI, G, [rec(1)], "backfill", SRC, T0)[0]  # 前面压着一批回填
mine = box.enqueue(WI, G, [rec(2)], "manual", SRC, T0 + 1)[0]
res = sender.send_now("wi", [mine], T0 + 2)
check("send_now：前面压着别的批次也直接发这一批，别的不动", res["state"] == "sent" and ds.calls == [("wi", mine)]
      and [s[0] for s in state(box, "wi")] == ["pending", "sent"], (res, ds.calls, state(box, "wi")))
box, ds, ib, sender, logs, alerts = make()
a = box.enqueue(WI, G, [rec(1)], "manual", SRC, T0)[0]
b = box.enqueue(WI, G, [rec(2)], "manual", SRC, T0)[0]
res = sender.send_now("wi", [a, b], T0)
check("send_now 多批：都发，合成一个结果", res["state"] == "sent" and res["ok"] is True and len(ds.calls) == 2 and len(ib.calls) == 2, (res, ds.calls))

box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1)], "manual", SRC, T0)
ds.behavior["wi"] = fail("对方出错（HTTP 500）")
res = sender.send_now("wi", [bid], T0)
check("send_now 暂时失败：ok=False、state=queued、原因和等多久都写出来，收件箱不写",
      res["ok"] is False and res["state"] == "queued" and "对方出错（HTTP 500）" in res["detail"] and "30 秒" in res["detail"] and not ib.calls, res)
ds.behavior["wi"] = None
res = sender.send_now("wi", [bid], T0 + 1)
check("send_now 不看退避：等待期里手动发，立刻发出", res["state"] == "sent" and state(box, "wi")[0][0] == "sent", res)

box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1)], "manual", SRC, T0)
ds.behavior["wi"] = fail("令牌不对", permanent=True)
res = sender.send_now("wi", [bid], T0)
check("send_now 永久失败：ok=False、state=failed、原因，收件箱写 failed，提醒", (res["ok"], res["state"], res["detail"]) == (False, "failed", "令牌不对")
      and ib.calls[0]["results"][0]["state"] == "failed" and len(alerts) == 1, (res, ib.calls, alerts))
res = sender.send_now("wi", [bid], T0 + 1)
check("send_now 搁置的批次：不重发，回原因（要去设置里重试）", res["state"] == "failed" and res["ok"] is False and "令牌不对" in res["detail"] and len(ds.calls) == 1, res)
res = sender.send_now("wi", ["不存在的批次"], T0)
check("send_now 没有这一批：ok=False、state=failed，不抛", res["ok"] is False and res["state"] == "failed" and set(res) == RESULT_KEYS, res)
check("send_now 一批都没给：ok=False，不抛", sender.send_now("wi", [], T0)["ok"] is False)

box, ds, ib, sender, logs, alerts = make()
[bid] = box.enqueue(WI, G, [rec(1)], "manual", SRC, T0)
del ds.rows["wi"]
res = sender.send_now("wi", [bid], T0)
check("send_now 目的地已删：搁置、failed、不抛", (res["ok"], res["state"], res["detail"]) == (False, "failed", "目的地已删除") and state(box, "wi")[0][0] == "parked", res)

box, ds, ib, sender, logs, alerts = make((QS, WI))
box.enqueue(QS, G, [link_rec(i) for i in range(1000)], "backfill", SRC, T0)  # 20 批
for i in range(25):
    sender.step(T0 + i)
[bid] = box.enqueue(QS, G, [link_rec(5000)], "manual", SRC, T0 + 30)
res = sender.send_now("qs", [bid], T0 + 31)
check("send_now 遇到前哨这一分钟发满：不推，state=queued、ok=True，批次还在排队", res["state"] == "queued" and res["ok"] is True and len(ds.calls) == 20
      and state(box, "qs", bid)[0][0] == "pending", (res, len(ds.calls)))
check("过了这一分钟，step 把它发出去", sender.step(T0 + 100) == 1 and state(box, "qs", bid)[0][0] == "sent")

# —— 一个目的地同一时刻只发一批 ——
box, ds, ib, sender, logs, alerts = make()
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
b = box.enqueue(WI, G, [rec(2)], "live", SRC, T0)[0]
entered, release = threading.Event(), threading.Event()
live = {"now": 0, "max": 0}
guard = threading.Lock()


def slow(dest, body):
    with guard:
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
    entered.set()
    release.wait(10)
    with guard:
        live["now"] -= 1
    return {"batch_id": body["batch_id"]}


ds.behavior["wi"] = slow
t1 = threading.Thread(target=sender.step, args=(T0,))
t1.start()
check("在发的时候开始了", entered.wait(5))
check("这批还在发：另一次 step 不碰这个目的地（不重发、不发下一批）", sender.step(T0) == 0 and len(ds.calls) == 1, ds.calls)
out = []
t2 = threading.Thread(target=lambda: out.append(sender.send_now("wi", [b], T0)))
t2.start()
t2.join(0.3)
check("send_now 同一个目的地：等在发的这批发完，不并发", t2.is_alive() and len(ds.calls) == 1, ds.calls)
release.set()
t1.join(5)
t2.join(5)
check("放开之后：先发完第一批，再发 send_now 要的那批；任何时候最多一批在发",
      not t1.is_alive() and not t2.is_alive() and live["max"] == 1 and [c[1] for c in ds.calls] == [a, b] and out and out[0]["state"] == "sent", (ds.calls, live, out))

box, ds, ib, sender, logs, alerts = make()
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
entered.clear()
release.clear()
ds.behavior["wi"] = slow
t1 = threading.Thread(target=sender.step, args=(T0,))
t1.start()
entered.wait(5)
box.enqueue(WH, G, [rec(2)], "live", SRC, T0)
check("一个目的地在发的时候，别的目的地照发", sender.step(T0) == 1 and state(box, "wh")[0][0] == "sent")
release.set()
t1.join(5)

# step 拿到快照之后被手动发走的批次，不再重发
box, ds, ib, sender, logs, alerts = make((WI, WH))
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
real_due = box.due


def due_then_manual(now):
    got = real_due(now)
    box.due = real_due
    sender.send_now("wi", [a], now)  # 快照拿到之后、step 抢到锁之前，手动发走了
    return got


box.due = due_then_manual
check("step 的快照过期（批次已被手动发走）：不重发", sender.step(T0) == 0 and len(ds.calls) == 1, ds.calls)

# —— 发送线程 ——
real_tick = ws.TICK
ws.TICK = 0.05
try:
    box, ds, ib, sender, logs, alerts = make()
    [bid] = box.enqueue(WI, G, [rec(1)], "live", SRC, time.time() - 1)
    sender.start()
    first = sender._thread
    sender.start()
    check("start 两次也只有一个线程，是守护线程", sender._thread is first and first.is_alive() and first.daemon)
    deadline = time.time() + 5
    while time.time() < deadline and not (state(box, "wi")[0][0] == "sent" and ib.calls):  # 先标发出、后写收件箱，两样都等
        time.sleep(0.02)
    check("线程自己把到点的批次发出去", state(box, "wi")[0][0] == "sent" and ib.calls and ib.calls[0]["results"][0]["state"] == "sent", state(box, "wi"))
    sender.stop()
    check("stop：线程停了", not first.is_alive())
    sender.stop()
    check("stop 两次不出错", True)

    # 线程里 step 抛（库临时读不了）：线程不死，下一轮接着发
    box, ds, ib, sender, logs, alerts = make()
    box.enqueue(WI, G, [rec(1)], "live", SRC, time.time() - 1)
    real_due = box.due
    calls = {"n": 0}

    def flaky(now):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_due(now)

    box.due = flaky
    sender.start()
    deadline = time.time() + 5
    while time.time() < deadline and state(box, "wi")[0][0] != "sent":
        time.sleep(0.02)
    check("线程里 step 抛了两次：线程没死，之后照发，活动里记了错", state(box, "wi")[0][0] == "sent" and calls["n"] >= 3 and any(k == "error" for k, _ in logs), (calls, logs))
    sender.stop()

    # 停了之后可以再开
    box.enqueue(WI, G, [rec(2)], "live", SRC, time.time() - 1)
    box.due = real_due
    sender.start()
    deadline = time.time() + 5
    while time.time() < deadline and state(box, "wi")[-1][0] != "sent":
        time.sleep(0.02)
    check("stop 之后再 start：接着发", state(box, "wi")[-1][0] == "sent")
    sender.stop()
finally:
    ws.TICK = real_tick

# —— 最终评审修复：目的地级退避、挂起、限流日志、各发各的、定时维护 ——
def storm(behavior, seconds, batches=50, start=T0):
    box, ds, ib, sender, logs, alerts = make()
    for i in range(batches):
        box.enqueue(WI, G, [rec(i)], "backfill", SRC, T0)
    ds.behavior["wi"] = behavior
    t = start
    while t < start + seconds:
        sender.step(t)
        t += 2
    return box, ds, ib, sender, logs, alerts


box, ds, ib, sender, logs, alerts = storm(fail("对方出错（HTTP 503）"), 600)
check("FD1：503 十分钟（每 2 秒一轮、50 批排队）：只推 3 次（0、30、150 秒），都是同一批，没有搁置",
      len(ds.calls) == 3 and len({c[1] for c in ds.calls}) == 1 and box.status("wi")["queued"] == 50 and box.status("wi")["parked"] == [], (len(ds.calls), box.status("wi")))
check("FD1：同一目的地同样的失败 10 分钟只记一条活动", [k for k, _ in logs] == ["error"], logs)
sender.step(T0 + 750)
check("FD1：过了 10 分钟再失败，再记一条", [k for k, _ in logs] == ["error", "error"], logs)
box, ds, ib, sender, logs, alerts = storm(fail("对方限流（HTTP 429）", retry_after=60), 60)
check("FD1：429 Retry-After 60：这一分钟只推 1 次", len(ds.calls) == 1 and box.holds()["wi"]["until"] == T0 + 60, (len(ds.calls), box.holds()))
box, ds, ib, sender, logs, alerts = storm(fail("令牌不对", permanent=True, wide=True), 600)
st = box.status("wi")
check("FD1：401（目的地级）十分钟：只推 1 次，搁置这一批、目的地永久挂起，后面 49 批还在排队（不一批批搁置）",
      len(ds.calls) == 1 and len(st["parked"]) == 1 and st["queued"] == 49 and st["hold"]["permanent"] is True, (len(ds.calls), st))
check("FD1：挂起的原因告诉人怎么办（更新令牌，然后全部重试）", "更新令牌" in st["hold"]["reason"] and "全部重试" in st["hold"]["reason"], st["hold"])
check("FD1：收件箱只记了搁置的那一批失败；提醒一次、活动一条，提醒里也说怎么办", len(ib.calls) == 1 and len(alerts) == 1 and "更新令牌" in alerts[0][0]
      and alerts[0][1] == ("park", "wi") and [k for k, _ in logs] == ["error"], (ib.calls, alerts, logs))
ds.behavior["wi"] = None
back = box.retry_all("wi")
sent = sum(sender.step(T0 + 600 + i) for i in range(60))
check("FD1：「全部重试」之后照常发：50 批都发出去", len(back) == 1 and sent == 50 and box.status("wi")["queued"] == 0 and box.status("wi")["parked"] == [], (sent, box.status("wi")))
box, ds, ib, sender, logs, alerts = make()
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
b = box.enqueue(WI, G, [rec(2)], "live", SRC, T0)[0]
c = box.enqueue(WI, G, [rec(3)], "live", SRC, T0)[0]
ds.behavior["wi"] = fail("令牌不对", permanent=True, wide=True)
sender.step(T0)
ds.behavior["wi"] = None
res = sender.send_now("wi", [c], T0 + 1)
check("FD1：永久挂起时手动发送照样发（用户点的）；发出去就解除挂起，排队的接着发", res["state"] == "sent" and box.holds() == {}
      and sender.step(T0 + 2) == 1 and box.batch(b, "wi")["status"] == "sent", (res, box.holds()))
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1)], "live", SRC, T0)
box.enqueue(WI, G, [rec(2)], "live", SRC, T0)
del ds.rows["wi"]
sender.step(T0)
check("FD1：目的地已删除：搁置这一批并永久挂起，不再一批批搁置", [s[0] for s in state(box, "wi")] == ["parked", "pending"] and box.holds()["wi"]["permanent"] is True
      and sender.step(T0 + 10 ** 6) == 0, (state(box, "wi"), box.holds()))
box, ds, ib, sender, logs, alerts = make()
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]


def dropped_then_fail(dest, body):
    box.drop_dest("wi", T0)  # 发到一半，目的地被删了（它的批次连同正在发的都丢弃）
    raise PushError("对方出错（HTTP 503）", permanent=False)


ds.behavior["wi"] = dropped_then_fail
sender.step(T0)
check("发到一半批次被丢弃了，之后失败：不再挂起目的地、不写收件箱、不记活动，批次还是丢弃", box.holds() == {} and not ib.calls and not logs and not alerts
      and box.batch(a, "wi")["status"] == "discarded", (box.holds(), ib.calls, logs))
# FD2：睡了两天醒来，网断 30 秒：积压的一批都不搁置
box, ds, ib, sender, logs, alerts = make()
for i in range(50):
    box.enqueue(WI, G, [rec(i)], "live", SRC, T0)
up = {"on": False}
ds.behavior["wi"] = lambda d, body: {"batch_id": body["batch_id"]} if up["on"] else (_ for _ in ()).throw(PushError("连接失败", permanent=False))
t = T0 + 2 * 86400
for _ in range(15):
    sender.step(t)
    t += 2
up["on"] = True
for _ in range(60):
    sender.step(t)
    t += 2
check("FD2：建批两天后醒来、断网 30 秒：一批都没搁置，之后全发出去", box.status("wi")["parked"] == [] and box.status("wi")["queued"] == 0, box.status("wi"))

# FD1：慢的目的地不挡别的（发送线程里每个目的地各开一个线程发）
real_tick = ws.TICK
ws.TICK = 0.05
try:
    box, ds, ib, sender, logs, alerts = make()
    gate = threading.Event()
    stuck = threading.Event()

    def hang(dest, body):
        stuck.set()
        gate.wait(10)
        return {"batch_id": body["batch_id"]}

    ds.behavior["wi"] = hang
    box.enqueue(WI, G, [rec(0)], "live", SRC, time.time() - 1)
    for i in range(1, 6):
        box.enqueue(WH, G, [rec(i)], "live", SRC, time.time() - 1)
    sender.start()
    stuck.wait(5)
    deadline = time.time() + 5
    while time.time() < deadline and box.status("wh")["queued"]:
        time.sleep(0.02)
    check("FD1：一个目的地卡在对方那里（还没返回），别的目的地照常一轮轮发完", stuck.is_set() and box.status("wh")["queued"] == 0
          and box.status("wi")["queued"] == 1 and len([c for c in ds.calls if c[0] == "wi"]) == 1, (box.status("wh"), ds.calls))
    gate.set()
    deadline = time.time() + 5
    while time.time() < deadline and box.status("wi")["queued"]:
        time.sleep(0.02)
    check("FD1：卡住的那个回来之后也记成发出，一个目的地始终只有一批在发", box.status("wi")["queued"] == 0 and len([c for c in ds.calls if c[0] == "wi"]) == 1)
    sender.stop()

    # 定时维护：线程起来就做一次（卡在 sending 超过 10 分钟的放回去）
    box, ds, ib, sender, logs, alerts = make()
    stale = box.enqueue(WI, G, [rec(1)], "live", SRC, time.time() - 1)[0]
    box.begin(stale, "wi", now=time.time() - 700)
    sender.start()
    deadline = time.time() + 5
    while time.time() < deadline and box.batch(stale, "wi")["status"] != "sent":
        time.sleep(0.02)
    check("FM8：线程起来就把卡在 sending 超过 10 分钟的放回去，接着发出", box.batch(stale, "wi")["status"] == "sent", box.batch(stale, "wi"))
    sender.stop()
finally:
    ws.TICK = real_tick

# maintain：prune（含保留期）+ 卡住的 sending 放回去；每小时一次
check("FM2：维护间隔 1 小时、卡住算 10 分钟", (ws.MAINTAIN_SEC, ws.STUCK_SEC) == (3600, 600), None)
NOW = T0 + 40 * 86400
box, ds, ib, sender, logs, alerts = make(retention=lambda: 30)
old = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
box.mark_failed(old, "wi", "对方不收这批（HTTP 413）", T0, permanent=True)
done = box.enqueue(WH, G, [rec(2)], "live", SRC, T0)[0]
box.begin(done, "wh"); box.mark_sent(done, "wh", {}, NOW - 8 * 86400)
stuck_b = box.enqueue(WI, G, [rec(3)], "live", SRC, NOW - 1000)[0]
box.begin(stuck_b, "wi", now=NOW - 700)
sender.maintain(NOW)
check("maintain：删 7 天前发完的、过了保留期（30 天）的搁置批；卡在 sending 的放回 pending",
      box.batch(old, "wi") is None and box.batch(done, "wh") is None and box.batch(stuck_b, "wi")["status"] == "pending", (box.batch(old, "wi"), box.batch(stuck_b, "wi")))
check("maintain：删了过期没发出去的、放回卡住的，各记一条活动（不静默）", len([t for k, t in logs if "保留" in t]) == 1 and len([t for k, t in logs if "卡" in t]) == 1, logs)
box, ds, ib, sender, logs, alerts = make()
old = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
box.mark_failed(old, "wi", "x", T0, permanent=True)
sender.maintain(NOW)
check("maintain：没给保留期（默认）→ 搁置的不因为旧而删", box.batch(old, "wi")["status"] == "parked" and not logs, logs)


def bad_retention():
    raise RuntimeError("设置坏了")


box, ds, ib, sender, logs, alerts = make(retention=bad_retention)
old = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
box.mark_failed(old, "wi", "x", T0, permanent=True)
check("maintain：读保留期出错当没设，不抛、不删", raises(lambda: sender.maintain(NOW), Exception) is False and box.batch(old, "wi")["status"] == "parked")

# FM8：不自己开库连接，按号取一批走 Outbox.batch


class NoPath:
    """只给 Outbox 的方法，不给 path：发送线程不该自己去开库。"""

    def __init__(self, box):
        self._box = box

    def __getattr__(self, name):
        if name == "path":
            raise AttributeError(name)
        return getattr(self._box, name)


box = Outbox(tmpdir() / "outbox.db")
ds = Dests([WI])
bare = ws.Sender(NoPath(box), ds)
a = box.enqueue(WI, G, [rec(1)], "live", SRC, T0)[0]
b = box.enqueue(WI, G, [rec(2)], "live", SRC, T0)[0]
ds.behavior["wi"] = fail()
check("FM8：发送线程只用 Outbox 的方法（不碰 outbox.path、不 import sqlite3）", not hasattr(ws, "sqlite3") and bare.step(T0) == 1
      and bare.send_now("wi", [b], T0)["state"] == "queued", None)

# —— 日志、提醒里不带记录内容 ——
box, ds, ib, sender, logs, alerts = make()
box.enqueue(WI, G, [rec(1, text="机密正文ABC")], "live", SRC, T0)
box.enqueue(WI, G, [rec(2, text="机密正文DEF")], "live", SRC, T0)
ds.behavior["wi"] = fail("令牌不对", permanent=True)
sender.step(T0)
ds.behavior["wi"] = None
sender.step(T0)
texts = [t for _, t in logs] + [t for t, _ in alerts]
check("活动和提醒里没有记录正文", texts and not any("机密正文" in t for t in texts), texts)

summary()
