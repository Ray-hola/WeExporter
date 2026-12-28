"""本机网页控制台：初始化、选会话、配目的地、跑监控。只监听 127.0.0.1。"""
from __future__ import annotations

from datetime import datetime
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import functools
import secrets
import signal
import sqlite3
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, quote, urlsplit

import wechat_contacts
import wechat_links
import wechat_records
import wechat_sources
import wechat_yuanbao
import wechat_media
import wechat_pipeline as pipeline
from wechat_backfill import Backfill
from wechat_destinations import DestinationError, DestinationStore
from wechat_feed import FeedServer
from wechat_inbox import Inbox, MANUAL
from wechat_monitor import Monitor
from wechat_outbox import ACTIVE_JOBS, Outbox
from wechat_sender import Sender
from wechat_settings import Settings
from wechat_setup import Setup, SetupBusy, app_version
from wechat_updater import UpdateBusy, Updater

ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/js/core.js": ("js/core.js", "text/javascript"),
    "/js/sessions.js": ("js/sessions.js", "text/javascript"),
    "/js/chats.js": ("js/chats.js", "text/javascript"),
    "/js/contacts.js": ("js/contacts.js", "text/javascript"),
    "/js/channels.js": ("js/channels.js", "text/javascript"),
    "/js/destinations.js": ("js/destinations.js", "text/javascript"),
    "/js/records.js": ("js/records.js", "text/javascript"),
    "/js/stream.js": ("js/stream.js", "text/javascript"),
    "/js/keyed.js": ("js/keyed.js", "text/javascript"),
    "/js/menu.js": ("js/menu.js", "text/javascript"),
    "/js/group-editor.js": ("js/group-editor.js", "text/javascript"),
    "/js/monitor.js": ("js/monitor.js", "text/javascript"),
    "/js/backfill.js": ("js/backfill.js", "text/javascript"),
    "/js/settings.js": ("js/settings.js", "text/javascript"),
    "/js/setup.js": ("js/setup.js", "text/javascript"),
    "/js/routes.js": ("js/routes.js", "text/javascript"),
    "/js/stamps.js": ("js/stamps.js", "text/javascript"),
    "/js/seen.js": ("js/seen.js", "text/javascript"),
    "/js/media.js": ("js/media.js", "text/javascript"),
    "/js/fit.js": ("js/fit.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
POST_ACTIONS = {"setup-run", "image-key", "export", "export-links", "monitor-start", "monitor-stop",
                "group-save", "group-delete", "group-run", "archive-reveal", "settings-save",
                "channels-add", "channels-reveal", "yuanbao-cookie",
                "destination-add", "destination-delete", "destination-test",
                "inbox-read", "inbox-unread", "inbox-star", "inbox-send",
                "backfill-start", "backfill-confirm", "backfill-cancel", "outbox-retry", "outbox-discard",
                "outbox-retry-all", "outbox-discard-all", "destination-update-token", "destination-rotate-token",
                "app-update-check", "app-update-start", "app-update-apply", "app-update-cancel"}
MAX_BODY = 16 * 1024
INBOX_LIMIT = 200  # 收件箱一页最多几条
CURSOR_MAX = 10 ** 12  # before、after 这类数字参数的上限（SQLite 的整数装得下）
# 同一条里有几个视频号链接、状态不一样时，页面只显示最要紧的那个
CHANNELS_STATES = ("要登录", "失败", "下载中", "排队", "已下载")
SUMMARY_HEAD = 20  # 视频号配元宝总结：文案去掉空白后取前几个字比
EXPORT_MAX = 20000  # 按会话导出的上限
EXPORT_SEARCH_MAX = 5000  # 关键词导出的上限（search 每页 500，越往后越慢）
SESSION_LIST_MAX = wechat_sources.SESSIONS_ALL  # 页面上列全部会话（监控、回填找会话名也取全部）
AVATAR_DB_TTL = 60  # 头像库解开后的路径记这么多秒（见 App.avatar_db）
SPECIAL_NAMES = {"filehelper": "文件传输助手"}  # 通讯录里没有备注时，上游只显示 username
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")  # 提取历史的起始日期（台北）
BIND_REASONS = {errno.EADDRINUSE: "端口已被占用", errno.EADDRNOTAVAIL: "本机没有这个地址", errno.EACCES: "没有权限监听这个端口"}  # 拉取口起不来的原因
FEED_RETRY_SEC = 60  # 拉取口开着但没起来（Tailscale、局域网地址晚到，端口一时被占）：隔这么久再试一次绑定
TOKEN_MAX = 512  # 「更新令牌」的令牌最长几个字（同添加时的输入框）


def session_time(row: dict) -> str:
    """会话列表的时间（月-日 时:分）按台北：上游按本机时区写，有 timestamp 就按它换。"""
    ts = row.get("timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        return datetime.fromtimestamp(ts, wechat_records.TAIPEI).strftime("%m-%d %H:%M")
    return row.get("time", "")


def folder_entry(username: str) -> bool:
    """微信收公众号、服务号、客服消息的文件夹入口（brandsessionholder、@opencustomerservicemsg 等）：
    会话列表里有，但本身没有消息，点了只会报「找不到聊天对象」，控制台里不列。"""
    return username.endswith("sessionholder") or username.startswith("@")
TYPE_NAMES = {"text": "文本", "link": "链接", "file": "文件", "image": "图片", "voice": "语音", "video": "视频",
              "sticker": "表情", "location": "位置", "call": "通话", "system": "系统消息"}


def int_arg(q: dict, name: str, low: int, high: int):
    """查询串里的整数参数：没给返回 None，不是整数或超出范围抛 ValueError。"""
    if name not in q:
        return None
    try:
        value = int(q[name])
    except ValueError:
        value = low - 1
    if not low <= value <= high:
        raise ValueError(f"{name} 不对（{low}–{high}）。")
    return value


def cli_bin() -> str:
    return os.environ.get("WECHAT_CLI_BIN") or pipeline.wechat_cli_bin()


def error_message(error) -> str:
    if isinstance(error, (pipeline.PipelineError, DestinationError, wechat_yuanbao.YuanbaoError)):
        return str(error)
    if isinstance(error, PermissionError):
        return "本机目录无法写入设置，请使用可写的项目目录。"
    if type(error) is ValueError:
        return str(error)
    return "操作失败，请检查设置或重试。"


def wxid_arg(q: dict, name: str) -> str:
    """查询串里的微信号参数（id、u）：空、超过 200 字、有控制字符抛 ValueError。"""
    value = q.get(name, "")
    if not value or len(value) > 200 or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("微信号不对。")
    return value


def check_ids(ids) -> None:
    """请求里的消息 id 列表：不是列表、有不是字符串或太长的 id 抛 ValueError。"""
    if not isinstance(ids, list) or not all(isinstance(i, str) and len(i) <= 200 for i in ids):
        raise ValueError("消息 id 列表不对。")


def summary_key(author, description):
    """视频号配元宝总结的键：(作者, 文案去掉所有空白后的前 SUMMARY_HEAD 个字)。作者或文案不是字符串、文案去掉空白后是空的，没有键（None）。"""
    if not isinstance(author, str) or not isinstance(description, str):
        return None
    head = "".join(description.split())[:SUMMARY_HEAD]
    return (author, head) if head else None


class BrokenOutbox:
    """outbox.db 打不开（库坏了、没权限）时顶上的发件流：每个操作都抛 sqlite3.OperationalError（带打开时的原因）。
    监控照「发件流写不进去」处理：进收件箱、存 JSON 照做，有目的地的组游标不动、下一轮重来（不丢）；发送线程、拉取口不起；
    提取历史、发件流的操作、手动发送回 400 说原因。修好（或挪走）outbox.db 后重启控制台。"""
    version = 0

    def __init__(self, reason: str):
        self.reason = reason

    def __getattr__(self, name):
        def broken(*args, **kwargs):
            raise sqlite3.OperationalError(self.reason)
        return broken


def taipei_now() -> str:
    return datetime.now(wechat_records.TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def upstream_time(day, end: bool = False) -> str:
    """会话页、导出的起止日期是台北的日子；上游 wechat-cli 按本机时区读 --start-time / --end-time，这里换成本机时间：
    起 = 那天台北 0 点，止（end）= 那天台北 23:59:59。空 = 不限。不是 YYYY-MM-DD 的真日子抛 ValueError。"""
    if day is None or day == "":
        return ""
    try:
        if not isinstance(day, str) or not DATE_RE.fullmatch(day):
            raise ValueError
        ts = wechat_records.taipei_midnight(day)
    except ValueError:
        raise ValueError("日期格式应为 YYYY-MM-DD") from None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts + (86399 if end else 0)))


def bind_reason(error: OSError) -> str:
    return BIND_REASONS.get(error.errno) or error.strerror or type(error).__name__


class App:
    """把后端模块收在一处，端点都走它。"""

    def __init__(self, config_path: Path, console_port: int | None = None):
        self.console_port = console_port  # 控制台自己的端口：拉取口不能用同一个
        self.settings = Settings(config_path.with_name("settings.json"))  # 全局设置，见 wechat_settings
        self.destinations = DestinationStore(config_path.with_name("destinations.json"))
        self.channels = wechat_yuanbao.Jobs(self.settings.channels_dir())  # 视频号下载，见 wechat_yuanbao
        self.inbox = Inbox(config_path.with_name("inbox.db"))  # 收件箱，见 wechat_inbox
        self.source = wechat_sources.default_source(cli_bin())  # 从哪儿取消息，见 wechat_sources
        self.outbox_error = ""  # 发件流打不开的原因；空 = 好的
        try:  # 进程里只能有这一个 Outbox（打开时把上次没发完的 sending 改回 pending）
            self.outbox = Outbox(config_path.with_name("outbox.db"))  # 发件流，见 wechat_outbox
        except (sqlite3.Error, OSError) as e:  # 坏的 outbox.db 不能挡住控制台起来
            self.outbox_error = "发件流打不开（outbox.db：%s），提取历史、往目的地发都先停着；修好或挪走这个文件后重启控制台" % (
                getattr(e, "strerror", None) or str(e) or type(e).__name__)
            self.outbox = BrokenOutbox(self.outbox_error)
        archives, archives_lock = {}, Lock()

        def archive_for(g):  # 同一个组文件夹只用一个 Archive：监控和提取历史写同一天的 JSONL 时排同一把锁，不会交错
            folder = wechat_records.group_dir(g, self.settings.archive_dir())
            with archives_lock:
                if str(folder) not in archives:
                    archives[str(folder)] = wechat_records.Archive(folder, cli_bin)
                return archives[str(folder)]
        # 每条新消息存 JSONL；里面的视频号分享链接自动排进下载；过了组过滤的进收件箱，再放进每个目的地的发件流
        self.monitor = Monitor(cli_bin(), self.destinations, config_path.with_name("monitor-state.json"),
                               archive_for=archive_for, channels=self.channels, inbox=self.inbox, settings=self.settings,
                               outbox=self.outbox, source=self.source)
        activity = lambda kind, text: self.monitor._log(None, None, kind, text)
        # 发送线程，见 wechat_sender；保留期（设置里的「保留多久」）到了，拉取口没人来取的、搁置的批次由它每小时清掉
        self.sender = Sender(self.outbox, self.destinations, self.inbox, log=activity, alert=self.monitor.alert,
                             retention=lambda: self.settings.get()["retention_days"])
        self.backfill = Backfill(self.outbox, self.monitor, self.source, self.destinations, self.inbox, archive_for,
                                 wechat_records.EXPORT_DIR, cli_bin(), log=activity)  # 提取历史，见 wechat_backfill
        self.feed = None  # 拉取口（wechat_feed.FeedServer），设置里开了才起
        self.feed_error = ""  # 拉取口起不来的原因
        self.feed_lock = Lock()
        self.contacts_cache = None  # ((路径, mtime_ns, size), 联系人目录)，见 contacts()
        self.contacts_lock = Lock()
        self.head_memo = None  # (头像库解开后的路径或 None, 取到的时刻 time.monotonic())，见 avatar_db()
        self.head_lock = Lock()
        self.feed_thread = None  # 拉取口开着但没起来时，每 FEED_RETRY_SEC 秒再试一次
        self.closing = Event()  # 控制台退出（close）
        self.on_shutdown = None  # serve() 绑上 server.shutdown，自更新替换完成后优雅停下 HTTP 服务
        self.links_before = config_path.with_name("links-before")  # 进群前的链接，见 wechat_links
        self.setup = Setup(config_path.parent, cli_bin)  # 设置向导，见 wechat_setup
        self.updater = Updater(
            config_path.parent,
            settings=self.settings,
            setup=self.setup,
            fetch=self.setup.fetch,
            on_before_swap=lambda: self.monitor.request_stop(remember=False),
            on_swap_aborted=lambda: self.monitor.resume(),
            on_relaunch=self._relaunch,
        )
        self.setup.start()  # 后台每 5 分钟现查一次：/api/state 里的 setup.done、attention 只读它的缓存，靠这个跟得上

    def _relaunch(self) -> None:
        """替换完成后延迟 0.25s 触发（让 HTTP 回应先冲刷出去）：通知外层菜单栏 app 静默退出，再停下本机 HTTP 服务。"""
        raw_pid = (os.environ.get("WEEXPORTER_APP_PID") or "").strip()
        if raw_pid.isdigit() and int(raw_pid) > 1:
            try:
                os.kill(int(raw_pid), signal.SIGTERM)
            except OSError:
                pass
        shutdown = self.on_shutdown
        if callable(shutdown):
            try:
                shutdown()
            except Exception:
                pass

    def start(self) -> None:
        """端口绑上之后才做的事：接着上次在监控的组，再清一次过期消息。别的控制台占着端口时，这个控制台不该动监控和清理。"""
        if self.inbox.recovered:  # 收件箱库坏了、启动时改名重建过：活动里留一句
            self.monitor._log(None, None, "error", self.inbox.recovered)
        if self.outbox_error:  # 发件流打不开：活动里说清楚，提醒一次；发送线程、回填都不起
            self.monitor._log(None, None, "error", self.outbox_error)
            self.monitor.alert(self.outbox_error, ("outbox", "open"))
        else:
            self.sender.start()  # 线程起来先清一次发件流（7 天前发完的、过了保留期没发出去的），之后每小时一次
            self.backfill.resume()  # 上次没做完的提取历史接着做
        self.apply_feed()
        self.feed_thread = Thread(target=self._feed_loop, name="feed-retry", daemon=True)
        self.feed_thread.start()
        self.monitor.resume()
        self.updater.start()
        self.monitor.last_cleanup = time.time()  # 记下这次清理：监控线程 5 秒后第一次醒来就不再清一遍（两遍同时删同一批文件）
        try:  # 没有组在跑时监控线程不起，清理就永远不跑；启动时清一次，出意外只记一条，不挡控制台起来
            self.monitor.cleanup(time.time())
        except Exception as e:
            self.monitor._log(None, None, "error", "清理旧消息失败：%s" % type(e).__name__)

    def versions(self) -> dict:
        inbox_v, inbox_rev = getattr(self.inbox, "version", 0), getattr(self.inbox, "rev", 0)
        outbox_v = 0 if isinstance(self.outbox, BrokenOutbox) else getattr(self.outbox, "version", 0)
        return {
            "inbox_ver": inbox_v if isinstance(inbox_v, int) else 0,
            "inbox_rev": inbox_rev if isinstance(inbox_rev, int) else 0,  # 只在收进新消息时变（标已读不动），页面靠它判断要不要重读组摘要
            "outbox_ver": outbox_v if isinstance(outbox_v, int) else 0,
        }

    def state(self) -> dict:
        return {"setup": {**pipeline.setup_status(cli_bin()), **self.setup.summary()}, "monitor": self.monitor.status(),
                "destinations": self.destinations.public(), "archive_dir": str(self.settings.archive_dir()),
                "settings": self.settings.get(), "unread": self.unread_total(), "feed": self.feed_state(),
                "outbox_error": self.outbox_error, "app": self.app_info(), **self.versions()}

    def app_info(self, *, cached_only: bool = True) -> dict:
        """应用版本与自更新状态快照（含 version、latest、url、bundled、can_update、updated_from、update）。
        /api/state 默认只读缓存（cached_only=True，不拦在联网请求上）；/api/setup 传 cached_only=False 允许现查。"""
        try:
            setup_rel = self.setup.app_update(cached_only=cached_only)
        except OSError:
            return self.updater.info(cached_only=True, fallback_release=None)
        return self.updater.info(cached_only=cached_only, fallback_release=setup_rel)

    def setup_page(self) -> dict:
        """/api/setup：设置向导整页要的数据。先 steps() 现查一遍：done、attention 用的是这一遍的结果。"""
        steps = self.setup.steps()
        return {"steps": steps, "run": self.setup.current(), **self.setup.summary(), "app": self.app_info(cached_only=False),
                "wechat": self.setup.wechat_info()}

    def setup_run(self, data: dict) -> dict:
        """/api/setup-run {"step", "action"}：open 是即时动作（打开系统设置那一页 / 微信）回 {}，别的起一次后台运行回 {"run_id"}。
        已经有一步在跑抛 SetupBusy（409）；不认得的操作抛 ValueError（400）；打不开系统设置、微信也是 400，带上「打开…失败」的原因。"""
        step, action = data.get("step"), data.get("action")
        if not isinstance(step, str) or not isinstance(action, str):
            raise ValueError("请求格式不正确。")
        if action == "open":
            try:
                self.setup.open(step)
            except OSError as e:  # 原因是 wechat_wxapp 写好的「打开微信失败（…）」，别被笼统的「操作失败」盖住
                raise ValueError(str(e)) from None
            return {}
        return {"run_id": self.setup.run(step, action)}

    # ---- 拉取口 ----
    def apply_feed(self) -> None:
        """按设置起停拉取口：关了就停；开着、地址没变、起着的不动；地址变了先停旧的，再按新的起。
        起不来（端口被占、没有这个地址）只记活动和原因（state.feed.error），不挡设置保存、不挡控制台。"""
        cfg = self.settings.get()["feed"]
        with self.feed_lock:
            old = self.feed
            if old and (not cfg["on"] or (old.host, old.port) != (cfg["host"], cfg["port"])):
                old.stop()
                self.feed = None
            before, self.feed_error = self.feed_error, ""
            if not cfg["on"] or self.feed or self.closing.is_set():
                return
            if self.outbox_error:
                self.feed_error = self.outbox_error
                return
            feed = FeedServer(self.outbox, self.destinations, cfg["host"], cfg["port"], on_ack=self.taken)
            try:
                feed.start()
            except OSError as e:
                self.feed_error = "拉取口起不来（%s:%d）：%s" % (cfg["host"], cfg["port"], bind_reason(e))
                if self.feed_error != before:  # 每分钟重试一次：同样的原因只记一条活动
                    self.monitor._log(None, None, "error", self.feed_error)
                return
            self.feed = feed

    def retry_feed(self) -> None:
        """拉取口开着但没在跑（地址晚到、端口一时被占）：再试一次绑定。关着的、已经在跑的、发件流打不开的不动。"""
        if self.feed is None and not self.outbox_error and self.settings.get()["feed"]["on"]:
            self.apply_feed()

    def _feed_loop(self) -> None:
        while not self.closing.wait(FEED_RETRY_SEC):
            try:
                self.retry_feed()
            except Exception as e:  # 设置一时读不了之类：下一分钟再试，线程不能死
                self.monitor._log(None, None, "error", "拉取口重试出错：%s" % type(e).__name__)

    def close(self) -> None:
        """控制台退出：停重试拉取口的线程、自更新线程和发送线程，放开拉取口的端口。监控线程由调用方停（退出不算「停止监控」）。"""
        self.closing.set()
        self.updater.stop()
        if self.feed_thread:
            self.feed_thread.join(5)
        self.sender.stop()
        with self.feed_lock:
            if self.feed:
                self.feed.stop()
                self.feed = None

    def feed_state(self) -> dict:
        """给页面：{"on", "address", "running", "error"}。没在跑时 address 是设置里的地址。"""
        cfg, feed = self.settings.get()["feed"], self.feed
        return {"on": cfg["on"], "address": feed.address if feed else "%s:%d" % (cfg["host"], cfg["port"]),
                "running": feed is not None, "error": self.feed_error}

    def taken(self, dest: dict, batch_ids: list) -> None:
        """拉取口确认了这些批次：收件箱里这些记录对这个目的地记「已被取走」。在拉取口的线程里调，出错由它吞掉。"""
        when = taipei_now()
        for batch_id in batch_ids:
            batch = self.outbox.batch(batch_id, dest["id"])
            ids = self.outbox.record_ids(batch_id, dest["id"])
            if batch and ids:
                self.inbox.record_delivery(ids, batch["group_id"], [{"id": dest["id"], "name": dest.get("name", ""), "ok": True,
                                                                     "detail": "已被取走", "time": when, "state": "taken"}])

    # ---- 发件流、提取历史 ----
    def need_outbox(self) -> None:
        if self.outbox_error:
            raise ValueError(self.outbox_error)

    def outbox_status(self) -> dict:
        """/api/outbox：每个目的地的发件状态（单连接批量查询排队批数、搁置的批次、最近一次发出的台北时间）。"""
        ids = [d["id"] for d in self.destinations.public()]
        statuses = None if isinstance(self.outbox, BrokenOutbox) else getattr(self.outbox, "statuses", None)
        if callable(statuses):
            return statuses(ids)
        return {did: self.outbox.status(did) for did in ids}

    def backfill_job(self, gid) -> dict:
        """/api/backfill?group=：这个组最新的一个提取历史任务，没有是 null。"""
        if not isinstance(gid, str) or not any(g["id"] == gid for g in self.monitor.groups()):
            raise ValueError("这个监控组不存在了，刷新一下。")
        return {"job": self.backfill.get_for_group(gid)}

    def backfill_start(self, data: dict) -> dict:
        """开始提取历史：start 是台北的日期（那天 0 点起），空 = 全部；then_run = 做完让这个组开始监控。"""
        self.need_outbox()
        gid, start, then_run = data.get("group"), data.get("start", ""), data.get("then_run", False)
        if not isinstance(gid, str) or not isinstance(then_run, bool) or not isinstance(start, str):
            raise ValueError("请求格式不正确。")
        start_ts = None
        if start:
            try:
                start_ts = wechat_records.taipei_midnight(start) if DATE_RE.fullmatch(start) else None
            except ValueError:
                start_ts = None
            if start_ts is None:
                raise ValueError("起始日期要写成 YYYY-MM-DD。")
            if start_ts > time.time():
                raise ValueError("起始日期不能晚于今天。")
        return {"job": self.backfill.start(gid, start_ts, then_run, time.time())}

    def job_arg(self, data: dict) -> int:
        self.need_outbox()
        job = data.get("job")
        if type(job) is not int or not 0 <= job <= CURSOR_MAX:  # 太大的数 SQLite 装不下，会变成 500
            raise ValueError("请求格式不正确。")
        return job

    def parked_batch(self, data: dict) -> tuple:
        """outbox-retry / outbox-discard 的参数：(目的地, batch_id)。目的地不在抛 DestinationError。"""
        self.need_outbox()
        dest_id, batch_id = data.get("dest"), data.get("batch")
        if not isinstance(dest_id, str) or not isinstance(batch_id, str) or len(batch_id) > 128:
            raise ValueError("请求格式不正确。")
        return self.destinations.get(dest_id), batch_id

    def outbox_retry(self, data: dict) -> dict:
        """搁置的批次重来：放回发件流（发送线程下一轮发），收件箱里这批的记录重新显示「排队中」。"""
        dest, batch_id = self.parked_batch(data)
        if not self.outbox.retry(batch_id, dest["id"]):
            raise ValueError("这一批已经不在搁置里了，刷新一下。")
        self.mark_batches(dest, [{"batch_id": batch_id, "group_id": None}], "queued", "重试的批次")
        return {"ok": True}

    def outbox_discard(self, data: dict) -> dict:
        """丢弃搁置的批次：这些记录不会再发到这个目的地（入过队的登记留着，「发到…」也不再发，Ruling 11）；收件箱里记「已丢弃」。"""
        dest, batch_id = self.parked_batch(data)
        if not self.outbox.discard(batch_id, dest["id"]):
            raise ValueError("这一批已经不在搁置里了，刷新一下。")
        self.mark_batches(dest, [{"batch_id": batch_id, "group_id": None}], "failed", "丢弃的批次")
        return {"ok": True}

    def outbox_dest(self, data: dict) -> dict:
        """outbox-retry-all / outbox-discard-all 的参数：目的地。不在抛 DestinationError。"""
        self.need_outbox()
        dest_id = data.get("dest")
        if not isinstance(dest_id, str) or not dest_id or len(dest_id) > 64:
            raise ValueError("请求格式不正确。")
        return self.destinations.get(dest_id)

    def outbox_retry_all(self, data: dict) -> dict:
        """「全部重试」：这个目的地搁置的批次全放回发件流，排队的计时清零，解除暂停（改好令牌、地址之后点）。
        回 {ok, batches: 放回了几批}；收件箱里放回的这些重新显示「排队中」。"""
        dest = self.outbox_dest(data)
        batches = self.outbox.retry_all(dest["id"])
        self.mark_batches(dest, batches, "queued", "重试的批次")
        return {"ok": True, "batches": len(batches)}

    def outbox_discard_all(self, data: dict) -> dict:
        """「全部丢弃」：这个目的地排队的、搁置的批次都丢掉（正在发的那一批不动），解除暂停。这些记录不会再发到这个目的地
        （入过队的登记留着，「发到…」也不再发，Ruling 11）。回 {ok, batches: 丢了几批}；收件箱里这些记「已丢弃」。"""
        dest = self.outbox_dest(data)
        batches = self.outbox.discard_all(dest["id"], time.time())
        self.mark_batches(dest, batches, "failed", "丢弃的批次")
        return {"ok": True, "batches": len(batches)}

    def mark_batches(self, dest: dict, batches: list, state: str, what: str) -> None:
        """重试、丢弃之后把收件箱里这些批次的记录改成「排队中」（queued，盖过之前的失败）或「已丢弃」（failed）。
        group_id 为 None 的从发件流里查。发件流已经改好了，收件箱记不上只记一条活动。"""
        when, detail = taipei_now(), "已排进发件流" if state == "queued" else "已丢弃"
        result = {"id": dest["id"], "name": dest.get("name", ""), "ok": False, "detail": detail, "time": when, "state": state}
        try:
            for b in batches:
                group = b["group_id"] or (self.outbox.batch(b["batch_id"], dest["id"]) or {}).get("group_id")
                ids = self.outbox.record_ids(b["batch_id"], dest["id"])
                if group and ids:
                    self.inbox.record_delivery(ids, group, [result], force=state == "queued")
        except (sqlite3.Error, OSError) as e:
            self.monitor._log(None, None, "error", "%s没记进监控记录：%s" % (what, type(e).__name__))

    def update_token(self, data: dict) -> dict:
        """「更新令牌」：WeImporter、前哨存进钥匙串，webhook 换对方令牌；目的地 id 不变，发件流里排队、搁置的都还在。回 {ok}，不回令牌。"""
        dest_id, token = data.get("dest"), data.get("token")
        if not isinstance(dest_id, str) or not isinstance(token, str) or len(token) > TOKEN_MAX:
            raise ValueError("请求格式不正确。")
        self.destinations.update_token(dest_id, token)
        return {"ok": True}

    def rotate_token(self, data: dict) -> dict:
        """拉取口「换一个令牌」：回新令牌（只这一次）；旧令牌立刻不能用。"""
        dest_id = data.get("dest")
        if not isinstance(dest_id, str):
            raise ValueError("请求格式不正确。")
        return {"token": self.destinations.rotate_token(dest_id), "note": "拉取令牌只显示这一次；旧令牌已经不能用了，接收端换上新的"}

    def delete_destination(self, dest_id: str) -> dict:
        """删目的地；它排队的、搁置的批次一起丢掉（发送线程就不用一批批搁置、提醒），收件箱里这些记录记成失败「目的地已删除」。"""
        name = next((d["name"] for d in self.destinations.public() if d["id"] == dest_id), dest_id)
        out = self.destinations.delete(dest_id)
        if self.outbox_error:
            return out
        try:
            when = taipei_now()
            for batch in self.outbox.drop_dest(dest_id, time.time()):
                ids = self.outbox.record_ids(batch["batch_id"], dest_id)
                if ids:
                    self.inbox.record_delivery(ids, batch["group_id"], [{"id": dest_id, "name": name, "ok": False, "detail": "目的地已删除",
                                                                         "time": when, "state": "failed"}])
        except (sqlite3.Error, OSError) as e:  # 目的地已经删了：发送线程碰到它的批次会按「目的地已删除」搁置
            self.monitor._log(None, None, "error", "删目的地时丢弃它的批次失败：%s" % type(e).__name__)
        return out

    def delete_group(self, gid: str) -> None:
        """删组；它有还没结束的提取历史就先取消。"""
        if not self.outbox_error:
            try:
                job = self.backfill.get_for_group(gid)
                if job and job["state"] in ACTIVE_JOBS:
                    self.backfill.cancel(job["id"])
            except (sqlite3.Error, OSError, ValueError) as e:
                self.monitor._log(None, None, "error", "删组时取消提取历史失败：%s" % type(e).__name__)
        self.monitor.delete_group(gid)

    def unread_total(self) -> int:
        """总未读数。收件箱读不出来（库坏了、被锁住）时给 0：状态是页面和菜单栏 app 一直在拉的，不能因为它整个失灵。"""
        try:
            return self.inbox.unread_total()
        except sqlite3.Error:
            return 0

    def unread(self) -> dict:
        """总未读数和每个监控组的未读数；没有未读的组 Inbox 不列，这里补成 0。"""
        counts = self.inbox.unread_counts()
        return {"all": counts["all"], **{g["id"]: counts.get(g["id"], 0) for g in self.monitor.groups()}}

    def inbox_page(self, q: dict) -> dict:
        """/api/inbox 的内容：一页消息（每条多一个视频号下载状态）、has_more、各组未读数。q 是查询串里的参数（chat 只看这个会话）。"""
        limit = int_arg(q, "limit", 1, INBOX_LIMIT)
        page = self.inbox.list(q.get("group") or None, q.get("view") or "unread", int_arg(q, "before", 0, CURSOR_MAX),
                               50 if limit is None else limit, q.get("chat") or None)
        self.channels_states(page["items"])
        return {**page, "unread": self.unread()}

    def inbox_chats(self, q: dict) -> dict:
        """/api/inbox-chats 的内容：按会话汇总（见 Inbox.chats）、各组未读数。q 里 group 只列这个组的会话，unread=1 只列有未读的。"""
        return {"chats": self.inbox.chats(q.get("group") or None, q.get("unread") == "1"), "unread": self.unread()}

    def inbox_groups(self, q: dict) -> dict:
        """/api/inbox-groups 的内容：「全部」和每个监控组（没收过消息的也在）的最新一条、未读数（见 Inbox.groups_summary），外加各组未读数。"""
        return {**self.inbox.groups_summary([g["id"] for g in self.monitor.groups()]), "unread": self.unread()}

    def channels_states(self, items: list) -> None:
        """每条加 channels_state：记录里视频号分享链接的短码，对下载任务和已下载的看一遍。
        任务排队、进行中（说成「下载中」）、失败、要登录就是这个状态；其余看下载目录里有没有；一条里几个链接取最要紧的。"""
        codes = [[c for x in item.get("links") or [] if x.get("kind") == "channels" for c in wechat_yuanbao.share_ids(x.get("url", ""))]
                 for item in items]
        jobs, done = {}, set()
        if any(codes):  # 有视频号链接才去看任务和下载目录，各看一次
            for j in self.channels.status():
                jobs.setdefault(j["id"], j["state"])  # 新的在前，同一个短码以最近一次为准
            done = {x["id"] for x in wechat_yuanbao.downloads(self.channels.out_dir)}

        def state_of(code: str) -> str:
            state = jobs.get(code, "")
            state = "下载中" if state == "进行中" else state
            return state if state in CHANNELS_STATES else "已下载" if code in done else ""
        for item, mine in zip(items, codes):
            item["channels_state"] = min((st for st in map(state_of, mine) if st), key=CHANNELS_STATES.index, default="")

    def channels_summaries(self, items: list) -> None:
        """每个下载项加 summary：元宝对这条视频的回答（收件箱里 yuanbao.channels 的作者、文案配得上的），配不上是空串。
        作者全等、文案去空白后前 20 个字相等才算同一条；几条回答都配得上取最新的。回答每次请求只读一遍；收件箱读不出来就都空着。"""
        index = {}
        if items:  # 没有下载的不用去读收件箱
            try:
                answers = self.inbox.yuanbao_answers()
            except sqlite3.Error:
                answers = []
            for record in answers:  # 新的在前，同一个键第一次放进去的就是最新的
                for c in record["yuanbao"]["channels"]:
                    key = summary_key(c.get("author"), c.get("description")) if isinstance(c, dict) else None
                    if key:
                        index.setdefault(key, record["yuanbao"]["answer"])
        for item in items:
            item["summary"] = index.get(summary_key(item.get("author"), item.get("description")), "")

    def inbox_read(self, data: dict) -> dict:
        ids, group, chat = data.get("ids"), data.get("group"), data.get("chat")
        if ids is None and group is None and chat is None:
            raise ValueError("要说清楚标哪些已读。")
        if ids is not None:
            check_ids(ids)
        if group is not None and not isinstance(group, str):
            raise ValueError("监控组不对。")
        if chat is not None and not isinstance(chat, str):
            raise ValueError("会话不对。")
        self.inbox.mark_read(ids, None if group in (None, "all") else group, everything=group == "all", chat_id=chat)
        # chat_unread：碰到的会话各自现在的未读数，页面就地改列表里的数
        if group is not None:  # 整组标已读碰到的会话太多：给空的，页面整个重读
            touched = {}
        else:
            touched = self.inbox.chat_unread(self.inbox.chats_of(ids or []))
            if chat is not None:
                touched[chat] = 0  # 这个会话刚整个标成已读
        return {"unread": self.unread(), "chat_unread": touched}

    def inbox_unread(self, data: dict) -> dict:
        """把这几条标回未读。chat_unread：这几条所在的会话各自现在的未读数。"""
        check_ids(data.get("ids"))
        self.inbox.mark_unread(data["ids"])
        return {"unread": self.unread(), "chat_unread": self.inbox.chat_unread(self.inbox.chats_of(data["ids"]))}

    def inbox_send(self, data: dict) -> dict:
        """把收件箱里的一条手动发给一个目的地：放进这个目的地的发件流（kind=manual，组 manual，见 wechat_inbox.MANUAL），
        发送线程当场发（send_now），返回 {ok, detail, name}；发不出去不算请求有错，ok 为 false 带原因。
        已经入过队的不再入队：发出去了的说「已经发过了」；还在排队的当场再发一次；搁置的说去哪儿处理；丢弃过的不会再发到这个目的地
        （Ruling 11）；批次 7 天后清理掉了的不知道当时是发出还是丢弃，照实说。拉取口是排进去等对方来取。"""
        msg_id, dest_id = data.get("id"), data.get("dest")
        if not isinstance(msg_id, str) or not isinstance(dest_id, str):
            raise ValueError("请求格式不正确。")
        record = self.inbox.get(msg_id)
        if record is None:
            raise ValueError("这条消息不在监控记录里")
        dest = self.destinations.get(dest_id)
        self.need_outbox()
        name, now = dest.get("name") or dest_id, time.time()
        seen, batch_id = self.outbox.item_batch(dest_id, msg_id)
        if not seen:
            self.outbox.enqueue(dest, {"id": MANUAL, "name": "手动发送"}, [record], "manual", self.source.source_id, now)
            _, batch_id = self.outbox.item_batch(dest_id, msg_id)
        batch = self.outbox.batch(batch_id, dest_id) if batch_id else None
        status = batch["status"] if batch else "gone"
        if batch_id is None:  # 链接型目的地，这条没有文章链接
            return {"ok": True, "detail": "没有文章链接，不用发", "name": name}
        if status in ("sent", "acked"):
            return {"ok": True, "detail": "已经发过了", "name": name}
        if status == "gone":  # 发完、丢弃 7 天后批次清掉了，或没发出去、过了保留期删了（入过队的登记还在）
            return {"ok": False, "detail": "之前已经处理过（发出或丢弃，也可能没发出去、过了保留期删掉了），不会再发到这个目的地", "name": name}
        if status == "parked":
            return {"ok": False, "detail": "已搁置：%s（在「目的地」页里重试或丢弃）" % (batch["last_error"] or "发不出去"), "name": name}
        if status == "discarded":
            return {"ok": False, "detail": "已丢弃：这条不会再发到这个目的地", "name": name}
        if dest["type"] == "pull":
            result = {"id": dest_id, "name": name, "ok": True, "detail": "已排进发件流，等对方来取", "time": taipei_now(), "state": "queued"}
        else:
            result = self.sender.send_now(dest_id, [batch_id], now)  # 发出、搁置的结果它自己记进收件箱
        if result["state"] == "queued":  # 稍后重试 / 等对方来取：记「排队中」
            try:
                self.inbox.record_delivery(self.outbox.record_ids(batch_id, dest_id), batch["group_id"], [result])
            except (sqlite3.Error, OSError) as e:  # 已经排进去了：别让页面报错、用户重发一遍；记一条活动（不带消息内容）就行
                self.monitor._log(None, None, "error", "手动发送的结果没记进监控记录：%s" % type(e).__name__)
        return {"ok": result["ok"], "detail": result["detail"], "name": result["name"]}

    def sessions(self) -> dict:
        rows = pipeline.list_sessions(cli_bin(), limit=SESSION_LIST_MAX)
        watched = set(self.monitor.watched())
        return {"sessions": [{
            "chat": SPECIAL_NAMES.get(r.get("chat") or r["username"], r.get("chat", "")), "username": r["username"],
            "is_group": bool(r.get("is_group")),
            "unread": r.get("unread", 0), "last_message": r.get("last_message", ""),
            "time": session_time(r), "watched": r["username"] in watched,
        } for r in rows if not folder_entry(r["username"])]}

    def me(self) -> dict:
        """/api/me 的内容：本机登录的微信号和昵称；认不出（没有密钥、读不到库）两个都是空串。昵称按微信号直接查联系人库
        （不经过联系人目录：自己那一行的 local_type 不一定是好友，列表里没有它）；库拿不到、读不出来、没有这个号都是空串。"""
        uid = pipeline.self_username(cli_bin())
        if not uid:
            return {"id": "", "name": ""}
        path = pipeline.wechat_db(cli_bin(), wechat_contacts.CONTACT_DB)
        try:
            name = wechat_contacts.nick_of(path, uid) if path else ""
        except sqlite3.Error:
            name = ""
        return {"id": uid, "name": name}

    def contacts(self) -> dict:
        """/api/contacts 的内容：联系人目录（见 wechat_contacts.load）。按联系人库解开的那个文件的 (路径, mtime_ns, size) 缓存，
        库变了才重读；库拿不到（没有密钥、微信没装）是空列表。库读不出来抛 sqlite3.Error，那次的结果不缓存。
        认出的自己不列出来：自己那一行的 local_type 说不定是好友（探测没能确定），那样自己会出现在自己的通讯录里。"""
        path = pipeline.wechat_db(cli_bin(), wechat_contacts.CONTACT_DB)
        try:
            st = os.stat(path) if path else None
        except OSError:
            st = None
        if st is None:
            return {"contacts": []}
        sig = (path, st.st_mtime_ns, st.st_size)
        with self.contacts_lock:
            if self.contacts_cache is None or self.contacts_cache[0] != sig:
                self.contacts_cache = (sig, wechat_contacts.load(path))
            listed = self.contacts_cache[1]
        me = pipeline.self_username(cli_bin())
        return {"contacts": [c for c in listed if c["id"] != me] if me else listed}

    def contact(self, username: str) -> dict | None:
        """/api/contact 的内容：一个人、群、公众号的名片（见 wechat_contacts.detail）；库拿不到或不在目录里是 None。"""
        path = pipeline.wechat_db(cli_bin(), wechat_contacts.CONTACT_DB)
        return wechat_contacts.detail(path, username) if path else None

    def avatar_db(self) -> str | None:
        """头像库解开后的路径，记 AVATAR_DB_TTL 秒（取不到的 None 也记）。每次现取要拿读微信库的锁，而那把锁在长查询（监控轮询、
        搜索、语音转码）期间一直被占着：一屏几十张头像同时来取，会把浏览器每个主机就那几条连接全挂在锁上，页面别的请求跟着排队。
        过期后同一时间只放一个请求去刷新；它在刷新时别的请求先用上一回的路径（FastDBCache 的工作文件路径对同一个库是定的，重解靠 os.replace 换文件，
        旧路径一直有效）；一回都没有过才等它。"""
        memo = self.head_memo
        if memo and time.monotonic() - memo[1] < AVATAR_DB_TTL:
            return memo[0]
        if not self.head_lock.acquire(blocking=memo is None):
            return memo[0]  # 别的请求正在刷新，先用上一回的
        try:
            memo = self.head_memo  # 等锁的时候别人可能已经刷新好了
            if memo and time.monotonic() - memo[1] < AVATAR_DB_TTL:
                return memo[0]
            path = pipeline.wechat_db(cli_bin(), wechat_contacts.HEAD_DB)
            self.head_memo = (path, time.monotonic())
            return path
        finally:
            self.head_lock.release()

    def avatar(self, username: str):
        """/api/avatar 的内容：(图片字节, MIME)；头像库拿不到或没有这个人的头像是 None。"""
        path = self.avatar_db()
        return wechat_contacts.avatar(path, username) if path else None

    def action(self, name: str, data: dict) -> dict:
        if name == "setup-run":
            return self.setup_run(data)
        if name == "image-key":
            return pipeline.obtain_image_key()
        if name == "group-save":
            return {"group": self.monitor.save_group(data), "monitor": self.monitor.status()}
        if name == "group-delete":
            self.delete_group(str(data.get("id", "")))
            return self.monitor.status()
        if name == "group-run":
            self.monitor.set_running(str(data.get("id", "")), data.get("running") is True)
            return self.monitor.status()
        if name == "archive-reveal":  # 在访达里打开存 JSONL 的文件夹（某个组的，或总的）
            group = next((g for g in self.monitor.groups() if g["id"] == data.get("id")), None)
            root = self.settings.archive_dir()
            folder = wechat_records.group_dir(group, root) if group else root
            if group:  # 组文件夹不在就建、带上标记（控制台建的清理才认）；已经在的不动，不认领
                wechat_records.make_group_dir(folder)
            else:
                folder.mkdir(parents=True, exist_ok=True)
            subprocess.run(["open", "-R", str(folder)], check=False, timeout=10)  # -R 只在访达里显示；存放位置可以设成 .app，不带 -R 会把它启动起来
            return {"ok": True, "path": str(folder)}
        if name == "settings-save":  # 整体校验，不合法抛 ValueError（400）；视频号存放位置换了就从下一条起生效
            days = self.settings.get()["retention_days"]
            saved = self.settings.save(data, console_port=self.console_port)
            self.channels.out_dir = self.settings.channels_dir()
            if saved["retention_days"] != days:  # 保留期换了：清理时间归零，监控线程下一次醒来就按新的清，不等到一天以后
                self.monitor.last_cleanup = 0.0
            self.apply_feed()  # 拉取口按新设置起停；起不来不算保存失败，原因在 state.feed.error
            return {**saved, "feed_state": self.feed_state()}  # 页面按拉取口实际起没起来说，不按设置说
        if name == "export":
            return self.export(data)
        if name == "channels-add":
            text = data.get("text")
            if not isinstance(text, str) or len(text) > 8000:
                raise ValueError("请贴视频号分享链接。")
            return {"added": self.channels.add(text)}
        if name == "yuanbao-cookie":
            cookie = data.get("cookie")
            if not isinstance(cookie, str) or len(cookie) > 12000:
                raise ValueError("Cookie 不对。")
            wechat_yuanbao.save_cookie(cookie)
            self.channels.resume()
            return {"logged_in": True}
        if name == "channels-reveal":
            folder = wechat_yuanbao.file_in(self.channels.out_dir, str(data.get("folder", "")), "video.mp4")
            subprocess.run(["open", "-R", str(folder)], check=False, timeout=10)
            return {"ok": True}
        if name == "export-links":
            chat = self.query(data)["chat"]
            if not chat:
                raise ValueError("先在左边选一个会话。")
            return wechat_links.export(cli_bin(), chat, self.links_before)
        if name == "monitor-start":  # 全部组开始（菜单栏 app 用）
            self.monitor.start()
            return self.monitor.status()
        if name == "monitor-stop":
            self.monitor.request_stop()
            return self.monitor.status()
        if name == "destination-add":
            return self.destinations.add(data)
        if name == "destination-delete":
            return self.delete_destination(str(data.get("id", "")))
        if name == "destination-test":  # 推一批测试数据（不进发件流）
            return self.destinations.test(str(data.get("id", "")))
        if name == "inbox-read":
            return self.inbox_read(data)
        if name == "inbox-unread":
            return self.inbox_unread(data)
        if name == "inbox-star":
            if not isinstance(data.get("id"), str) or not isinstance(data.get("on"), bool):
                raise ValueError("请求格式不正确。")
            self.inbox.star(data["id"], data["on"])
            return {"ok": True}
        if name == "inbox-send":
            return self.inbox_send(data)
        if name == "backfill-start":
            return self.backfill_start(data)
        if name == "backfill-confirm":
            return {"job": self.backfill.confirm(self.job_arg(data))}
        if name == "backfill-cancel":
            return {"job": self.backfill.cancel(self.job_arg(data))}
        if name == "outbox-retry":
            return self.outbox_retry(data)
        if name == "outbox-discard":
            return self.outbox_discard(data)
        if name == "outbox-retry-all":
            return self.outbox_retry_all(data)
        if name == "outbox-discard-all":
            return self.outbox_discard_all(data)
        if name == "destination-update-token":
            return self.update_token(data)
        if name == "destination-rotate-token":
            return self.rotate_token(data)
        if name == "app-update-check":
            return self.updater.check(force=True)
        if name == "app-update-start":
            install = data.get("install", False)
            if not isinstance(install, bool):
                raise ValueError("请求格式不正确。")
            return self.updater.start_download(install=install)
        if name == "app-update-apply":
            res = self.updater.apply()
            if res.get("update", {}).get("state") != "relaunching":
                raise ValueError(res.get("update", {}).get("error") or "更新未完成，请稍后重试。")
            return res
        if name == "app-update-cancel":
            return self.updater.cancel()
        raise ValueError("操作不存在。")

    @staticmethod
    def query(data: dict) -> dict:
        """会话页和导出的条件：会话、关键词、起止日期、消息类型。起止是台北的日子，这里换成传给上游的本机时间（见 upstream_time）；
        类型由 pipeline 再校验。"""
        chat, keyword = data.get("chat") or "", data.get("keyword") or ""
        if not isinstance(chat, str) or not isinstance(keyword, str) or len(chat) > 200 or len(keyword) > 100:
            raise ValueError("查询条件不正确。")
        keyword = keyword.strip()
        # 以 - 开头会被 wechat-cli 当成选项
        if chat.startswith("-") or keyword.startswith("-"):
            raise ValueError("会话名和关键词不能以 - 开头。")
        return {"chat": chat, "keyword": keyword, "start": upstream_time(data.get("start")),
                "end": upstream_time(data.get("end"), end=True), "msg_type": data.get("type") or ""}

    def export(self, data: dict) -> dict:
        fmt = data.get("format")
        if fmt not in ("txt", "md", "json"):
            raise ValueError("导出格式无效。")
        query, records = self.query(data), fmt == "json"
        days = {"start": data.get("start") or "", "end": data.get("end") or ""}  # 给人看的起止：台北的日子（query 里是传给上游的本机时间）

        def fetch(**kw):  # JSON 要结构化记录；txt / md 要「行」，时间换成台北
            if records:
                return self.source.query(**query, **kw)
            title, rows = pipeline.query_messages(cli_bin(), **query, **kw)
            return title, [wechat_sources._to_taipei(m) for m in rows]
        if query["keyword"]:
            title, msgs, offset = "", [], 0
            while len(msgs) < EXPORT_SEARCH_MAX:
                title, page = fetch(offset=offset, limit=pipeline.SEARCH_MAX, timeout=180)
                msgs = page + msgs  # 越往后越早
                if len(page) < pipeline.SEARCH_MAX:
                    break
                offset += pipeline.SEARCH_MAX
            truncated = len(msgs) >= EXPORT_SEARCH_MAX
        else:
            title, msgs = fetch(limit=EXPORT_MAX, timeout=300)
            truncated = len(msgs) >= EXPORT_MAX
        if records:  # 结构化 JSON 连同图片视频文件打成 zip，直接存进「下载」
            if not query["keyword"]:  # 搜索结果不是连着的消息，不分组
                wechat_records.assign_groups(msgs)
            path = wechat_records.export_zip(title, msgs, wechat_records.EXPORT_DIR, cli_bin(),
                                             {"query": {k: v for k, v in {**query, **days}.items() if v}, "truncated": truncated})
            return {"saved": str(path), "filename": path.name, "count": len(msgs), "truncated": truncated}
        cond = [f"关键词「{query['keyword']}」" if query["keyword"] else "",
                f"{days['start'] or '最早'} 至 {days['end'] or '最新'}" if days["start"] or days["end"] else "",
                TYPE_NAMES.get(query["msg_type"], "")]
        summary = " · ".join([c for c in cond if c] + [f"共 {len(msgs)} 条" + ("（已达上限）" if truncated else "")])
        if fmt == "txt":
            body = "\n".join([f"{title} 聊天记录", summary, ""] + [m["raw"] for m in msgs]) + "\n"
        else:
            parts = [f"# {title}", "", f"> {summary}", ""]
            for m in msgs:
                head = " · ".join(x for x in (f"**{m['sender']}**" if m["sender"] else "", m["time"], m.get("chat", "")) if x)
                parts += [head + "  ", m["text"], ""]
            body = "\n".join(parts)
        day = datetime.now(wechat_records.TAIPEI).strftime("%Y%m%d")  # 文件名里的日期按台北
        return {"filename": f"{wechat_links.safe_name(title)}-{day}.{fmt}", "content": body,
                "count": len(msgs), "truncated": truncated}


KEY_ENV = "WEEXPORTER_CONSOLE_KEY"  # 菜单栏 app 把钥匙经这个环境变量交给它起的控制台
KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}")
KEY_HINT = "请从菜单栏的「微信监控转发」打开控制台（在终端里起的控制台，打开终端里显示的那个地址）。"
LOCKED_PAGE = ('<!doctype html><meta charset="utf-8"><title>微信监控转发</title>'
               '<p style="font:15px -apple-system,sans-serif;margin:3em;color:#333">' + KEY_HINT + '</p>')


def console_key_file() -> Path:
    """控制台钥匙存在哪：和发行版的配置、数据同一个目录（只有自己能读）。"""
    return Path.home() / "Library" / "Application Support" / "WeExporter" / "console.key"


def console_key(path: Path | None = None) -> str:
    """控制台钥匙：菜单栏 app 用环境变量传来的优先（用完从环境里拿掉，子进程拿不到）；没有就用存着的那把，还没有就新建一把存下
    （文件 600、目录 700）。存着同一把：app 和终端里起的控制台互相连得上，控制台重启后窗口里的 cookie 也还能用。
    读写不了就这次用一把临时的，不出错。"""
    given = os.environ.pop(KEY_ENV, "")
    if KEY_PATTERN.fullmatch(given):
        return given
    path = path or console_key_file()
    try:
        saved, missing = path.read_text(encoding="ascii").strip(), False
    except FileNotFoundError:
        saved, missing = "", True
    except (OSError, UnicodeDecodeError):
        return secrets.token_urlsafe(32)
    if KEY_PATTERN.fullmatch(saved):
        return saved
    key = secrets.token_urlsafe(32)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="ascii") as f:
            f.write(key + "\n")
        if missing:
            os.link(tmp, path)  # 只在还没有时放进去：app 和控制台同时新建，以先放进去的那把为准
        else:
            os.replace(tmp, path)  # 文件在、里面不是一把像样的钥匙：换掉
        return key
    except FileExistsError:
        try:
            saved = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            saved = ""
        return saved if KEY_PATTERN.fullmatch(saved) else key
    except OSError:
        return key
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def banner(port: int, key: str, tty: bool) -> str:
    """起来时打印的一行：在终端里给带钥匙的地址（点开就能用）；输出进了日志文件（菜单栏 app 起的）就不带钥匙。"""
    url = f"http://127.0.0.1:{port}"
    return f"本机控制台 {url}/?key={key}" if tty else f"本机控制台 {url}（从菜单栏的「微信监控转发」打开）"


def make_server(config_path: Path, port: int, key: str | None = None):
    assets = Path(__file__).with_name("web")
    csrf = secrets.token_urlsafe(24)
    key = key or console_key()  # 每个请求都要带这把钥匙：同一台 Mac 上别的用户、容器、沙盒里的 app 能连上 127.0.0.1，但拿不到它
    # 浏览器放音频会分几次按 Range 取同一条，转好的 WAV 留几条，不必每次重新解码
    voice_wav = functools.lru_cache(maxsize=16)(pipeline.voice_wav)

    class Handler(BaseHTTPRequestHandler):
        responded = False  # 已经开始回应了（出意外时不能再补一个 500，只能断开）

        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, *args):
            pass

        def send_response(self, *args, **kw):
            self.responded = True
            super().send_response(*args, **kw)

        def send(self, status, raw, content_type, cache="no-store"):
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(raw)

        def reply(self, status, data, cache="no-store"):
            self.send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json", cache)

        def host_allowed(self):
            if self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}":
                return True
            self.reply(403, {"error": "请使用本机控制台地址。"})
            return False

        def key_allowed(self):
            """钥匙对了才往下走：请求头 X-Console-Key（菜单栏 app 用）或 cookie wxk_<端口>（窗口里的页面用；cookie 不分端口，名字里带上）。
            GET /?key=<钥匙>：对了种上 cookie、303 回 /（hash 浏览器自己留着）。不对 401：接口回 JSON，别的回一页说明。"""
            cookie = f"wxk_{self.server.server_port}"
            url = urlsplit(self.path)
            query = parse_qs(url.query) if self.command == "GET" and url.path == "/" else {}
            matches = lambda given: secrets.compare_digest(given.encode(), key.encode())
            if "key" in query:
                if len(query["key"]) == 1 and matches(query["key"][0]):
                    self.send_response(303)
                    self.send_header("Location", "/")
                    self.send_header("Set-Cookie", f"{cookie}={key}; Path=/; HttpOnly; SameSite=Strict")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return False
            else:
                sent = [self.headers.get("X-Console-Key", "")]
                for part in self.headers.get("Cookie", "").split(";"):
                    name, _, value = part.strip().partition("=")
                    if name == cookie:
                        sent.append(value)
                if any(matches(given) for given in sent):
                    return True
            if url.path.startswith("/api/"):
                self.reply(401, {"error": "钥匙不对：" + KEY_HINT})
            else:
                self.send(401, LOCKED_PAGE.encode(), "text/html")
            return False

        def crashed(self, e):
            """没人接住的意外：活动里只记异常类名（不记请求和聊天内容），回一个通用的 500，别让连接直接断掉。浏览器自己走了（断开、超时）不算意外。"""
            if isinstance(e, (ConnectionError, TimeoutError)):
                return
            app.monitor._log(None, None, "error", "请求处理出意外：%s" % type(e).__name__)
            if not self.responded:
                try:
                    self.reply(500, {"error": "服务出了点意外，请重试。"})
                except OSError:
                    pass

        def do_GET(self):
            try:
                self.route_get()
            except Exception as e:
                self.crashed(e)

        def route_get(self):
            if not self.host_allowed() or not self.key_allowed():
                return
            if self.path == "/api/state":
                try:
                    self.reply(200, {**app.state(), "csrf": csrf})
                except pipeline.PipelineError as e:
                    self.reply(200, {"setup": {"state": "error", **app.setup.summary()}, "monitor": self.monitor_safe(),
                                     "destinations": app.destinations.public(), "settings": app.settings.get(),
                                     "unread": app.unread_total(), "feed": app.feed_state(), "outbox_error": app.outbox_error,
                                     "app": app.app_info(), **app.versions(), "error": str(e), "csrf": csrf})
            elif self.path == "/api/setup":
                self.reply(200, app.setup_page())
            elif self.path == "/api/setup-log" or self.path.startswith("/api/setup-log?"):
                self.setup_log()
            elif self.path == "/api/setup-report":
                self.reply(200, {"text": app.setup.report()})
            elif self.path == "/api/sessions":
                try:
                    self.reply(200, app.sessions())
                except pipeline.PipelineError as e:
                    self.reply(400, {"error": str(e)})
            elif self.path == "/api/channels":
                out = app.channels.out_dir
                items = wechat_yuanbao.downloads(out)
                app.channels_summaries(items)
                self.reply(200, {"yuanbao": {"logged_in": wechat_yuanbao.logged_in(wechat_yuanbao.load_cookie()),
                                             "expired": app.channels.expired},
                                 "jobs": app.channels.status(), "items": items, "out_dir": str(out)})
            elif self.path == "/api/settings":
                self.reply(200, app.settings.get())
            elif self.path == "/api/inbox" or self.path.startswith("/api/inbox?"):
                self.inbox_list(app.inbox_page)
            elif self.path == "/api/inbox-chats" or self.path.startswith("/api/inbox-chats?"):
                self.inbox_list(app.inbox_chats)
            elif self.path == "/api/inbox-groups" or self.path.startswith("/api/inbox-groups?"):
                self.inbox_list(app.inbox_groups)
            elif self.path == "/api/events" or self.path.startswith("/api/events?"):
                self.events()
            elif self.path == "/api/destinations":
                self.reply(200, {"destinations": app.destinations.public()})
            elif self.path == "/api/outbox":
                self.outbox_read(app.outbox_status)
            elif self.path == "/api/backfill" or self.path.startswith("/api/backfill?"):
                q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                self.outbox_read(lambda: app.backfill_job(q.get("group")))
            elif self.path == "/api/sources":
                self.reply(200, self.sources())
            elif self.path == "/api/me":
                self.reply(200, app.me())
            elif self.path == "/api/contacts":
                self.contacts_list()
            elif self.path == "/api/contact" or self.path.startswith("/api/contact?"):
                self.contact_card()
            elif self.path == "/api/avatar" or self.path.startswith("/api/avatar?"):
                self.avatar()
            elif self.path.startswith("/api/media?"):
                self.media()
            elif self.path == "/api/messages" or self.path.startswith("/api/messages?"):
                self.messages()
            elif self.path in ASSETS:
                name, media = ASSETS[self.path]
                try:
                    raw = (assets / name).read_bytes()
                except OSError:  # 登记了但文件不在
                    return self.reply(404, {"error": "页面不存在。"})
                self.send(200, raw, media)
            else:
                self.reply(404, {"error": "页面不存在。"})

        def setup_log(self):
            """/api/setup-log?run=<run_id>：这次运行的日志全文（主目录换成了 ~）。没有这次运行（含 ../ 之类不是运行号的）404。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            text = app.setup.log_text(q.get("run"))
            if text is None:
                return self.reply(404, {"error": "没有这次运行的记录"})
            self.reply(200, {"text": text})

        def outbox_read(self, read):
            """读发件流的 GET：参数不对 400；发件流读不出来（打不开、被锁住）500 带原因。"""
            if app.outbox_error:
                return self.reply(500, {"error": app.outbox_error})
            try:
                self.reply(200, read())
            except ValueError as e:
                self.reply(400, {"error": str(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "发件流读取失败，请重试。"})

        def sources(self):
            """/api/sources：来源列表（现在只有本机微信），[{id, name, state, detail}]。微信的状态读不出来算 error。"""
            try:
                return [app.source.status()]
            except pipeline.PipelineError as e:
                return [{"id": app.source.source_id, "name": app.source.name, "state": "error", "detail": str(e)}]

        def monitor_safe(self):
            try:
                return app.monitor.status()
            except Exception:
                return {"running": False, "monitor": "idle", "watched": [], "groups": [], "activity": []}

        def do_POST(self):
            try:
                self.route_post()
            except Exception as e:
                self.crashed(e)

        def route_post(self):
            if not self.host_allowed() or not self.key_allowed():
                return
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.headers.get("Origin") != origin or not secrets.compare_digest(
                self.headers.get("X-Console-Token", "").encode(), csrf.encode(),
            ):
                self.reply(403, {"error": "请在本机控制台内操作。"})
                return
            action = self.path.removeprefix("/api/")
            if not self.path.startswith("/api/") or action not in POST_ACTIONS:
                self.reply(404, {"error": "操作不存在。"})
                return
            size = self.headers.get("Content-Length", "")
            if (self.headers.get_content_type() != "application/json"
                    or not size.isascii() or not size.isdigit() or len(size) > 5 or not 1 <= int(size) <= MAX_BODY):
                self.reply(400, {"error": "请求格式不正确。"})
                return
            try:
                data = json.loads(self.rfile.read(int(size)))
                if not isinstance(data, dict):
                    raise ValueError("请求格式不正确。")
                self.reply(200, app.action(action, data))
            except pipeline.PipelineError as e:
                self.reply(502, {"error": str(e)})
            except (SetupBusy, UpdateBusy) as e:  # 是 ValueError：要在下面那条之前接
                self.reply(409, {"error": str(e)})
            except (ValueError, DestinationError, OSError, wechat_yuanbao.YuanbaoError) as e:
                self.reply(400, {"error": error_message(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "本机数据库（监控记录、发件流）读写失败，请重试。"})

        def inbox_list(self, build):
            """/api/inbox?group=&chat=&view=unread|all|starred&before=&limit=：收件箱一页，新的在前。group、chat 为空是全部。
            /api/inbox-chats?group=&unread=1：按会话汇总。/api/inbox-groups：「全部」和各监控组的最新一条、未读数。
            build 是拼内容的函数（app.inbox_page / app.inbox_chats / app.inbox_groups）。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                self.reply(200, build(q))
            except ValueError as e:
                self.reply(400, {"error": str(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "监控记录读取失败，请重试。"})

        def events(self):
            """/api/events?after=：给菜单栏 app 的事件。不带 after（第一次来）只给最新游标，不给事件。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                self.reply(200, app.inbox.events_after(int_arg(q, "after", 0, CURSOR_MAX)))
            except ValueError as e:
                self.reply(400, {"error": str(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "监控记录读取失败，请重试。"})

        def messages(self):
            """/api/messages?chat=&keyword=&start=&end=&type=&offset=&limit=&at=：结构化记录（wechat-message/1），
            媒体带 /api/media 的地址。和其他 GET 一样只认本机控制台地址，不要令牌。控制台的会话页也读它。
            at（Unix 秒）：取到这一秒为止（盖过 end），回复多一个 focus：这页 messages 里 at 那一分钟里最后一条的下标
            （「看上下文」要高亮的那条），那一分钟里一条都没有、或空页，是 null。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                offset, limit = int(q.get("offset", 0)), int(q.get("limit", pipeline.PAGE_SIZE))
                if not 0 <= offset <= 1_000_000 or not 1 <= limit <= pipeline.SEARCH_MAX:
                    raise ValueError
            except ValueError:
                return self.reply(400, {"error": "offset、limit 不对（limit 1–500）。"})
            try:
                at = int(q["at"]) if "at" in q else None  # 范围交给 pipeline.query_args
            except ValueError:
                return self.reply(400, {"error": "定位的时间不正确。"})
            try:
                query = App.query(q)
                # 按会话翻页时往前多取几条，这页开头那组要是从上一页开始的，组号也接得上；搜索结果不分组
                extra = 0 if query["keyword"] else wechat_records.GROUP_CONTEXT
                title, rows = app.source.query(**query, offset=offset, limit=limit + extra, at=at)
            except pipeline.PipelineError as e:
                return self.reply(502, {"error": str(e)})
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            if extra:
                wechat_records.assign_groups(rows)
            has_more, rows = (len(rows) > limit if extra else len(rows) == limit), rows[-limit:]
            out = {"schema": wechat_records.SCHEMA, "title": title, "offset": offset, "count": len(rows),
                   "has_more": has_more, "messages": [wechat_records.public(r, media_url=True) for r in rows]}
            if at is not None:  # at 那一分钟里最后一条，那一分钟里没有（含空页）是 null；台北和 UTC 差整点、没有夏令时，按 Unix 秒整除 60 比分钟就行
                out["focus"] = next((i for i in range(len(rows) - 1, -1, -1)
                                     if isinstance(rows[i].get("timestamp"), int) and rows[i]["timestamp"] // 60 == at // 60), None)
            self.reply(200, out)

        def contacts_list(self):
            """/api/contacts：联系人目录。联系人库读出错回 500，不回空列表（页面会当成「一个联系人都没有」）。"""
            try:
                self.reply(200, app.contacts())
            except sqlite3.Error:
                self.reply(500, {"error": "联系人读取失败，请重试。"})

        def contact_card(self):
            """/api/contact?id=<微信号>：名片；id 不合法 400，不在联系人目录里 404。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                uid = wxid_arg(q, "id")
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            try:
                card = app.contact(uid)
            except sqlite3.Error:
                return self.reply(500, {"error": "联系人读取失败，请重试。"})
            if card is None:
                return self.reply(404, {"error": "没有这个联系人"})
            self.reply(200, card)

        def avatar(self):
            """/api/avatar?u=<微信号>：真头像，缓存头同 /api/media；没有（含头像库读不出来）404、浏览器记 5 分钟，
            页面重画列表时不会再问一遍，那时露出字母方块。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                uid = wxid_arg(q, "u")
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            try:
                got = app.avatar(uid)
            except sqlite3.Error:
                got = None
            if got is None:
                return self.reply(404, {"error": "没有头像"}, "private, max-age=300")
            raw, mime = got
            self.send_response(200)
            self.media_headers(mime, len(raw))
            self.wfile.write(raw)

        def media(self):
            """/api/media?k=img|video|sticker|thumb|finder|voice|file&p=相对路径或标记&v=thumb|full：
            解密后的图片、视频缩略图、可拖动的视频、代取的表情和链接缩略图、视频号封面、转好的语音，或下载原文件。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            if q.get("k") == "channels":  # 下载好的视频号，不用读微信
                try:
                    full = q.get("v") == "full"
                    path = wechat_yuanbao.file_in(app.channels.out_dir, q.get("p", ""), "video.mp4" if full else "cover.jpg")
                except wechat_yuanbao.YuanbaoError as e:
                    return self.reply(404, {"error": str(e)})
                return self.send_file(path, "video/mp4" if full else "image/jpeg")
            msg = wechat_media.msg_dir()
            try:
                if not msg:
                    raise wechat_media.MediaError("未初始化")
                if q.get("k") == "img":
                    raw, mime = wechat_media.image(msg, q.get("p", ""), q.get("v") == "full", wechat_media.load_key())
                elif q.get("k") in ("sticker", "thumb"):  # 链接卡片的缩略图和表情是同一套取法、同一套规则（spec 4.4）
                    raw, mime = wechat_media.sticker(q.get("p", ""))
                elif q.get("k") == "finder":
                    raw, mime = wechat_media.finder(msg, q.get("p", ""), q.get("v") == "full")
                elif q.get("k") == "voice":
                    return self.send_ranged(voice_wav(cli_bin(), q.get("p", "")), "audio/wav")
                elif q.get("k") == "file":
                    path = wechat_media.file_path(msg, q.get("p", ""))
                    # 一律当附件下载，不在控制台页面里打开（文件可能是网页、脚本）
                    return self.send_file(path, "application/octet-stream",
                                          [("Content-Disposition", "attachment; filename*=UTF-8''" + quote(path.name, safe=""))])
                elif q.get("k") == "video":
                    got = wechat_media.video(msg, q.get("p", ""), q.get("v") != "full", wechat_media.load_key())
                    if isinstance(got, Path):
                        return self.send_file(got, "video/mp4")
                    raw, mime = got
                else:
                    raise wechat_media.MediaError("类型不对")
            except wechat_media.MediaError as e:
                return self.reply(404, {"error": str(e)})
            self.send_response(200)
            self.media_headers(mime, len(raw))
            self.wfile.write(raw)

        def media_headers(self, mime, length):
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")  # 别的网页不能嵌入本机的聊天图片
            self.end_headers()

        def send_file(self, path, mime, headers=()):
            def copy(start, length):
                with open(path, "rb") as f:
                    f.seek(start)
                    while length > 0 and (chunk := f.read(min(1 << 20, length))):
                        self.wfile.write(chunk)
                        length -= len(chunk)
            self.ranged(path.stat().st_size, mime, copy, headers)

        def send_ranged(self, raw, mime):
            self.ranged(len(raw), mime, lambda start, length: self.wfile.write(raw[start:start + length]))

        def ranged(self, size, mime, write, headers=()):
            """支持单段 Range（Safari 播放音视频必须）。"""
            start, end = 0, size - 1
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m and (m[1] or m[2]):
                start, end = (int(m[1]), min(int(m[2] or end), end)) if m[1] else (max(0, size - int(m[2])), end)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
            for name, value in headers:
                self.send_header(name, value)
            self.media_headers(mime, end - start + 1)
            try:
                write(start, end - start + 1)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 拖动进度条时浏览器会主动断开

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)  # 先绑端口：被占了就在这里抛，App 还没建、监控和清理都没动
    server.console_key = key
    try:
        app = App(Path(config_path), server.server_port)  # Handler 里用的 app 就是这个，要到真有请求时才取，这时候已经建好
        app.start()
    except BaseException:
        server.server_close()
        raise
    return server, app


def serve(config_path: Path, port: int):
    server, app = make_server(config_path, port)
    app.on_shutdown = server.shutdown
    with server:
        print(banner(server.server_port, server.console_key, sys.stdout.isatty()), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.on_shutdown = None
            app.monitor.request_stop(remember=False)  # 退出不算「停止监控」，下次起来接着监控
            app.close()  # 发送线程、拉取口的重试线程、自更新后台线程停下，放开拉取口的端口
