"""发送线程：把发件流里到点的批次推给目的地（WeImporter、前哨链接网关、Webhook），结果记回发件流和收件箱。

每 TICK 秒过一轮（step）：每个推送型目的地取到点的第一批（Outbox.due，挂起的目的地不给），各开一个线程经 DestinationStore.push
发出去——一个目的地卡在对方那里（最多 wechat_destinations.PUSH_SEC 秒），别的目的地照常每轮发。
「一个目的地同一时刻只发一批」由这里每个目的地一把锁保证（step 和手动 send_now 共用）。
发出 → mark_sent，收件箱记 state=sent，解除这个目的地的挂起。没发成 → Outbox.mark_failed，再按错在哪儿：
  - 暂时的（5xx、网络、429、回执对不上……）：这批按退避等，并把整个目的地挂起到这批的下次时间（含 Retry-After）——
    退避按目的地算，不会每轮换一批接着撞；收件箱不写（保持 queued）。从这批第一次失败起满 24 小时搁置。
  - 只是这一批不收（400/409/413/422）：搁置这一批，后面的照发；收件箱记 failed 带原因，提醒一次。
  - 错在目的地（令牌、地址、证书、目的地已删除：PushError.dest_wide）：搁置这一批并永久挂起这个目的地，后面的批次留在队里
    （不一批批搁置），等用户「更新令牌」后「全部重试」（Outbox.retry_all）或「全部丢弃」（Outbox.discard_all）。
活动日志里同一目的地同一种失败 LOG_GAP 秒只记一条。每 MAINTAIN_SEC 秒维护一次（maintain）：清发件流、把卡在 sending 的放回去。
日志和提醒里不写令牌、记录内容：失败原因要么是 PushError 里给人看的中文，要么只有异常类型名。
"""
from __future__ import annotations

from datetime import datetime
import threading
import time

from wechat_destinations import DestinationError, PushError
from wechat_outbox import TAIPEI, TIME_FMT

QIANSHAO_PER_MIN = 20  # 前哨链接网关每个目的地每分钟最多发几批
TICK = 2  # 每隔几秒过一轮
JOIN_SEC = 5  # stop 最多等线程几秒（发批次的是各目的地自己的守护线程，不挡退出）
LOG_GAP = 600  # 同一目的地同一种失败，活动日志里多久记一条
MAINTAIN_SEC = 3600  # 多久维护一次（清发件流、放回卡住的批次）
STUCK_SEC = 600  # 在 sending 超过这么久算卡住（一次推送最多 60 秒）


def _span(sec: float) -> str:
    sec = max(0, round(sec))
    return "%d 秒" % sec if sec < 60 else "%d 分钟" % round(sec / 60) if sec < 3600 else "%d 小时" % round(sec / 3600)


def _what(body: dict) -> str:
    return "%d 个链接" % len(body["urls"]) if "urls" in body else "%d 条" % len(body.get("records") or [])


def _hold_reason(reason: str) -> str:
    """目的地永久挂起时给人看的原因：错在哪儿 + 该怎么办（页面上「更新令牌」「全部重试」「全部丢弃」）。"""
    if "更新令牌" in reason:
        return reason + "，然后点「全部重试」"
    if "令牌" in reason:
        return reason + "：到目的地里点「更新令牌」，然后点「全部重试」"
    return reason + "：检查目的地的地址和设置，改好后点「全部重试」；不要了就点「全部丢弃」"


class Sender:
    """`log(kind, text)` 写活动（kind：sent / error）；`alert(text, key)` 在批次被搁置时调，key = ("park", dest_id)。都可以不接。
    inbox 给了就把每批的结果记进去（Inbox.record_delivery）。retention 是返回「保留多久（天）」的函数（设置里的 retention_days；
    None / 0 = 一直留），维护时过了保留期还没发出去的批次（拉取口没人来取的、搁置的）删掉；不给就不按保留期删。"""

    def __init__(self, outbox, destinations, inbox=None, log=None, alert=None, retention=None):
        self.outbox = outbox
        self.destinations = destinations
        self.inbox = inbox
        self._log_to = log
        self._alert_to = alert
        self._retention = retention
        self._guard = threading.Lock()
        self._locks = {}  # dest_id → 锁：一个目的地同一时刻只发一批
        self._names = {}  # dest_id → 最后一次见到的名字（目的地删了之后记结果还要用）
        self._said = {}  # 活动日志限流：(目的地, 哪种, 原因) → 上次记的时间
        self._maintained = None  # 上次维护的时间（线程起来先做一次）
        self._stop = threading.Event()
        self._thread = None

    # —— 线程 ——

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="sender", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(JOIN_SEC)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            if self._maintained is None or now - self._maintained >= MAINTAIN_SEC:
                self._maintained = now
                try:
                    self.maintain(now)
                except Exception as e:  # noqa: BLE001  一时清不了，下个小时再来
                    self._note(("", "maintain", type(e).__name__), "清理发件流出错：%s" % type(e).__name__, now)
            try:
                self.step(now, wait=False)
            except Exception as e:  # noqa: BLE001  线程不能因为一轮出错而死：库一时读不了、回调出错…下一轮再来
                self._note(("", "step", type(e).__name__), "发送出错：%s" % type(e).__name__, now)
            self._stop.wait(TICK)

    # —— 一轮 ——

    def step(self, now: float, wait: bool = True) -> int:
        """过一轮：每个推送型目的地到点的第一批发出去（挂起的目的地、正在发的目的地跳过）。
        wait=True（测试、控制台用）：一个接一个发完才返回，返回这一轮实际发了几批（快照过期的、前哨发满的不算）。
        wait=False（发送线程用）：每个目的地各开一个守护线程发，不等它们，返回开了几个。
        一批出什么错都只记在这一批 / 这个目的地上，不抛出来，也不挡别的目的地。"""
        n = 0
        for b in self.outbox.due(now):
            lock = self._lock(b["dest_id"])
            if not lock.acquire(blocking=False):  # 这个目的地正在发（上一轮的线程、手动发送占着）
                continue
            if wait:
                n += self._one(b, now, lock, None)
                continue
            try:
                threading.Thread(target=self._one, args=(b, now, lock, time.time), name="sender-" + b["dest_id"], daemon=True).start()
            except BaseException:  # 线程都开不了：锁得放开，不然这个目的地再也发不了
                lock.release()
                raise
            n += 1
        return n

    def _one(self, b: dict, now: float, lock: threading.Lock, clock) -> int:
        """发一批（调用方已占着这个目的地的锁，这里发完放开），发了返回 1，没发返回 0。clock 给了，结果按它取的时间记
        （线程里发：一批可能等对方几十秒）。"""
        try:
            if self._stale(b, now):  # 拿到快照之后被手动发走了、改了状态、目的地挂起了
                return 0
            return int(self._attempt(b, now, clock) is not None)
        except Exception as e:  # noqa: BLE001  这一批的库操作出了错：记一笔（卡在 sending 的由 maintain 放回去），接着发别的目的地
            self._log("error", "%s · 发送出错：%s" % (self._name(b["dest_id"]), type(e).__name__))
            return 0
        finally:
            lock.release()

    def send_now(self, dest_id: str, batch_ids: list, now: float) -> dict:
        """手动「发到…」：立刻发这几批（不看退避、不看挂起，也不管前面排着别的批次；前哨这一分钟发满了的留在队里，稍后自动发出）。
        返回 {"id", "name", "ok", "detail", "time", "state"}；多批合成一个：有搁置的是 failed，否则有排队的是 queued，否则 sent。
        目的地正在发别的批次就等它发完（最多一次推送的总时限）。库操作出错（不是推送出错）会抛出来，由调用方处理。"""
        try:
            self._names[dest_id] = self.destinations.get(dest_id).get("name") or dest_id
        except DestinationError:
            pass
        with self._lock(dest_id):
            done = [self._manual(dest_id, batch_id, now) for batch_id in dict.fromkeys(batch_ids)]
        if not done:
            return self._result(dest_id, now, False, "没有要发的批次", "failed")
        states = {r["state"] for r in done}
        return {**done[0], "ok": all(r["ok"] for r in done), "detail": "；".join(dict.fromkeys(r["detail"] for r in done)),
                "state": "failed" if "failed" in states else "queued" if "queued" in states else "sent"}

    def _manual(self, dest_id: str, batch_id: str, now: float) -> dict:
        row = self.outbox.batch(batch_id, dest_id, body=True)
        status = row["status"] if row else None
        if status in ("pending", "sending"):
            done = self._attempt(row, now)
            return done or self._result(dest_id, now, True, "前哨链接网关每分钟最多 %d 批，已排队，稍后自动发出" % QIANSHAO_PER_MIN, "queued")
        if status in ("sent", "acked"):  # 已经发出去了（比如 step 先一步发的）
            return self._result(dest_id, now, True, "已发出", "sent")
        if status == "parked":  # 搁置的在「设置 → 目的地」里重试或丢弃
            return self._result(dest_id, now, False, row["last_error"] or "已搁置", "failed")
        return self._result(dest_id, now, False, "已丢弃" if status == "discarded" else "没有这一批", "failed")

    # —— 发一批 ——

    def _attempt(self, b: dict, now: float, clock=None) -> dict | None:
        """发一批（调用方已占着这个目的地的锁），记结果，返回 {"id", "name", "ok", "detail", "time", "state"}。
        前哨这一分钟已经发满 QIANSHAO_PER_MIN 批：没发，返回 None。"""
        dest_id, batch_id = b["dest_id"], b["batch_id"]
        try:
            dest = self.destinations.get(dest_id)
        except DestinationError:
            return self._failed(b, now, "目的地已删除", permanent=True, wide=True)
        self._names[dest_id] = dest.get("name") or dest_id
        if dest.get("type") == "qianshao" and self.outbox.sent_recent(dest_id, now) >= QIANSHAO_PER_MIN:
            return None
        self.outbox.begin(batch_id, dest_id, now)
        try:
            receipt = self.destinations.push(dest, b["body"])
        except PushError as e:
            return self._failed(b, clock() if clock else now, e.reason, e.permanent, e.retry_after, getattr(e, "dest_wide", False))
        except Exception as e:  # noqa: BLE001  任何别的错按稍后重试；原因只写异常类型（异常信息里可能有地址、令牌）
            return self._failed(b, clock() if clock else now, "发送出错：" + type(e).__name__, permanent=False)
        now = clock() if clock else now
        self.outbox.mark_sent(batch_id, dest_id, receipt if isinstance(receipt, dict) else {}, now)
        self.outbox.release(dest_id)  # 发得出去了：之前的挂起（退避、令牌错后手动发成功）都解除
        result = self._result(dest_id, now, True, "已发出 " + _what(b["body"]), "sent")
        if b["kind"] != "backfill":  # 回填一次几千批，每批都记会把别的活动挤掉
            self._log("sent", "%s · %s" % (result["name"], result["detail"]))
        self._record(b, result)
        return result

    def _failed(self, b: dict, now: float, reason: str, permanent: bool, retry_after: float | None = None, wide: bool = False) -> dict:
        dest_id, batch_id = b["dest_id"], b["batch_id"]
        name = self._name(dest_id)
        status = self.outbox.mark_failed(batch_id, dest_id, reason, now, retry_after=retry_after, permanent=permanent)
        if status not in ("pending", "parked"):  # 发的时候被丢弃了（目的地删了、全部丢弃）：结果作废，不挂起、不记
            return self._result(dest_id, now, False, reason, "failed")
        if status == "parked":
            result = self._result(dest_id, now, False, reason, "failed")
            if permanent and wide:  # 错在目的地：换哪一批都一样，挂起整个目的地，后面的留在队里
                hint = _hold_reason(reason)
                self.outbox.hold(dest_id, 0, hint, True)
                text = "%s · 已暂停发送：%s" % (name, hint)
            else:
                if not permanent:  # 满一天搁置：目的地照样等到这批的下次时间，不马上拿下一批去撞
                    self._hold_until(b, now, reason)
                text = "%s · 有一批没发出去，已搁置：%s（在「设置 → 目的地」里重试或丢弃）" % (name, reason)
            self._note((dest_id, "park", reason), text, now)
            self._alert(text, ("park", dest_id))
        else:  # 等一会再发，收件箱保持「排队中」；整个目的地等到这批的下次时间
            wait = _span(self._hold_until(b, now, reason) - now)
            result = self._result(dest_id, now, False, "%s，%s后重试" % (reason, wait), "queued")
            self._note((dest_id, "retry", reason), "%s · 发送失败，%s后重试：%s" % (name, wait, reason), now)
        self._record(b, result)
        return result

    def _hold_until(self, b: dict, now: float, reason: str) -> float:
        """把目的地挂起到这批的下次时间（mark_failed 算好的，含 Retry-After），返回那个时间。"""
        row = self.outbox.batch(b["batch_id"], b["dest_id"])
        until = row["next_at"] if row else now
        self.outbox.hold(b["dest_id"], until, reason, False)
        return until

    def _record(self, b: dict, result: dict) -> None:
        """发出（sent）和搁置（failed）写进收件箱；重试中的不写。收件箱写不进去只记一条活动：这批在发件流里已经记过了。"""
        if not self.inbox or result["state"] not in ("sent", "failed"):
            return
        try:
            ids = self.outbox.record_ids(b["batch_id"], b["dest_id"])
            if ids:
                self.inbox.record_delivery(ids, b["group_id"], [dict(result)])
        except Exception as e:  # noqa: BLE001
            self._log("error", "%s · 收件箱记投递结果失败：%s" % (result["name"], type(e).__name__))

    # —— 维护 ——

    def maintain(self, now: float) -> None:
        """维护（发送线程起来先做一次，之后每 MAINTAIN_SEC 秒一次）：清发件流（Outbox.prune：7 天前发完、确认、丢弃的；
        设了保留期的话，过了保留期还没发出去的拉取口排队批次和搁置批次），把卡在 sending 超过 STUCK_SEC 的放回 pending
        （mark_failed 出错时会留下这种）。删了、放回了都记一条活动，不静默。"""
        days = None
        if self._retention:
            try:
                days = self._retention()
            except Exception:  # noqa: BLE001  设置一时读不了：这次不按保留期删
                days = None
        days = days if type(days) is int and days > 0 else None
        gone = self.outbox.prune(now, days)
        if gone:
            self._log("error", "发件流里有 %d 批建了超过 %d 天还没发出去（拉取口没人来取、或搁置着），按保留期删了" % (gone, days))
        back = self.outbox.reset_sending(now, STUCK_SEC)
        if back:
            self._log("error", "有 %d 批卡在「正在发」超过 %d 分钟，放回队里重发" % (back, STUCK_SEC // 60))

    # —— 小工具 ——

    def _lock(self, dest_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(dest_id, threading.Lock())

    def _name(self, dest_id: str) -> str:
        return self._names.get(dest_id, dest_id)

    def _result(self, dest_id: str, now: float, ok: bool, detail: str, state: str) -> dict:
        return {"id": dest_id, "name": self._name(dest_id), "ok": ok, "detail": detail,
                "time": datetime.fromtimestamp(now, TAIPEI).strftime(TIME_FMT), "state": state}

    def _stale(self, b: dict, now: float) -> bool:
        """step 拿到快照之后，这批被手动发走了、退避到后面去了，或者这个目的地刚被挂起：这一轮不动它。"""
        row = self.outbox.batch(b["batch_id"], b["dest_id"])
        if row is None or row["status"] != "pending" or row["next_at"] > now:
            return True
        hold = self.outbox.holds().get(b["dest_id"])
        return hold is not None and (hold["permanent"] or hold["until"] > now)

    def _note(self, key: tuple, text: str, now: float) -> None:
        """记一条 error 活动；同一个 key（目的地、哪种、原因）LOG_GAP 秒内只记一次（一个死掉的目的地不把别的活动刷掉）。"""
        with self._guard:
            last = self._said.get(key)
            if last is not None and 0 <= now - last < LOG_GAP:
                return
            if len(self._said) > 500:  # 别无限长：过了间隔的都可以忘掉
                self._said = {k: at for k, at in self._said.items() if 0 <= now - at < LOG_GAP}
            self._said[key] = now
        self._log("error", text)

    def _log(self, kind: str, text: str) -> None:
        if self._log_to:
            try:
                self._log_to(kind, text)
            except Exception:  # noqa: BLE001  写活动是顺带的，回调出错不能拖垮发送
                pass

    def _alert(self, text: str, key: tuple) -> None:
        if self._alert_to:
            try:
                self._alert_to(text, key)
            except Exception:  # noqa: BLE001
                pass
