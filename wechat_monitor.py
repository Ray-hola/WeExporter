"""监控引擎：按「监控组」盯会话。每个组单独配置：盯哪些会话、过滤（类型 / 关键词 / 发送者）、
发给哪些目的地、要不要存 JSONL（见 wechat_records.Archive）、要不要自动下载视频号分享链接、
多久查一次、新消息要不要提醒；各自开始、暂停。同一个会话可以在几个组里，各组互不影响。

过了过滤的消息进收件箱（wechat_inbox）；组开了提醒，新进来的按条记成事件给菜单栏 app 弹通知。
全局设置（刷新间隔、保留多久、免打扰、存放位置）见 wechat_settings；没接设置、收件箱时照常监控，
只是用默认间隔、不免打扰、不写收件箱、不清理。

不改 ~/.wechat-cli 下 wechat-cli 自己的增量游标；每个组、每个会话维护自己的高水位，存在 app 状态文件里。
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
from threading import Event, Lock, Thread
import time

import wechat_pipeline as pipeline
import wechat_records
from wechat_settings import DEFAULTS as SETTING_DEFAULTS, POLL_CHOICES

TICK_SEC = 5  # 监控线程每隔几秒醒一次，到点的组才查（各组多久查一次见 Monitor.due）
# 一个会话一轮最多取几条（--start-time 已经框住了范围）。上游给的是起始时间之后最新的这么多条，取满了说明更早的可能没取到
DRAIN_LIMIT = 5000
DRAIN_TIMEOUT = 300  # 秒：积压很久（Mac 睡了几天）时一次要取很多条、每条还要查媒体，比别的命令慢得多
DRAIN_MIN = 50  # 超时了下一轮只取十分之一，最少这么多：积压里更早的跳过，不能每轮同样超时、永远卡在这
MAX_ACTIVITY = 200
CLEANUP_SEC = 24 * 3600  # 清理过期文件：线程起来时一次，之后每天一次
NOTIFY_MAX = 3  # 一轮最多逐条提醒几条，其余合成一条「另有 N 条新消息」
NOTIFY_TEXT = 60  # 提醒里正文取前几个字
ERROR_EVENT_GAP = 600  # 线程里同样的错，隔多少秒才再记一次事件
DAY_FILE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl")  # 清理只认这两种名字：<日期>.jsonl 和 <日期>/
DAY_DIR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# "YYYY-MM-DD HH:MM[:SS]" → epoch（本机时区）；分钟精度时补 :00
TIME_FMT = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")
# 页面上的类型过滤 → 记录里的 type（见 docs/message-json.md）；「链接」另外包括正文里带链接的
TYPE_FILTERS = {
    "text": {"text", "quote"},
    "link": {"link", "music", "note", "card", "miniprogram"},
    "channels": {"channels", "channels_live"},
    "image": {"image"}, "video": {"video"}, "file": {"file"}, "voice": {"voice"},
    "chat_record": {"chat_record"},
    "other": None,  # 上面都不是的：表情、位置、名片、转账、红包、系统消息……
}
KNOWN_TYPES = set().union(*(v for v in TYPE_FILTERS.values() if v))
NAME_MAX, CHATS_MAX, WORDS_MAX, WORD_MAX = 30, 500, 50, 60


def line_time(stamp: str) -> int:
    for fmt in TIME_FMT:
        try:
            return int(datetime.strptime(stamp, fmt).timestamp())
        except ValueError:
            continue
    return 0


def passes(group: dict, record: dict) -> bool:
    """这条消息过不过这个组的过滤：类型（不选 = 全要）、包含任一关键词、不含排除词、发送者在名单里。"""
    types = group.get("types") or []
    if types:
        kind = record.get("type", "")
        ok = any(kind in TYPE_FILTERS[t] if TYPE_FILTERS[t] else kind not in KNOWN_TYPES for t in types)
        if not (ok or "link" in types and record.get("links")):
            return False
    text = " ".join([record.get("text") or ""] + [f"{x.get('url', '')} {x.get('title', '')}" for x in record.get("links") or []]).lower()
    include = group.get("include") or []
    if include and not any(w.lower() in text for w in include):
        return False
    if any(w.lower() in text for w in group.get("exclude") or []):
        return False
    senders = group.get("senders") or []
    who = record.get("sender") or {}
    return not senders or who.get("name") in senders or who.get("id") in senders


def _words(value, label: str) -> list:
    """关键词、发送者名单：列表，或用逗号、换行隔开的一段字。"""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = re.split(r"[,，、\n]", value)
    if not isinstance(value, list) or len(value) > WORDS_MAX or not all(isinstance(w, str) for w in value):
        raise ValueError(f"{label}最多 {WORDS_MAX} 个。")
    out = []
    for w in (w.strip() for w in value):
        if len(w) > WORD_MAX:
            raise ValueError(f"{label}每个最多 {WORD_MAX} 个字。")
        if w and w not in out:
            out.append(w)
    return out


class Monitor:
    """一个后台线程轮询所有在监控的组。组的配置和开关存在 state 文件里，运行时可改。"""

    def __init__(self, cli_bin: str, destinations, state_path: Path, archive_for=None, channels=None, inbox=None, settings=None):
        self.cli_bin = cli_bin
        self.destinations = destinations
        self.state_path = Path(state_path)
        self.archive_for = archive_for  # 组 → 有 add(记录列表) 的对象；None 表示不存
        self.channels = channels  # 有 add(文字) 的下载队列（wechat_yuanbao.Jobs）
        self.inbox = inbox  # wechat_inbox.Inbox；None 表示不写收件箱、不记事件
        self.settings = settings  # wechat_settings.Settings；None 表示默认间隔、不免打扰、不清理
        self.lock = Lock()
        self.stop = Event()
        self.worker = None
        self.activity = []  # 最近的投递记录
        self.stats = {}  # "组id/会话" -> {"forwarded": 条数, "last": 时间}，本次控制台进程内累计
        self.started = ""
        self.last_check = ""
        self.last_run = {}  # 组 id -> 上次查的时间（epoch 秒），本次控制台进程内
        self.last_cleanup = 0.0  # 上次清理的时间（清理一开始就记）
        self.cleaning = False  # 正在清理：控制台启动时清一次、线程醒来也要清，两次不能重叠
        self.error_seen = {}  # 出的错（文字，或 (组, 失败的目的地)）-> 上次记成事件的时间
        self.marks = self._load_marks()  # "组id/会话" -> {"ts", "hashes", "archived", "group"}

    # ---- 监控组 ----
    def groups(self) -> list:
        return self._load_state()["groups"]

    def watched(self) -> list:
        """所有组盯着的会话（去重）。"""
        return sorted({c for g in self.groups() for c in g["chats"]})

    def save_group(self, data: dict) -> dict:
        """新建（不带 id）或修改一个组；校验后整组替换（poll_sec、notify 没带的保持原值），开关状态不在这里改。"""
        with self.lock:
            state = self._load_state()
            groups = state["groups"]
            gid = data.get("id")
            old = next((g for g in groups if g["id"] == gid), None)
            if gid and not old:
                raise ValueError("这个监控组不存在了，刷新一下。")
            name = (data.get("name") or "").strip() if isinstance(data.get("name"), str) else ""
            if not 1 <= len(name) <= NAME_MAX:
                raise ValueError(f"组名 1–{NAME_MAX} 个字。")
            if any(g["name"] == name and g["id"] != gid for g in groups):
                raise ValueError("已经有同名的组了。")
            chats = data.get("chats") or []
            if not isinstance(chats, list) or len(chats) > CHATS_MAX or not all(isinstance(c, str) and 0 < len(c) <= 200 for c in chats):
                raise ValueError("会话列表不对。")
            dests = data.get("destinations") or []
            if not isinstance(dests, list):
                raise ValueError("目的地列表不对。")
            known = {d["id"] for d in self._destinations()}
            dests = [d for d in dests if d in known]  # 已经删掉的目的地不再记
            types = data.get("types") or []
            if not isinstance(types, list) or not all(t in TYPE_FILTERS for t in types):
                raise ValueError("消息类型不对。")
            poll = data["poll_sec"] if "poll_sec" in data else (old or {}).get("poll_sec")  # 没带的保持原样，None = 跟随全局
            if poll is not None and (type(poll) is not int or poll not in POLL_CHOICES):
                raise ValueError("刷新间隔只能选 " + "、".join(map(str, POLL_CHOICES)) + " 秒，或跟随全局。")
            notify = data["notify"] is True if "notify" in data else bool(old and old.get("notify"))
            group = {"id": gid or secrets.token_hex(4), "name": name, "chats": list(dict.fromkeys(chats)),
                     "destinations": list(dict.fromkeys(dests)), "types": list(dict.fromkeys(types)),
                     "include": _words(data.get("include"), "包含的关键词"), "exclude": _words(data.get("exclude"), "排除的关键词"),
                     "senders": _words(data.get("senders"), "发送者"), "archive": data.get("archive") is not False,
                     "channels": data.get("channels") is not False, "poll_sec": poll, "notify": notify,
                     "running": bool(old and old.get("running"))}
            state["groups"] = [group if g["id"] == gid else g for g in groups] if old else groups + [group]
            self._save_state(state)
        self.last_run.pop(group["id"], None)  # 下一轮（≤5 秒）就查：新加的会话马上对齐高水位，不等这个组的间隔
        return group

    def delete_group(self, gid: str) -> None:
        with self.lock:
            state = self._load_state()
            state["groups"] = [g for g in state["groups"] if g["id"] != gid]
            self._save_state(state)
            self.marks = {k: v for k, v in self.marks.items() if not k.startswith(gid + "/")}
            self._save_marks()
        self.last_run.pop(gid, None)
        if self.inbox:  # 收件箱也忘掉这个组；忘不掉不影响删组
            self._inbox_call(None, None, "清掉这个组的消息", self.inbox.forget_group, gid)

    def set_running(self, gid: str, on: bool) -> None:
        with self.lock:
            state = self._load_state()
            group = next((g for g in state["groups"] if g["id"] == gid), None)
            if not group:
                raise ValueError("这个监控组不存在了，刷新一下。")
            if on and not group["chats"]:
                raise ValueError("先给这个组加会话。")
            group["running"] = bool(on)
            self._save_state(state)
        if on:
            self._ensure_worker()

    # ---- 开关（全部组；菜单栏 app 和「重启后接着监控」用） ----
    def running(self) -> bool:
        return bool(self.worker and self.worker.is_alive()) and any(g.get("running") for g in self.groups())

    def start(self) -> None:
        """有会话的组全部开始。"""
        with self.lock:
            state = self._load_state()
            if not any(g["chats"] for g in state["groups"]):
                raise ValueError("先建一个监控组、加上会话。")
            for g in state["groups"]:
                g["running"] = bool(g["chats"])
            self._save_state(state)
        self._ensure_worker()

    def request_stop(self, remember: bool = True) -> None:
        """全部暂停。remember=False：控制台退出时停线程，但记着各组开着，下次起来接着监控。"""
        self.stop.set()
        if remember:
            with self.lock:
                state = self._load_state()
                for g in state["groups"]:
                    g["running"] = False
                self._save_state(state)

    def resume(self) -> None:
        """控制台重启前在监控的组，起来后接着监控。"""
        if any(g.get("running") and g["chats"] for g in self.groups()):
            self._ensure_worker()

    def _ensure_worker(self) -> None:
        with self.lock:
            if self.worker and self.worker.is_alive():
                return
            self.stop = Event()
            self.started, self.last_check = pipeline_now(), ""
            self.last_cleanup = 0.0  # 线程起来后第一次醒来清理一次；那时正在清（控制台启动时那次）就不再清，见 cleanup
            self.worker = Thread(target=self._loop, daemon=True)
            self.worker.start()

    def status(self) -> dict:
        alive = bool(self.worker and self.worker.is_alive())
        groups, stats = self.groups(), {k: dict(v) for k, v in dict(self.stats).items()}
        poll, out = self._poll_sec(), []
        for g in groups:
            mine = [v for k, v in stats.items() if k.startswith(g["id"] + "/")]
            out.append({**g, "running": alive and bool(g.get("running")), "forwarded": sum(s["forwarded"] for s in mine),
                        "last": max((s["last"] for s in mine), default=""), "poll_sec_effective": self._interval(g, poll)})
        live = [g for g in out if g["running"]]
        return {"running": bool(live), "monitor": "running" if live else "idle",
                "watched": sorted({c for g in (live or out) for c in g["chats"]}), "groups": out,
                "activity": list(reversed(self.activity[-60:])), "poll_sec": poll,
                "started": self.started, "last_check": self.last_check, "stats": stats}

    # ---- 刷新间隔 ----
    def _poll_sec(self) -> int:
        """全局刷新间隔（秒）；没接设置就是默认的 30。"""
        return self.settings.get()["poll_sec"] if self.settings else SETTING_DEFAULTS["poll_sec"]

    def _interval(self, group: dict, poll: int | None = None) -> int:
        """这个组实际隔多少秒查一次：自己设了就用自己的（不在可选里的当没设），没设跟全局。"""
        own = group.get("poll_sec")
        if own in POLL_CHOICES:
            return own
        return poll if poll is not None else self._poll_sec()

    def due(self, group: dict, now: float) -> bool:
        """这个组该查了吗：没查过，或者离上次查已经满一个间隔。"""
        last = self.last_run.get(group["id"])
        return last is None or now - last >= self._interval(group)

    # ---- 轮询主体 ----
    def _loop(self) -> None:
        self.last_check = pipeline_now()
        while not self.stop.wait(TICK_SEC):
            self._step()

    def _step(self, now: float | None = None) -> None:
        """线程每次醒来做的事：隔够 24 小时清理一次，再查到点的组。两件事各自兜住，清理出错不耽误这一轮查询。"""
        now = time.time() if now is None else now
        if now - self.last_cleanup >= CLEANUP_SEC:
            self.last_cleanup = now
            self._guard(self.cleanup, now)
        if self._guard(self._tick, now):
            self.last_check = pipeline_now()

    def _guard(self, step, now: float) -> bool:
        """跑一步；出错只记活动和（去重的）error 事件，不往外抛，线程不死。返回有没有出错。"""
        try:
            step(now)
            return True
        except pipeline.PipelineError as e:
            text = str(e)
        except Exception as e:  # 线程不能因意外而死
            text = "内部错误：%s" % type(e).__name__
        self._log(None, None, "error", text)
        self._error_once(text, now)
        return False

    def _tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        groups = [g for g in self.groups() if g.get("running") and g["chats"] and self.due(g, now)]
        if not groups:
            return
        sessions = {s["username"]: s for s in pipeline.list_sessions(self.cli_bin)}
        for g in groups:
            for user in g["chats"]:
                s = sessions.get(user)
                if not s:
                    continue
                ts, key = int(s.get("timestamp") or 0), f"{g['id']}/{user}"
                mark = self.marks.get(key)
                if mark is None:  # 新加进组的会话从现在开始，不把历史消息当新消息外发：这一秒和更早的都算历史（floor）
                    self.marks[key] = {"ts": ts, "hashes": [], "floor": ts}
                    continue
                if ts > mark["ts"]:
                    try:  # 一个会话出错不耽误别的会话、别的组
                        self._drain(g, s, mark, key, now)
                    except pipeline.PipelineError as e:
                        self._drain_failed(g, s, str(e), now)
                    except Exception as e:
                        self._drain_failed(g, s, "内部错误：%s" % type(e).__name__, now)
            self.last_run[g["id"]] = now  # 出错的组也记，按自己的间隔再试，不是每次醒来都试
        self._save_marks()

    def _drain_failed(self, group: dict, session: dict, text: str, now: float) -> None:
        self._log(group, session, "error", text)
        self._error_once("%s · %s" % (group["name"], text), now, group_id=group["id"])

    def _drain(self, group: dict, session: dict, mark: dict, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mark["ts"]))
        limit, began = mark.get("limit") or DRAIN_LIMIT, time.monotonic()
        try:
            data = pipeline.run_cli(self.cli_bin, "history", session["chat"], "--start-time", start, "--limit", str(limit),
                                    env={**os.environ, "WECHAT_PLUS_JSON": "1"}, timeout=DRAIN_TIMEOUT)
        except pipeline.PipelineError:
            if time.monotonic() - began >= DRAIN_TIMEOUT:  # 超时了：下一轮少取（记在高水位里，重启后也接着）
                mark["limit"] = max(DRAIN_MIN, limit // 10)
            raise
        mark.pop("limit", None)
        records = [r for r in data.get("messages") or [] if isinstance(r, dict)]
        if len(records) >= limit:
            self._log(group, session, "error", "新消息有 %d 条以上，只取了最新的 %d 条，更早的跳过了" % (limit, limit))
        fresh, new_hashes, high, floor = [], [], mark["ts"], _floor(mark)
        for record in records:
            # 去重按「那一行文字 + 记录 id」：同一个人同一分钟发两条一样的（连发两张图），那一行文字一样，靠 id 分开；
            # 升级前存下的 hashes 只有那一行文字，也认（边界上发过的不重发）。投递仍按那一行文字，结构化记录跟着走
            parsed = {**pipeline.parse_line(record.get("_line") or ""), "record": record}
            h, legacy = _hash(parsed["raw"] + "\n" + str(record.get("id") or "")), _hash(parsed["raw"])
            # 时间用记录里到秒的 timestamp：那一行的时间只到分钟，拿它和到秒的高水位比，同一分钟里后到的会被当成重叠丢掉
            stamp = record.get("timestamp")
            ts = int(stamp) if isinstance(stamp, (int, float)) and stamp > 0 else line_time(parsed["time"]) or mark["ts"]
            if ts < mark["ts"] or (floor is not None and ts <= floor) or h in mark["hashes"] or legacy in mark["hashes"]:
                continue  # 边界重叠、开始监控前的、或已发过
            record["monitor"] = {"id": group["id"], "name": group["name"]}
            fresh.append(parsed)
            new_hashes.append(h)
            high = max(high, ts)
        if not fresh:
            _advance(mark, int(session.get("timestamp") or 0))
            return
        # 分组、存 JSONL、排视频号下载：每条只做一次（投递失败下轮重试时 fresh 里还有它）
        done = mark.setdefault("archived", [])
        todo = [m["record"] for m in fresh if m["record"].get("id") not in done]
        if todo:
            kept = []
            try:
                last = wechat_records.assign_groups(todo, mark.get("group"))  # 接着上一轮最后一条分组，过滤前分
                kept = [r for r in todo if passes(group, r)]
                wechat_records.add_yuanbao(kept)
                if group.get("archive") and self.archive_for and kept:
                    self.archive_for(group).add(kept)
                # 留够这一轮的条数：投递失败下轮重试时 fresh 里的都还要认得出存过
                mark["archived"], mark["group"] = (done + [r.get("id") for r in todo])[-max(400, len(fresh)):], last
                if group.get("channels"):
                    self._queue_channels(group, session, kept)
            except OSError as e:
                self._log(group, session, "error", "存 JSON 失败：%s" % (e.strerror or type(e).__name__))
            self._to_inbox(group, session, kept, now)  # 存 JSON 失败也要进收件箱
        wanted = [m for m in fresh if passes(group, m["record"])]
        results = self.destinations.deliver_to(group["destinations"], session, wanted, self.cli_bin) if wanted and group["destinations"] else []
        stat = self.stats.setdefault(key, {"forwarded": 0, "last": ""})
        stat["last"] = pipeline_now()
        if results and all(r["ok"] for r in results):
            stat["forwarded"] += len(wanted)
        # 只把成功投递（或不用投递）的消息计入高水位，失败的下轮重试
        if not results or all(r["ok"] for r in results):
            _advance(mark, max(high, int(session.get("timestamp") or 0)))
            mark["hashes"] = (mark["hashes"] + new_hashes)[-400:]
        for r in results:
            self._log(group, session, "sent" if r["ok"] else "error", "%s → %s：%s" % (len(wanted), r["name"], r["detail"]))
        if results and self.inbox:
            self._inbox_call(group, session, "记投递结果", self.inbox.record_delivery,
                             [m["record"]["id"] for m in wanted if m["record"].get("id")], group["id"], results)
        failed = [r for r in results if not r["ok"]]
        if failed:  # 一轮只记一条；目的地一直挂着每轮都会重试，同一组同样的目的地 10 分钟内只记一次（原因每次可能不一样，不看原因）
            self._error_once("%s · 投递失败：%s" % (group["name"], "；".join("%s：%s" % (r["name"], r["detail"]) for r in failed)), now,
                             key=(group["id"], tuple(sorted(str(r.get("id", "")) for r in failed))), group_id=group["id"])
        if not results:
            skipped = len(fresh) - len(wanted)
            self._log(group, session, "captured", "%s 条新消息" % len(fresh)
                      + ("，%s 条被过滤" % skipped if skipped else "") + ("" if group["destinations"] else "，没有目的地"))

    def _queue_channels(self, group, session, records) -> None:
        urls = [x["url"] for r in records for x in r.get("links") or [] if x.get("kind") == "channels"]
        if not self.channels or not urls:
            return
        try:
            added = self.channels.add("\n".join(urls))
        except ValueError:  # 视频号的其他网页（不是分享链接）下不了
            return
        if added:
            self._log(group, session, "captured", "%d 条视频号分享链接排进下载" % added)

    # ---- 收件箱、事件 ----
    def _to_inbox(self, group: dict, session: dict, kept: list, now: float) -> None:
        """过了过滤的新消息进收件箱；组开了提醒，对这个组是新的按条记成事件（别的组早收过也算；重试时已经进过这个组的不算），
        一轮最多 NOTIFY_MAX 条，其余合成一条。"""
        if not self.inbox or not kept:
            return
        added = set(self._inbox_call(group, session, "写入", self.inbox.add, group["id"],
                                     [wechat_records.public(r, media_url=True) for r in kept]) or [])
        new = [r for r in kept if r.get("id") in added]
        if not group.get("notify"):
            return
        for r in new[:NOTIFY_MAX]:
            self._event("message", _notice(session, r), group["id"], r["id"], now)
        if len(new) > NOTIFY_MAX:
            self._event("message", "另有 %d 条新消息" % (len(new) - NOTIFY_MAX), group["id"], now=now)

    def _inbox_call(self, group, session, what: str, fn, *args):
        """收件箱的读写：写不进去（sqlite3.Error / OSError）只记一条活动，不打断转发和存 JSON；失败返回 None。"""
        try:
            return fn(*args)
        except (sqlite3.Error, OSError) as e:
            self._log(group, session, "error", "收件箱%s失败：%s" % (what, getattr(e, "strerror", None) or str(e) or type(e).__name__))

    def _quiet(self, now: float) -> bool:
        return bool(self.settings and self.settings.in_quiet(datetime.fromtimestamp(now)))

    def _event(self, kind: str, text: str, group_id: str = "", msg_id: str = "", now: float | None = None) -> None:
        """记一条事件给菜单栏 app；没接收件箱就不记。免打扰时段内的标 quiet（app 不弹）。"""
        if self.inbox:
            now = time.time() if now is None else now
            self._inbox_call(None, None, "记事件", self.inbox.add_event, kind, text, group_id, msg_id, self._quiet(now))

    def _error_once(self, text: str, now: float, key=None, group_id: str = "") -> None:
        """出的错记成 error 事件；每轮都会重来，所以同一个错 ERROR_EVENT_GAP 秒内只记一次。key 是「同一个错」的判据，不给就看文字。"""
        text = text[:200]
        key = text if key is None else key
        self.error_seen = {k: at for k, at in self.error_seen.items() if now - at < ERROR_EVENT_GAP}
        if key not in self.error_seen:
            self.error_seen[key] = now
            self._event("error", text, group_id, now=now)

    # ---- 清理 ----
    def cleanup(self, now: float) -> None:
        """按保留期清理：收件箱里过期的（收藏的留着）；存 JSON 的组文件夹里整天都早于保留期的 <日期>.jsonl 和 <日期>/。
        文件只动现有监控组、带控制台标记（wechat_records.MARKER）的文件夹里这两种名字的，别的一概不碰。标记是控制台
        建组文件夹时放的；旧版写的组文件夹在升级后第一次清理时认领一次（见 _claim_legacy）。
        设置文件手改坏了就什么都不删（只清过期的事件）：保留期、存放位置可能是默认值顶上的。
        出任何错就跳过这次，下次再试。没接设置什么都不清。一开始就记 last_cleanup；正在清时再来一次直接返回。"""
        if not self.settings:
            return
        with self.lock:
            if self.cleaning:
                return
            self.cleaning, self.last_cleanup = True, now
        try:
            self._cleanup(now)
        finally:
            self.cleaning = False

    def _cleanup(self, now: float) -> None:
        try:
            self._claim_legacy()
        except OSError as e:
            self._log(None, None, "error", "认领旧版的组文件夹失败：%s" % (e.strerror or type(e).__name__))
        values, broken = self.settings.read()
        if broken:
            self._log(None, None, "error", "设置文件读不出来或有项不对，这次不清理旧消息、旧文件（修好设置后下次再清）")
            if self.inbox:  # 0 天 = 消息一条不删，只清过期的事件
                self._inbox_call(None, None, "清理", self.inbox.purge, 0, now)
            return
        days = values["retention_days"]
        if self.inbox:
            self._inbox_call(None, None, "清理", self.inbox.purge, days, now)
        if not days:  # 0 = 一直留
            return
        try:
            root = Path(values["archive_dir"]).expanduser()
            cutoff = datetime.fromtimestamp(now - days * 86400).date()
            for folder in dict.fromkeys(wechat_records.group_dir(g, root) for g in self.groups()):
                if folder.is_symlink() or not folder.is_dir() or not _marked(folder):
                    continue
                for item in folder.iterdir():
                    if item.is_symlink() or not _expired_day(item.name, cutoff):
                        continue
                    if DAY_FILE.fullmatch(item.name) and item.is_file():
                        item.unlink()
                    elif DAY_DIR.fullmatch(item.name) and item.is_dir():
                        shutil.rmtree(item)
        except OSError as e:
            self._log(None, None, "error", "清理旧文件失败：%s" % (e.strerror or type(e).__name__))

    def _claim_legacy(self) -> None:
        """升级后第一次清理：旧版控制台写的组文件夹补上标记（旧版不放标记，只往固定的 wechat_records.ARCHIVE_DIR 下写）。
        只做这一次，做完记在状态文件里：之后控制台往用户的同名文件夹里写的 JSONL 不能拿来当凭据。读不了的文件夹不认领。"""
        if self._load_state().get("legacy_claimed"):
            return
        for folder in dict.fromkeys(wechat_records.group_dir(g, wechat_records.ARCHIVE_DIR) for g in self.groups()):
            try:
                wechat_records.claim_legacy(folder)
            except OSError:
                continue
        with self.lock:
            if self.state_path.is_file():
                try:
                    json.loads(self.state_path.read_text(encoding="utf-8"))
                except (ValueError, OSError):  # 状态文件坏了：别拿只带这个标志的新文件盖掉它，留着给人修
                    return
            state = self._load_state()
            state["legacy_claimed"] = True
            self._save_state(state)

    def _destinations(self) -> list:
        public = getattr(self.destinations, "public", None)
        return public() if public else []

    # ---- 活动日志 ----
    def _log(self, group, session, kind, detail) -> None:
        self.activity.append({"time": pipeline_now(), "kind": kind, "group": (group or {}).get("id", ""),
                              "group_name": (group or {}).get("name", ""), "chat": (session or {}).get("chat", ""),
                              "detail": detail})
        del self.activity[:-MAX_ACTIVITY]

    # ---- 状态持久化 ----
    def _load_state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.is_file() else {}
        except (ValueError, OSError):
            state = {}
        if not isinstance(state.get("groups"), list):
            state = self._migrate(state)
        for g in state["groups"]:  # 改版前的组没有这两项
            g.setdefault("poll_sec", None)
            g.setdefault("notify", False)
        return state

    def _migrate(self, old: dict) -> dict:
        """升级前只有一组「监控谁」：变成「默认」组，原来的目的地都发，按会话存的高水位挪到这个组名下。"""
        groups = []
        if old.get("watched"):
            gid = secrets.token_hex(4)
            groups.append({"id": gid, "name": "默认", "chats": list(old["watched"]),
                           "destinations": [d["id"] for d in self._destinations()], "types": [], "include": [],
                           "exclude": [], "senders": [], "archive": True, "channels": True, "poll_sec": None, "notify": False,
                           "running": bool(old.get("running"))})
            self.marks = {(k if "/" in k else f"{gid}/{k}"): v for k, v in self.marks.items()}
            self._save_marks()
        state = {"groups": groups}
        if old or groups:
            self._save_state(state)
        return state

    def _save_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, self.state_path)

    def _marks_path(self) -> Path:
        return self.state_path.with_name("monitor-marks.json")

    def _load_marks(self) -> dict:
        p = self._marks_path()
        if not p.is_file():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}

    def _save_marks(self) -> None:
        p = self._marks_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.marks, f, ensure_ascii=False)
        os.replace(tmp, p)


def _notice(session: dict, record: dict) -> str:
    """提醒的正文：「会话 · 发送者：正文前 60 字」；没有发送者（系统消息）就不带「发送者：」，没有文字的用类型。"""
    who = (record.get("sender") or {}).get("name") or ""
    body = " ".join((record.get("text") or "").split())[:NOTIFY_TEXT] or "[%s]" % (record.get("type") or "消息")
    return "%s · %s%s" % (session["chat"], who + "：" if who else "", body)


def _floor(mark: dict):
    """开始监控那一秒：这一秒和更早的都是历史，不当新消息发；没有（已经挪过去了）是 None。
    旧版存的高水位没有这一项：一条都没发过（hashes 空）的，高水位就是开始那一秒。"""
    if "floor" in mark:
        return mark["floor"]
    return mark["ts"] if not mark["hashes"] else None


def _advance(mark: dict, ts: int) -> None:
    """高水位往后挪到 ts；挪过了开始监控那一秒，floor 记成 None（不删：删了会被当成旧版的高水位）。"""
    floor = _floor(mark)
    mark["ts"] = max(mark["ts"], ts)
    mark["floor"] = floor if floor is not None and floor >= mark["ts"] else None


def _marked(folder: Path) -> bool:
    """组文件夹里有控制台的标记（存 JSONL 时放的）。没有返回 False；读不了抛 OSError，这次清理跳过、下次再试。"""
    try:
        return stat.S_ISREG(folder.joinpath(wechat_records.MARKER).lstat().st_mode)
    except FileNotFoundError:
        return False


def _expired_day(name: str, cutoff) -> bool:
    """名字是 <日期>.jsonl 或 <日期>，且这一天早于 cutoff（整天都过期了）。日期写不成真的日期（2026-13-45）不算。"""
    if not (DAY_FILE.fullmatch(name) or DAY_DIR.fullmatch(name)):
        return False
    try:
        return datetime.strptime(name[:10], "%Y-%m-%d").date() < cutoff
    except ValueError:
        return False


def _hash(raw: str) -> str:
    import hashlib
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def pipeline_now() -> str:
    return time.strftime("%H:%M:%S")
