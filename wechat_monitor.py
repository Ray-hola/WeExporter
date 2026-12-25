"""监控引擎：按「监控组」盯会话。每个组单独配置：盯哪些会话、过滤（类型 / 关键词 / 发送者）、
发给哪些目的地、要不要存 JSONL（见 wechat_records.Archive）、要不要自动下载视频号分享链接、
多久查一次、新消息要不要提醒；各自开始、暂停。同一个会话可以在几个组里，各组互不影响。

过了过滤的消息进收件箱（wechat_inbox），再放进组里每个目的地的发件流（wechat_outbox），都落了盘游标才前进；
发不发得出去是发送线程（wechat_sender）的事，目的地坏了不挡监控。组开了提醒，新进来的按条记成事件给菜单栏 app 弹通知。
全局设置（刷新间隔、保留多久、免打扰、存放位置）见 wechat_settings；没接设置、收件箱时照常监控，
只是用默认间隔、不免打扰、不写收件箱、不清理。

不改 ~/.wechat-cli 下 wechat-cli 自己的增量游标；每个组、每个会话维护自己的高水位，存在 app 状态文件里。
取会话、取增量经来源层（wechat_sources）。

增量会漏（Mac 微信离线后同步回来的消息带着原来的发送时间、早于游标；超时、5000 条上限少取），所以每个在跑的组
每个台北日子再核查一次（见 reconcile）：重读最近 3 个台北日子，这个组收件箱里没有的（按消息 id）照新消息处理。
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta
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

from wechat_destinations import DestinationError
import wechat_fastdb
import wechat_media
import wechat_pipeline as pipeline
import wechat_records
import wechat_sources
# 过滤、取增量搬到了来源层；原来在这里的名字照用
from wechat_sources import TYPE_FILTERS, _advance, _floor, _hash, keep, line_time, passes, words as _words
from wechat_settings import DEFAULTS as SETTING_DEFAULTS, POLL_CHOICES

TICK_SEC = 5  # 监控线程每隔几秒醒一次，到点的组才查（各组多久查一次见 Monitor.due）
MAX_ACTIVITY = 200
CLEANUP_SEC = 24 * 3600  # 清理过期文件：线程起来时一次，之后每天一次
NOTIFY_MAX = 3  # 一轮最多逐条提醒几条，其余合成一条「另有 N 条新消息」
NOTIFY_TEXT = 60  # 提醒里正文取前几个字
ERROR_EVENT_GAP = 600  # 线程里同样的错，隔多少秒才再记一次事件
DAY_FILE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl")  # 清理只认这两种名字：<日期>.jsonl 和 <日期>/
DAY_DIR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
NAME_MAX, CHATS_MAX = 30, 500
TIME_FMT = "%Y-%m-%d %H:%M:%S"  # 收件箱里投递结果的时间（台北）
RECONCILE_HOUR = 4  # 每日核查：台北这个钟点之后的第一次巡查顺带做
RECONCILE_DAYS = 3  # 核查最近几个台北日子（今天算一个）


class Monitor:
    """一个后台线程轮询所有在监控的组。组的配置和开关存在 state 文件里，运行时可改。"""

    def __init__(self, cli_bin: str, destinations, state_path: Path, archive_for=None, channels=None, inbox=None, settings=None,
                 source=None, outbox=None):
        self.cli_bin = cli_bin
        self.source = source or wechat_sources.default_source(cli_bin)  # 会话列表、增量从这里取
        self.destinations = destinations  # 取目的地配置（get）
        self.outbox = outbox  # wechat_outbox.Outbox；None 表示不往目的地发（只进收件箱、存 JSON）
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
        self.error_seen = {}  # 出的错（文字，或调用方给的 key）-> 上次记成事件的时间
        self.error_lock = Lock()  # 监控线程、发送线程（alert）都会记错
        self._state_cache: tuple[tuple[int, int, int], dict] | None = None
        self._last_db_fp = None
        self._had_tick_error = False
        self.marks = self._load_marks()  # "组id/会话" -> {"ts", "hashes", "archived", "group"}
        self.marks_lock = Lock()  # 写 monitor-marks.json：监控线程、回填（seed_marks）、删组都会写
        self.booting = True  # 控制台起来后的第一轮巡查还没做：这一轮里离上次核查满 24 小时的组也核查（见 _reconcile_due）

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
            group = {"id": gid or secrets.token_hex(4), "name": name, "source_id": (old or {}).get("source_id") or self.source.source_id,
                     "chats": list(dict.fromkeys(chats)),
                     "destinations": list(dict.fromkeys(dests)), "types": list(dict.fromkeys(types)),
                     "include": _words(data.get("include"), "包含的关键词"), "exclude": _words(data.get("exclude"), "排除的关键词"),
                     "senders": _words(data.get("senders"), "发送者"), "archive": data.get("archive") is not False,
                     "channels": data.get("channels") is not False, "poll_sec": poll, "notify": notify,
                     "running": bool(old and old.get("running"))}
            state["groups"] = [group if g["id"] == gid else g for g in groups] if old else groups + [group]
            self._save_state(state)
            self._last_db_fp = None
        self.last_run.pop(group["id"], None)  # 下一轮（≤5 秒）就查：新加的会话马上对齐高水位，不等这个组的间隔
        return group

    def delete_group(self, gid: str) -> None:
        with self.lock:
            state = self._load_state()
            state["groups"] = [g for g in state["groups"] if g["id"] != gid]
            state.get("paused", {}).pop(gid, None)
            state.get("last_reconcile", {}).pop(gid, None)
            self._save_state(state)
            self.marks = {k: v for k, v in self.marks.items() if not k.startswith(gid + "/")}
            self._save_marks()
            self._last_db_fp = None
        self.last_run.pop(gid, None)
        if self.inbox:  # 收件箱也忘掉这个组；忘不掉不影响删组
            self._inbox_call(None, None, "清掉这个组的消息", self.inbox.forget_group, gid)

    def set_running(self, gid: str, on: bool, user: bool = True) -> None:
        """开始 / 暂停一个组。用户暂停的记下时间（见 paused_at）；user=False 是提取历史自己暂停、恢复，不记。"""
        with self.lock:
            state = self._load_state()
            group = next((g for g in state["groups"] if g["id"] == gid), None)
            if not group:
                raise ValueError("这个监控组不存在了，刷新一下。")
            if on and not group["chats"]:
                raise ValueError("先给这个组加会话。")
            group["running"] = bool(on)
            if user and not on:
                state.setdefault("paused", {})[gid] = time.time()
            self._save_state(state)
            if on:
                self._last_db_fp = None
        if on:
            self._ensure_worker()

    # ---- 游标（回填用） ----
    def seed_marks(self, gid: str, chats: list, ts: int) -> None:
        """这几个会话还没有游标的，从 ts 开始监控：ts 和更早的归回填，之后的归监控（同新加进组的会话对齐高水位）。
        已有游标的不动。落盘。"""
        with self.lock:
            for chat in chats:
                self.marks.setdefault(f"{gid}/{chat}", {"ts": int(ts), "hashes": [], "floor": int(ts)})
            self._save_marks()
            self._last_db_fp = None

    def move_marks(self, gid: str, chats: list, ts: int) -> None:
        """这几个会话的游标挪到 ts（{ts, hashes: [], floor: ts}：ts 和更早的归回填）：没在跑的组确认提取历史时用，
        暂停期间的消息归回填，开始监控时不当新消息涌进来。已经在 ts 或之后的（期间被开起来、监控过了）不动；组删了不动。落盘。"""
        with self.lock:
            if not any(g["id"] == gid for g in self._load_state()["groups"]):
                return
            for chat in chats:
                mark = self.marks.get(f"{gid}/{chat}")
                if mark is None or mark["ts"] < ts:
                    self.marks[f"{gid}/{chat}"] = {"ts": int(ts), "hashes": [], "floor": int(ts)}
            self._save_marks()
            self._last_db_fp = None

    def paused_at(self, gid: str) -> float | None:
        """用户最后一次手动暂停这个组（组页「暂停」、全部暂停）的时间；没暂停过是 None。提取历史做完看它：确认之后暂停过的不开回来。"""
        return self._load_state().get("paused", {}).get(gid)

    def cursor_ts(self, gid: str, chat: str) -> int | None:
        """回填的终点（不含）：这一秒起的消息归监控管（见 wechat_sources.new_since）；还没有游标返回 None。
        还停在开始监控那一秒（floor）上的，floor 和更早的监控都不发，终点是 floor + 1；挪过去了就是高水位本身
        （高水位那一秒监控还会看，已经发过的记在 hashes 里）。"""
        mark = self.marks.get(f"{gid}/{chat}")
        if mark is None:
            return None
        floor = _floor(mark)
        return int(floor) + 1 if floor is not None else int(mark["ts"])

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
            self._last_db_fp = None
        self._ensure_worker()

    def request_stop(self, remember: bool = True) -> None:
        """全部暂停。remember=False：控制台退出时停线程，但记着各组开着，下次起来接着监控。"""
        self.stop.set()
        if remember:
            with self.lock:
                state = self._load_state()
                for g in state["groups"]:
                    g["running"] = False
                    state.setdefault("paused", {})[g["id"]] = time.time()  # 用户暂停的，同 set_running
                self._save_state(state)

    def resume(self) -> None:
        """控制台重启前在监控的组，起来后接着监控。"""
        if any(g.get("running") and g["chats"] for g in self.groups()):
            self._ensure_worker()

    def _ensure_worker(self) -> None:
        with self.lock:
            # 刚全部暂停、上一个线程还在这一步里没退出的也起新的：不然它做完就退出，组开着却没线程在查
            if self.worker and self.worker.is_alive() and not self.stop.is_set():
                return
            self.stop = Event()
            self.started, self.last_check = pipeline_now(), ""
            self.last_cleanup = 0.0  # 线程起来后第一次醒来清理一次；那时正在清（控制台启动时那次）就不再清，见 cleanup
            self.worker = Thread(target=self._loop, args=(self.stop, self.worker), daemon=True)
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
    def _loop(self, stop: Event, prev: Thread | None = None) -> None:
        """stop 是起这个线程时的那个：换了新的 stop，被叫停的旧线程也不会跟着活回来。prev：被叫停、还没退出的上一个线程，
        等它这一步做完再查，两个线程不同时查。"""
        if prev:
            prev.join()
        self.last_check = pipeline_now()
        while not stop.wait(TICK_SEC):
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
        can_fp = (
            isinstance(self.source, wechat_sources.WeChatSource)
            and pipeline.can_run_inprocess(self.source.cli_bin)
        )
        cur_fp = None
        if can_fp:
            m_dir = wechat_media.msg_dir()
            if m_dir is not None:
                cur_fp = wechat_fastdb.db_fingerprint(m_dir.parent / "db_storage")
            if (
                cur_fp is not None
                and cur_fp == self._last_db_fp
                and not self._had_tick_error
                and not any(f"{g['id']}/{u}" not in self.marks for g in groups for u in g["chats"])
                and not any(self._reconcile_due(g, now) for g in groups)
            ):
                for g in groups:
                    self.last_run[g["id"]] = now
                self.booting = False
                return

        missing = wechat_fastdb.unkeyed_msg_dbs()
        if missing:  # 微信新建了消息库、还没有它的密钥：里面的新消息读不到，游标却会照会话时间往前推，新消息就静默丢了。
            # 整轮不查、游标都不动；补提密钥后从原来的游标接着取，一条不少
            self._error_once("微信新建了 %d 个消息库、还没有它的密钥，监控先停下（消息不会丢）：请到「设置 → 微信数据 → "
                             "打开设置向导」重新提取密钥" % len(missing), now, key="unkeyed-dbs")
            if self.error_seen.get("unkeyed-dbs") == now:  # 刚记下的（同一个错隔 ERROR_EVENT_GAP 才再记）：活动里也记一条，不每轮刷屏
                self._log(None, None, "error", "监控先停下：%s 还没有密钥，请重新提取密钥" % "、".join(missing))
            for g in groups:
                self.last_run[g["id"]] = now
            self._had_tick_error, self._last_db_fp, self.booting = True, None, False
            return
        # 要全部会话：只拿最近 50 个的话，两轮之间被别的会话挤出去的被监控会话这一轮就不查，它不再说话就一直不发（核查只补游标之前的）
        sessions = {s["username"]: s for s in self.source.sessions(wechat_sources.SESSIONS_ALL)}
        fetch_cache = {}
        tick_error = False
        marks_dirty = False
        for g in groups:
            for user in g["chats"]:
                s, key = sessions.get(user), f"{g['id']}/{user}"
                if not s:  # 会话列表里没有（隐藏了、或排在全部会话的上限以外）：还没有游标的从这一秒开始，不然它来的第一条会被当成开始那一秒、不发
                    if key not in self.marks:
                        self.marks[key] = {"ts": int(now), "hashes": [], "floor": int(now)}
                        marks_dirty = True
                    continue
                ts = int(s.get("timestamp") or 0)
                mark = self.marks.get(key)
                if mark is None:  # 新加进组的会话从现在开始，不把历史消息当新消息外发：这一秒和更早的都算历史（floor）
                    self.marks[key] = {"ts": ts, "hashes": [], "floor": ts}
                    marks_dirty = True
                    continue
                if ts > mark["ts"]:
                    try:  # 一个会话出错不耽误别的会话、别的组
                        ok = self._drain(g, s, mark, key, now, fetch_cache)
                        marks_dirty = True
                        if not ok:
                            tick_error = True
                    except pipeline.PipelineError as e:
                        marks_dirty = True
                        tick_error = True
                        self._drain_failed(g, s, str(e), now)
                    except Exception as e:
                        marks_dirty = True
                        tick_error = True
                        self._drain_failed(g, s, "内部错误：%s" % type(e).__name__, now)
            self.last_run[g["id"]] = now  # 出错的组也记，按自己的间隔再试，不是每次醒来都试
        if marks_dirty or not self._marks_path().is_file():
            self._save_marks()
        for g in groups:  # 增量这一轮之后，到点的组顺带做每日核查
            if self._reconcile_due(g, now):
                try:
                    self.reconcile(g, now, sessions)
                except Exception as e:  # 线程不能因意外而死；这次已经记成做过（见 reconcile），不会每轮重来
                    tick_error = True
                    self._log(g, None, "error", "核查出错：内部错误：%s" % type(e).__name__)
        self._had_tick_error = tick_error
        self._last_db_fp = cur_fp if (can_fp and not tick_error) else None
        self.booting = False

    def _drain_failed(self, group: dict, session: dict, text: str, now: float) -> None:
        self._log(group, session, "error", text)
        self._error_once("%s · %s" % (group["name"], text), now, group_id=group["id"])

    def _drain(self, group: dict, session: dict, mark: dict, key: str, now: float | None = None, fetch_cache: dict | None = None) -> bool:
        """取一个会话的增量、处理掉。接了发件流的每次都记一条运行记录（取到几条、耗时、错误）；出错照样往外抛。"""
        now = time.time() if now is None else now
        began, run = time.monotonic(), {"count": 0, "error": ""}
        try:
            self._drain_once(group, session, mark, key, now, run, fetch_cache)
        except Exception as e:
            run["error"] = _reason(e)
            raise
        finally:
            self._run_log("live", session, run["count"], began, run["error"])
        return not run["error"]

    def _run_log(self, kind: str, session: dict, count: int, began: float, error: str) -> None:
        """接了发件流的记一条运行记录（来源、会话、条数、耗时、错误）。"""
        if self.outbox:
            try:
                self.outbox.run_log(kind, self.source.source_id, session["chat"], count, int((time.monotonic() - began) * 1000), error[:200])
            except (sqlite3.Error, OSError):  # 运行记录只是给界面、排查看的；发件流坏了的话入队那步已经记过错
                pass

    def _drain_once(self, group: dict, session: dict, mark: dict, key: str, now: float, run: dict, fetch_cache: dict | None = None) -> None:
        # 取增量（去重、超时少取）见 wechat_sources.WeChatSource.new_since；超时时它把少取的条数记进 mark，再抛出来。
        # 问上游用 username：会话名可能重名、互相包含，会问错会话；同一轮多个组盯同一会话且游标相同时共享一次抓取结果。
        full = lambda n: self._log(group, session, "error", "新消息有 %d 条以上，只取了最新的 %d 条，更早的跳过了" % (n, n))
        session_ts = int(session.get("timestamp") or 0)
        ckey = (
            (session["username"], mark["ts"], tuple(mark.get("hashes") or ()), _floor(mark), mark.get("limit"), session_ts)
            if fetch_cache is not None else None
        )
        if ckey is not None and ckey in fetch_cache:
            tmpl_records, tmpl_nxt, trunc_n = fetch_cache[ckey]
            if trunc_n is not None:
                full(trunc_n)
            records = [copy.deepcopy(r) for r in tmpl_records]
            nxt = {k: v for k, v in mark.items() if k != "limit"}
            nxt["ts"], nxt["floor"], nxt["hashes"] = tmpl_nxt["ts"], tmpl_nxt["floor"], list(tmpl_nxt["hashes"])
            if "since" in tmpl_nxt:
                nxt["since"] = tmpl_nxt["since"]
        else:
            trunc_seen = [None]

            def on_trunc(n):
                trunc_seen[0] = n
                full(n)

            records, nxt = self.source.new_since(session["username"], mark, session_ts, on_truncated=on_trunc)
            if ckey is not None:
                fetch_cache[ckey] = ([copy.deepcopy(r) for r in records], dict(nxt), trunc_seen[0])

        run["count"] = len(records)
        # 少取的条数（limit）只在这一轮整个做完、游标换成 nxt（不带 limit）时才去掉：入队失败下一轮还少取，
        # 不然按 5000 取又超时、再降到 500，来回折腾
        if not records:
            self.marks[key] = nxt  # 没有新消息也把高水位挪到会话时间
            return
        for record in records:
            record["monitor"] = {"id": group["id"], "name": group["name"]}
        passed_ids = {id(r) for r in records if passes(group, r)}
        # 分组、存 JSONL、排视频号下载：每条只做一次（入队失败下轮重试时 records 里还有它）
        done = mark.setdefault("archived", [])
        done_set = set(done)
        todo = [r for r in records if r.get("id") not in done_set]
        if todo:
            kept = []
            try:
                last = wechat_records.assign_groups(todo, mark.get("group"))  # 接着上一轮最后一条分组，过滤前分
                kept = [r for r in todo if id(r) in passed_ids]
                wechat_records.add_yuanbao(kept)
                if group.get("archive") and self.archive_for and kept:
                    self.archive_for(group).add(kept)
                # 留够这一轮的条数：入队失败下轮重试时 records 里的都还要认得出存过
                mark["archived"], mark["group"] = (done + [r.get("id") for r in todo])[-max(400, len(records)):], last
                if group.get("channels"):
                    self._queue_channels(group, session, kept)
            except OSError as e:
                self._log(group, session, "error", "存 JSON 失败：%s" % (e.strerror or type(e).__name__))
            self._to_inbox(group, session, kept, now)  # 存 JSON 失败也要进收件箱
        wanted = [r for r in records if id(r) in passed_ids]
        dests = self._dests(group)
        stat = self.stats.setdefault(key, {"forwarded": 0, "last": ""})
        stat["last"] = pipeline_now()
        failed = self._push(group, session, wanted, dests, now)
        if failed:  # 游标不动，下一轮整批重来；同一组 10 分钟内只提醒一次
            run["error"] = "放进发件流失败：" + "；".join(failed)
            self._log(group, session, "error", run["error"])
            self._error_once("%s · %s" % (group["name"], run["error"]), now, key=(group["id"], "outbox"), group_id=group["id"])
            return
        self.marks[key] = {**nxt, **{k: mark[k] for k in ("archived", "group") if k in mark}}
        if wanted and dests:
            stat["forwarded"] += len(wanted)
        else:
            self._captured(group, session, records, wanted, dests)

    def _dests(self, group: dict) -> list:
        """组里各目的地的配置；已经删掉的跳过。没接发件流是空的：不往目的地发。"""
        dests = []
        for dest_id in group["destinations"] if self.outbox else []:
            try:
                dests.append(self.destinations.get(dest_id))
            except DestinationError:
                continue
        return dests

    def _push(self, group: dict, session: dict, records: list, dests: list, now: float, say: bool = True) -> list:
        """放进每个目的地的发件流，收件箱给新入队的记「排队中」；返回写不进去的（「目的地：原因」）。
        一个目的地写不进去不耽误别的；已经入过队的记录 enqueue 自己跳过，重试不会重复。say：活动里每个目的地记一条。"""
        failed = []
        for dest in dests if records else []:
            try:
                ids = self._enqueue(dest, group, records, now)
            except (sqlite3.Error, OSError) as e:
                failed.append("%s：%s" % (dest.get("name", dest["id"]), getattr(e, "strerror", None) or str(e) or type(e).__name__))
                continue
            if ids and say:  # 只说这一轮真新入了队的：上一轮入过队的（入队失败重试时别的目的地）不再说一遍
                self._log(group, session, "captured", "%d 条 → %s：已排进发件流" % (len(ids), dest.get("name", dest["id"])))
            if ids and self.inbox:  # 只记这一轮新入队的：上一轮入过队的可能已经发走、记了结果
                self._inbox_call(group, session, "记投递结果", self.inbox.record_delivery, ids, group["id"],
                                 [{"id": dest["id"], "name": dest.get("name", ""), "ok": False, "detail": "已排进发件流",
                                   "time": datetime.fromtimestamp(now, wechat_records.TAIPEI).strftime(TIME_FMT), "state": "queued"}])
        return failed

    def _enqueue(self, dest: dict, group: dict, records: list, now: float) -> list:
        """放进这个目的地的发件流，返回这次新入队的记录 id（链接型目的地是有文章链接、要发的那些）。"""
        new = self.outbox.enqueue(dest, group, records, "live", self.source.source_id, now)
        return [rid for batch_id in new for rid in self.outbox.record_ids(batch_id, dest["id"])]

    def _captured(self, group: dict, session: dict, fresh: list, wanted: list, dests: list) -> None:
        skipped = len(fresh) - len(wanted)
        self._log(group, session, "captured", "%s 条新消息" % len(fresh)
                  + ("，%s 条被过滤" % skipped if skipped else "") + ("" if dests else "，没有目的地"))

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

    # ---- 每日核查 ----
    def _reconcile_due(self, group: dict, now: float) -> bool:
        """这个组该做每日核查了吗：在跑、这个台北日子还没做过，并且过了台北 04:00；控制台起来后的第一轮巡查（booting），
        离上次核查满 24 小时（或从没做过）的 04:00 之前也做。上次核查的时间存在状态文件的 last_reconcile 里，重启不丢。"""
        if not group.get("running"):
            return False
        last = self._load_state().get("last_reconcile", {}).get(group["id"])
        today = wechat_records.taipei_day(now)
        if last is not None and wechat_records.taipei_day(last) == today:
            return False
        if now >= wechat_records.taipei_midnight(today) + RECONCILE_HOUR * 3600:
            return True
        return self.booting and (last is None or now - last >= 86400)

    def reconcile(self, group: dict, now: float, sessions: dict | None = None) -> int:
        """每日核查：每个有游标的会话重读 [台北今天往前 2 天的 0 点, 游标)，过了组过滤、这个组收件箱里还没有的（按消息 id）
        就是增量漏掉的，照新消息处理（见 _reconcile_chat），只是不逐条提醒：组开了提醒、补到了，发一条汇总事件。
        起点不早于这个会话开始监控那一秒之后（开始前的归回填，不当漏掉的）；升级前存的游标不知道哪一秒开始的，
        这次从它现在的高水位记起、不补。只看收件箱有没有：后来才加的目的地不会因此收到过去几天的旧消息。
        某个会话读不出来、写不进去只记这个会话的错，别的照做；做完（出错也算）记下时间，下一个台北日子再做。
        返回补上的条数。没接收件箱（比不了有没有）什么都不做。sessions：username → 会话（取会话名），不给就显示 username。"""
        if not self.inbox:
            return 0
        gid, total, stamped = group["id"], 0, False
        day = datetime.fromtimestamp(now, wechat_records.TAIPEI).date() - timedelta(days=RECONCILE_DAYS - 1)
        start = wechat_records.taipei_midnight(day.isoformat())
        dests = self._dests(group)
        try:
            for user in group["chats"]:
                mark = self.marks.get(f"{gid}/{user}")
                if mark is None:  # 还没有游标：还没开始监控
                    continue
                since = _floor(mark) if _floor(mark) is not None else mark.get("since")
                if since is None:
                    since = mark["since"] = int(mark["ts"])
                    stamped = True
                lo, hi = max(start, int(since) + 1), self.cursor_ts(gid, user)
                if lo < hi:
                    total += self._reconcile_chat(group, (sessions or {}).get(user) or {"chat": user, "username": user}, lo, hi, dests, now)
        finally:
            if stamped:
                self._save_marks()
            self._reconciled(gid, now)
        self._log(group, None, "captured", "核查：补上 %d 条漏掉的消息" % total if total else "核查：没有漏掉的")
        if total and group.get("notify"):
            self._event("message", "%s · 核查补收到 %d 条漏掉的消息" % (group["name"], total), gid, now=now)
        return total

    def _reconcile_chat(self, group: dict, session: dict, lo: int, hi: int, dests: list, now: float) -> int:
        """一个会话 [lo, hi) 里漏掉的，台北的一天一窗，同增量：存 JSON（组开了）→ 排视频号下载（组开了）→ 进收件箱（未读）→
        放进每个目的地的发件流（kind = live），收件箱记排队中。先存再进收件箱：存的时候退出了，下次核查这些还不在收件箱里，
        照样再存、不丢。存 JSON 写不进去同增量：记一条，照样进收件箱、入队。记一条运行记录（补上的条数）。返回补上的条数。"""
        began, count, errors = time.monotonic(), 0, []

        def full(a, b):
            when = datetime.fromtimestamp(a, wechat_records.TAIPEI).strftime("%Y-%m-%d %H:%M")
            self._log(group, session, "error", "核查：%s 起这段消息太多，只取到最新的一部分" % when)
        try:  # 问上游用 username：会话名可能重名、互相包含，会问错会话
            last = None
            for page in self.source.history(session["username"], lo, hi, on_truncated=full):
                last, kept = keep(group, page, last)
                have = self.inbox.members(group["id"], [r["id"] for r in kept])
                missed = [r for r in kept if r["id"] not in have]
                if not missed:
                    continue
                wechat_records.add_yuanbao(missed)
                if group.get("archive") and self.archive_for:
                    try:
                        self.archive_for(group).add(missed)
                    except OSError as e:
                        self._log(group, session, "error", "存 JSON 失败：%s" % (e.strerror or type(e).__name__))
                if group.get("channels"):
                    self._queue_channels(group, session, missed)
                self._to_inbox(group, session, missed, now, notify=False)
                count += len(missed)
                # 入队失败不重来：这些已经进了收件箱，下次核查不再当漏掉的（要补发就对这几天「提取历史」）
                errors += ["放进发件流失败：" + x for x in self._push(group, session, missed, dests, now, say=False)]
        except Exception as e:  # 这个会话读不出来、写不进去：记下，别的会话照做
            errors.append(_reason(e))
        if errors:
            self._drain_failed(group, session, "核查：" + "；".join(dict.fromkeys(errors)), now)
        self._run_log("reconcile", session, count, began, "；".join(dict.fromkeys(errors)))
        return count

    def _reconciled(self, gid: str, now: float) -> None:
        """记下这个组这次核查的时间（落盘）。核查中组被删了不记，状态文件读不出来也不写（别拿只有这一项的新文件盖掉它）。"""
        with self.lock:
            state = self._load_state()
            if any(g["id"] == gid for g in state["groups"]):
                state.setdefault("last_reconcile", {})[gid] = now
                self._save_state(state)

    # ---- 收件箱、事件 ----
    def _to_inbox(self, group: dict, session: dict, kept: list, now: float, notify: bool = True) -> None:
        """过了过滤的新消息进收件箱（未读）；组开了提醒，对这个组是新的按条记成事件（别的组早收过也算；重试时已经进过这个组的不算），
        一轮最多 NOTIFY_MAX 条，其余合成一条。notify=False：不逐条提醒（每日核查自己发一条汇总）。"""
        if not self.inbox or not kept:
            return
        added = set(self._inbox_call(group, session, "写入", self.inbox.add, group["id"],
                                     [wechat_records.public(r, media_url=True) for r in kept]) or [])
        new = [r for r in kept if r.get("id") in added]
        if not group.get("notify") or not notify:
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
            self._log(group, session, "error", "监控记录%s失败：%s" % (what, getattr(e, "strerror", None) or str(e) or type(e).__name__))

    def _quiet(self, now: float) -> bool:
        return bool(self.settings and self.settings.in_quiet(datetime.fromtimestamp(now)))

    def _event(self, kind: str, text: str, group_id: str = "", msg_id: str = "", now: float | None = None) -> None:
        """记一条事件给菜单栏 app；没接收件箱就不记。免打扰时段内的标 quiet（app 不弹）。"""
        if self.inbox:
            now = time.time() if now is None else now
            self._inbox_call(None, None, "记事件", self.inbox.add_event, kind, text, group_id, msg_id, self._quiet(now))

    def alert(self, text: str, key, group_id: str = "") -> None:
        """给发送线程、回填用的 _error_once：同一个 key ERROR_EVENT_GAP 秒内只记一次 error 事件，免打扰时段照样标 quiet。"""
        self._error_once(text, time.time(), key=key, group_id=group_id)

    def _error_once(self, text: str, now: float, key=None, group_id: str = "") -> None:
        """出的错记成 error 事件；每轮都会重来，所以同一个错 ERROR_EVENT_GAP 秒内只记一次。key 是「同一个错」的判据，不给就看文字。"""
        text = text[:200]
        key = text if key is None else key
        with self.error_lock:
            self.error_seen = {k: at for k, at in self.error_seen.items() if now - at < ERROR_EVENT_GAP}
            if key in self.error_seen:
                return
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
            cutoff = datetime.fromtimestamp(now, wechat_records.TAIPEI).date() - timedelta(days=days)  # 台北今天往前 N 天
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
        sig = None
        try:
            st = self.state_path.stat()
            if stat.S_ISREG(st.st_mode):
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            self._state_cache = None
        if sig is not None:
            cached = self._state_cache
            if cached is not None and cached[0] == sig:
                return copy.deepcopy(cached[1])
        valid_file = False
        try:
            if sig is not None:
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                valid_file = isinstance(state, dict)
            else:
                state = {}
        except (ValueError, OSError):
            state = {}
        if not isinstance(state, dict) or not isinstance(state.get("groups"), list):
            state = self._migrate(state if isinstance(state, dict) else {})
            valid_file = False
        for g in state["groups"]:  # 改版前的组没有这几项
            g.setdefault("poll_sec", None)
            g.setdefault("notify", False)
            if "source_id" not in g:  # 现有组都是本机微信（用到才读来源 id）
                g["source_id"] = self.source.source_id
        if valid_file and sig is not None:
            self._state_cache = (sig, copy.deepcopy(state))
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
        try:
            st = self.state_path.stat()
            self._state_cache = ((st.st_mtime_ns, st.st_size, st.st_ino), copy.deepcopy(state))
        except OSError:
            self._state_cache = None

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
        with self.marks_lock:  # 同一时刻只一个线程写临时文件；先整个序列化好（一次 dumps，别的线程这时改游标也不会写出半截）
            data = json.dumps(self.marks, ensure_ascii=False)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, p)


def _reason(e: Exception) -> str:
    """活动、运行记录里的出错原因：上游的原话；别的只说类型（不带记录内容）。"""
    return str(e) if isinstance(e, pipeline.PipelineError) else "内部错误：%s" % type(e).__name__


def _notice(session: dict, record: dict) -> str:
    """提醒的正文：「会话 · 发送者：正文前 60 字」；没有发送者（系统消息）就不带「发送者：」，没有文字的用类型。"""
    who = (record.get("sender") or {}).get("name") or ""
    body = " ".join((record.get("text") or "").split())[:NOTIFY_TEXT] or "[%s]" % (record.get("type") or "消息")
    return "%s · %s%s" % (session["chat"], who + "：" if who else "", body)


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


def pipeline_now() -> str:
    """活动、开始监控、最后一次查询的时间（给人看的）：台北时间。免打扰按人所在的本机时区，不用这个。"""
    return datetime.now(wechat_records.TAIPEI).strftime("%H:%M:%S")
