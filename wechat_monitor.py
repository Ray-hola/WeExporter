"""监控引擎：盯住选中的会话，有新消息就投递给所有目的地。

不改 ~/.wechat-cli 下 wechat-cli 自己的增量游标；按会话维护自己的高水位，存在 app 状态文件里。
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
from threading import Event, Lock, Thread
import time

import wechat_pipeline as pipeline

POLL_SEC = 5
MAX_ACTIVITY = 200
# "YYYY-MM-DD HH:MM[:SS]" → epoch（本机时区）；分钟精度时补 :00
TIME_FMT = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


def line_time(stamp: str) -> int:
    for fmt in TIME_FMT:
        try:
            return int(datetime.strptime(stamp, fmt).timestamp())
        except ValueError:
            continue
    return 0


class Monitor:
    """start/stop 单个后台线程。watched 会话集合从 state 读取，可运行时更新。"""

    def __init__(self, cli_bin: str, destinations, state_path: Path):
        self.cli_bin = cli_bin
        self.destinations = destinations
        self.state_path = Path(state_path)
        self.lock = Lock()
        self.stop = Event()
        self.worker = None
        self.activity = []  # 最近投递记录，倒序给 UI
        self.stats = {}  # username -> {"forwarded": 条数, "last": 时间}，本次控制台进程内累计
        self.started = ""  # 本次开始监控的时间
        self.last_check = ""  # 最近一次轮询完成的时间
        self.marks = self._load_marks()  # username -> {"ts": epoch, "hashes": [..]}

    # ---- 被监控会话集合 ----
    def watched(self) -> list:
        state = self._load_state()
        return state.get("watched", [])

    def set_watched(self, usernames: list) -> list:
        clean = [u for u in dict.fromkeys(usernames) if isinstance(u, str) and u]
        state = self._load_state()
        state["watched"] = clean
        self._save_state(state)
        return clean

    def running(self) -> bool:
        return bool(self.worker and self.worker.is_alive())

    def start(self) -> None:
        with self.lock:
            if self.running():
                return
            self.stop = Event()
            self.started, self.last_check = pipeline_now(), ""
            self.worker = Thread(target=self._loop, daemon=True)
            self.worker.start()

    def request_stop(self) -> None:
        self.stop.set()

    def status(self) -> dict:
        return {"running": self.running(),
                "monitor": "running" if self.running() else "idle",
                "watched": self.watched(),
                "activity": list(reversed(self.activity[-40:])),
                "poll_sec": POLL_SEC, "started": self.started, "last_check": self.last_check,
                "stats": {u: dict(v) for u, v in dict(self.stats).items()}}

    # ---- 轮询主体 ----
    def _loop(self) -> None:
        # 启动时先把当前各会话高水位对齐到“现在”，避免把历史消息当成新消息一次性外发
        self._prime()
        self.last_check = pipeline_now()
        while not self.stop.wait(POLL_SEC):
            try:
                self._tick()
                self.last_check = pipeline_now()
            except pipeline.PipelineError as e:
                self._log(None, "error", str(e))
            except Exception as e:  # 线程不能因意外而死
                self._log(None, "error", "内部错误：%s" % type(e).__name__)

    def _prime(self) -> None:
        try:
            sessions = {s["username"]: s for s in pipeline.list_sessions(self.cli_bin)}
        except pipeline.PipelineError:
            return
        changed = False
        for user in self.watched():
            s = sessions.get(user)
            if s and user not in self.marks:
                self.marks[user] = {"ts": int(s.get("timestamp") or 0), "hashes": []}
                changed = True
        if changed:
            self._save_marks()

    def _tick(self) -> None:
        watched = set(self.watched())
        if not watched:
            return
        sessions = {s["username"]: s for s in pipeline.list_sessions(self.cli_bin)}
        for user in watched:
            s = sessions.get(user)
            if not s:
                continue
            mark = self.marks.setdefault(user, {"ts": int(s.get("timestamp") or 0), "hashes": []})
            if int(s.get("timestamp") or 0) <= mark["ts"]:
                continue  # 这个会话没有更新
            self._drain(s, mark)
        self._save_marks()

    def _drain(self, session: dict, mark: dict) -> None:
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mark["ts"]))
        data = pipeline.run_cli(self.cli_bin, "history", session["chat"], "--start-time", start, "--limit", "200")
        lines = data.get("messages") or []
        fresh, new_hashes, high = [], [], mark["ts"]
        for line in lines:
            parsed = pipeline.parse_line(line)
            h = _hash(parsed["raw"])
            ts = line_time(parsed["time"]) or mark["ts"]
            if ts < mark["ts"] or h in mark["hashes"]:
                continue  # 边界重叠或已发过
            fresh.append(parsed)
            new_hashes.append(h)
            high = max(high, ts)
        if not fresh:
            mark["ts"] = max(mark["ts"], int(session.get("timestamp") or 0))
            return
        results = self.destinations.deliver_all(session, fresh, self.cli_bin)
        stat = self.stats.setdefault(session["username"], {"forwarded": 0, "last": ""})
        stat["last"] = pipeline_now()
        if results and all(r["ok"] for r in results):
            stat["forwarded"] += len(fresh)
        # 只把成功投递（或无目的地）的消息计入高水位，失败的下轮重试
        if not results or all(r["ok"] for r in results):
            mark["ts"] = max(high, int(session.get("timestamp") or 0))
            mark["hashes"] = (mark["hashes"] + new_hashes)[-400:]
        for r in results:
            self._log(session, "sent" if r["ok"] else "error",
                      "%s → %s：%s" % (len(fresh), r["name"], r["detail"]))
        if not results:
            self._log(session, "captured", "%s 条新消息，未配置目的地" % len(fresh))

    # ---- 活动日志 ----
    def _log(self, session, kind, detail) -> None:
        self.activity.append({"time": pipeline_now(), "kind": kind,
                              "chat": (session or {}).get("chat", ""), "detail": detail})
        del self.activity[:-MAX_ACTIVITY]

    # ---- 状态持久化 ----
    def _load_state(self) -> dict:
        if not self.state_path.is_file():
            return {}
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}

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


def _hash(raw: str) -> str:
    import hashlib
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def pipeline_now() -> str:
    return time.strftime("%H:%M:%S")
