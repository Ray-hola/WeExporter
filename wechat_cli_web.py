"""本机网页控制台：初始化、选会话、配目的地、跑监控。只监听 127.0.0.1。"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import functools
import secrets
import sqlite3
import subprocess
from threading import Event, Thread
import time
from urllib.parse import parse_qs, quote, urlsplit

import wechat_links
import wechat_records
import wechat_yuanbao
import wechat_media
import wechat_pipeline as pipeline
from wechat_destinations import DestinationError, DestinationStore
from wechat_inbox import Inbox, MANUAL
from wechat_monitor import Monitor
from wechat_settings import Settings

ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/js/core.js": ("js/core.js", "text/javascript"),
    "/js/sessions.js": ("js/sessions.js", "text/javascript"),
    "/js/history.js": ("js/history.js", "text/javascript"),
    "/js/channels.js": ("js/channels.js", "text/javascript"),
    "/js/destinations.js": ("js/destinations.js", "text/javascript"),
    "/js/inbox.js": ("js/inbox.js", "text/javascript"),
    "/js/group-editor.js": ("js/group-editor.js", "text/javascript"),
    "/js/settings.js": ("js/settings.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
POST_ACTIONS = {"init", "image-key", "history", "export", "export-links", "monitor-start", "monitor-stop",
                "group-save", "group-delete", "group-run", "archive-reveal", "settings-save",
                "channels-add", "channels-reveal", "yuanbao-cookie",
                "destination-add", "destination-delete", "destination-test",
                "inbox-read", "inbox-star", "inbox-send"}
MAX_BODY = 16 * 1024
INBOX_LIMIT = 200  # 收件箱一页最多几条
CURSOR_MAX = 10 ** 12  # before、after 这类数字参数的上限（SQLite 的整数装得下）
# 同一条里有几个视频号链接、状态不一样时，页面只显示最要紧的那个
CHANNELS_STATES = ("要登录", "失败", "下载中", "排队", "已下载")
SUMMARY_HEAD = 20  # 视频号配元宝总结：文案去掉空白后取前几个字比
EXPORT_MAX = 20000  # 按会话导出的上限
EXPORT_SEARCH_MAX = 5000  # 关键词导出的上限（search 每页 500，越往后越慢）
SESSION_LIST_MAX = 5000  # 页面上列全部会话；监控轮询仍只看最近 50 个（有新消息的一定排在前面）
SPECIAL_NAMES = {"filehelper": "文件传输助手"}  # 通讯录里没有备注时，上游只显示 username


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


def summary_key(author, description):
    """视频号配元宝总结的键：(作者, 文案去掉所有空白后的前 SUMMARY_HEAD 个字)。作者或文案不是字符串、文案去掉空白后是空的，没有键（None）。"""
    if not isinstance(author, str) or not isinstance(description, str):
        return None
    head = "".join(description.split())[:SUMMARY_HEAD]
    return (author, head) if head else None


class App:
    """把三个后端模块收在一处，端点都走它。"""

    def __init__(self, config_path: Path):
        self.settings = Settings(config_path.with_name("settings.json"))  # 全局设置，见 wechat_settings
        self.destinations = DestinationStore(config_path.with_name("destinations.json"))
        self.channels = wechat_yuanbao.Jobs(self.settings.channels_dir())  # 视频号下载，见 wechat_yuanbao
        self.inbox = Inbox(config_path.with_name("inbox.db"))  # 收件箱，见 wechat_inbox
        # 每条新消息存 JSONL；里面的视频号分享链接自动排进下载；过了组过滤的进收件箱
        self.monitor = Monitor(cli_bin(), self.destinations, config_path.with_name("monitor-state.json"),
                               archive_for=lambda g: wechat_records.Archive(
                                   wechat_records.group_dir(g, self.settings.archive_dir()), cli_bin),
                               channels=self.channels, inbox=self.inbox, settings=self.settings)
        self.links_before = config_path.with_name("links-before")  # 进群前的链接，见 wechat_links

    def start(self) -> None:
        """端口绑上之后才做的事：接着上次在监控的组，再清一次过期消息。别的控制台占着端口时，这个控制台不该动监控和清理。"""
        if self.inbox.recovered:  # 收件箱库坏了、启动时改名重建过：活动里留一句
            self.monitor._log(None, None, "error", self.inbox.recovered)
        self.monitor.resume()
        self.monitor.last_cleanup = time.time()  # 记下这次清理：监控线程 5 秒后第一次醒来就不再清一遍（两遍同时删同一批文件）
        try:  # 没有组在跑时监控线程不起，清理就永远不跑；启动时清一次，出意外只记一条，不挡控制台起来
            self.monitor.cleanup(time.time())
        except Exception as e:
            self.monitor._log(None, None, "error", "清理旧消息失败：%s" % type(e).__name__)

    def state(self) -> dict:
        return {"setup": pipeline.setup_status(cli_bin()), "monitor": self.monitor.status(),
                "destinations": self.destinations.public(), "archive_dir": str(self.settings.archive_dir()),
                "settings": self.settings.get(), "unread": self.unread_total()}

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
        """/api/inbox 的内容：一页消息（每条多一个视频号下载状态）、has_more、各组未读数。q 是查询串里的参数。"""
        limit = int_arg(q, "limit", 1, INBOX_LIMIT)
        page = self.inbox.list(q.get("group") or None, q.get("view") or "unread", int_arg(q, "before", 0, CURSOR_MAX),
                               50 if limit is None else limit)
        self.channels_states(page["items"])
        return {**page, "unread": self.unread()}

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
        ids, group = data.get("ids"), data.get("group")
        if ids is None and group is None:
            raise ValueError("要说清楚标哪些已读。")
        if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) and len(i) <= 200 for i in ids)):
            raise ValueError("消息 id 列表不对。")
        if group is not None and not isinstance(group, str):
            raise ValueError("监控组不对。")
        self.inbox.mark_read(ids, None if group in (None, "all") else group, everything=group == "all")
        return {"unread": self.unread()}

    def inbox_send(self, data: dict) -> dict:
        """把收件箱里的一条手动发给一个目的地；发不出去不算请求有错，ok 为 false 带原因。结果记进这条的投递，组记作 manual（wechat_inbox.MANUAL）。"""
        msg_id, dest_id = data.get("id"), data.get("dest")
        if not isinstance(msg_id, str) or not isinstance(dest_id, str):
            raise ValueError("请求格式不正确。")
        record = self.inbox.get(msg_id)
        if record is None:
            raise ValueError("消息不在收件箱里")
        if not any(d["id"] == dest_id for d in self.destinations.public()):
            raise DestinationError("没有这个目的地")
        if isinstance(record.get("media"), dict):  # 控制台取文件的地址对外没用，和自动投递的记录保持一致
            record["media"].pop("url", None)
        chat, sender = record.get("chat") or {}, (record.get("sender") or {}).get("name") or ""
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(record.get("timestamp") or 0))
        text = record.get("text") or ""
        message = {"time": stamp, "sender": sender, "text": text, "raw": "[%s] %s%s" % (stamp, sender + ": " if sender else "", text),
                   "record": record}
        results = self.destinations.deliver_to([dest_id], {"chat": chat.get("name", ""), "username": chat.get("id", "")}, [message], cli_bin())
        if not results:  # 刚好被删了
            raise DestinationError("没有这个目的地")
        try:
            self.inbox.record_delivery([msg_id], MANUAL, results)
        except (sqlite3.Error, OSError) as e:  # 已经发出去了：别让页面报错、用户重发一遍；记一条活动（不带消息内容）就行
            self.monitor._log(None, None, "error", "手动发送的结果没记进收件箱：%s" % type(e).__name__)
        return {"ok": results[0]["ok"], "detail": results[0]["detail"], "name": results[0]["name"]}

    def sessions(self) -> dict:
        rows = pipeline.list_sessions(cli_bin(), limit=SESSION_LIST_MAX)
        watched = set(self.monitor.watched())
        return {"sessions": [{
            "chat": SPECIAL_NAMES.get(r.get("chat") or r["username"], r.get("chat", "")), "username": r["username"],
            "is_group": bool(r.get("is_group")),
            "unread": r.get("unread", 0), "last_message": r.get("last_message", ""),
            "time": r.get("time", ""), "watched": r["username"] in watched,
        } for r in rows if not folder_entry(r["username"])]}

    def action(self, name: str, data: dict) -> dict:
        if name == "init":
            return pipeline.run_init_privileged(cli_bin())
        if name == "image-key":
            return pipeline.obtain_image_key()
        if name == "group-save":
            return {"group": self.monitor.save_group(data), "monitor": self.monitor.status()}
        if name == "group-delete":
            self.monitor.delete_group(str(data.get("id", "")))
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
            saved = self.settings.save(data)
            self.channels.out_dir = self.settings.channels_dir()
            if saved["retention_days"] != days:  # 保留期换了：清理时间归零，监控线程下一次醒来就按新的清，不等到一天以后
                self.monitor.last_cleanup = 0.0
            return saved
        if name == "history":
            offset = data.get("offset", 0)
            if type(offset) is not int or not 0 <= offset <= 1_000_000:
                raise ValueError("翻页参数不正确。")
            query, at = self.query(data), data.get("at")  # at：取到这一秒为止（定位到某条），由 pipeline 校验
            title, msgs = pipeline.query_messages(cli_bin(), **query, offset=offset, media=True, at=at)
            out = {"title": title, "messages": msgs, "offset": offset,
                   "has_more": len(msgs) == pipeline.PAGE_SIZE, "search": bool(query["keyword"])}
            if at is not None:  # 前端高亮的那条：at 那一分钟里最后一条（页是取到 at 为止的，也就是 at 当时或之前最新的）
                minute = time.strftime("%Y-%m-%d %H:%M", time.localtime(at))
                out["focus"] = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i]["time"][:16] == minute), None)
            return out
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
            return self.destinations.delete(str(data.get("id", "")))
        if name == "destination-test":
            return self.destinations.test(str(data.get("id", "")), cli_bin())
        if name == "inbox-read":
            return self.inbox_read(data)
        if name == "inbox-star":
            if not isinstance(data.get("id"), str) or not isinstance(data.get("on"), bool):
                raise ValueError("请求格式不正确。")
            self.inbox.star(data["id"], data["on"])
            return {"ok": True}
        if name == "inbox-send":
            return self.inbox_send(data)
        raise ValueError("操作不存在。")

    @staticmethod
    def query(data: dict) -> dict:
        """查询历史的条件：会话、关键词、起止日期、消息类型。日期和类型由 pipeline 再校验。"""
        chat, keyword = data.get("chat") or "", data.get("keyword") or ""
        if not isinstance(chat, str) or not isinstance(keyword, str) or len(chat) > 200 or len(keyword) > 100:
            raise ValueError("查询条件不正确。")
        keyword = keyword.strip()
        # 以 - 开头会被 wechat-cli 当成选项
        if chat.startswith("-") or keyword.startswith("-"):
            raise ValueError("会话名和关键词不能以 - 开头。")
        return {"chat": chat, "keyword": keyword, "start": data.get("start") or "",
                "end": data.get("end") or "", "msg_type": data.get("type") or ""}

    def export(self, data: dict) -> dict:
        fmt = data.get("format")
        if fmt not in ("txt", "md", "json"):
            raise ValueError("导出格式无效。")
        query, records = self.query(data), fmt == "json"
        if query["keyword"]:
            title, msgs, offset = "", [], 0
            while len(msgs) < EXPORT_SEARCH_MAX:
                title, page = pipeline.query_messages(cli_bin(), **query, offset=offset,
                                                      limit=pipeline.SEARCH_MAX, timeout=180, records=records)
                msgs = page + msgs  # 越往后越早
                if len(page) < pipeline.SEARCH_MAX:
                    break
                offset += pipeline.SEARCH_MAX
            truncated = len(msgs) >= EXPORT_SEARCH_MAX
        else:
            title, msgs = pipeline.query_messages(cli_bin(), **query, limit=EXPORT_MAX, timeout=300, records=records)
            truncated = len(msgs) >= EXPORT_MAX
        if records:  # 结构化 JSON 连同图片视频文件打成 zip，直接存进「下载」
            if not query["keyword"]:  # 搜索结果不是连着的消息，不分组
                wechat_records.assign_groups(msgs)
            path = wechat_records.export_zip(title, msgs, wechat_records.EXPORT_DIR, cli_bin(),
                                             {"query": {k: v for k, v in query.items() if v}, "truncated": truncated})
            return {"saved": str(path), "filename": path.name, "count": len(msgs), "truncated": truncated}
        cond = [f"关键词「{query['keyword']}」" if query["keyword"] else "",
                f"{query['start'] or '最早'} 至 {query['end'] or '最新'}" if query["start"] or query["end"] else "",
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
        return {"filename": f"{wechat_links.safe_name(title)}-{time.strftime('%Y%m%d')}.{fmt}", "content": body,
                "count": len(msgs), "truncated": truncated}


def make_server(config_path: Path, port: int):
    assets = Path(__file__).with_name("web")
    csrf = secrets.token_urlsafe(24)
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

        def send(self, status, raw, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(raw)

        def reply(self, status, data):
            self.send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json")

        def host_allowed(self):
            if self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}":
                return True
            self.reply(403, {"error": "请使用本机控制台地址。"})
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
            if not self.host_allowed():
                return
            if self.path == "/api/state":
                try:
                    self.reply(200, {**app.state(), "csrf": csrf})
                except pipeline.PipelineError as e:
                    self.reply(200, {"setup": {"state": "error"}, "monitor": self.monitor_safe(),
                                     "destinations": app.destinations.public(), "settings": app.settings.get(),
                                     "unread": app.unread_total(), "error": str(e), "csrf": csrf})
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
                self.inbox_list()
            elif self.path == "/api/events" or self.path.startswith("/api/events?"):
                self.events()
            elif self.path == "/api/destinations":
                self.reply(200, {"destinations": app.destinations.public()})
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
            if not self.host_allowed():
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
            except (ValueError, DestinationError, OSError, wechat_yuanbao.YuanbaoError) as e:
                self.reply(400, {"error": error_message(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "收件箱读写失败，请重试。"})

        def inbox_list(self):
            """/api/inbox?group=&view=unread|all|starred&before=&limit=：收件箱一页，新的在前。group 为空是全部。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                self.reply(200, app.inbox_page(q))
            except ValueError as e:
                self.reply(400, {"error": str(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "收件箱读取失败，请重试。"})

        def events(self):
            """/api/events?after=：给菜单栏 app 的事件。不带 after（第一次来）只给最新游标，不给事件。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                self.reply(200, app.inbox.events_after(int_arg(q, "after", 0, CURSOR_MAX)))
            except ValueError as e:
                self.reply(400, {"error": str(e)})
            except sqlite3.Error:
                self.reply(500, {"error": "收件箱读取失败，请重试。"})

        def messages(self):
            """/api/messages?chat=&keyword=&start=&end=&type=&offset=&limit=：结构化记录（wechat-message/1），
            媒体带 /api/media 的地址。和其他 GET 一样只认本机控制台地址，不要令牌。"""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                offset, limit = int(q.get("offset", 0)), int(q.get("limit", pipeline.PAGE_SIZE))
                if not 0 <= offset <= 1_000_000 or not 1 <= limit <= pipeline.SEARCH_MAX:
                    raise ValueError
            except ValueError:
                return self.reply(400, {"error": "offset、limit 不对（limit 1–500）。"})
            try:
                query = App.query(q)
                # 按会话翻页时往前多取几条，这页开头那组要是从上一页开始的，组号也接得上；搜索结果不分组
                extra = 0 if query["keyword"] else wechat_records.GROUP_CONTEXT
                title, rows = pipeline.query_messages(cli_bin(), **query, offset=offset, limit=limit + extra, records=True)
            except pipeline.PipelineError as e:
                return self.reply(502, {"error": str(e)})
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            if extra:
                wechat_records.assign_groups(rows)
            has_more, rows = (len(rows) > limit if extra else len(rows) == limit), rows[-limit:]
            self.reply(200, {"schema": wechat_records.SCHEMA, "title": title, "offset": offset, "count": len(rows),
                             "has_more": has_more,
                             "messages": [wechat_records.public(r, media_url=True) for r in rows]})

        def media(self):
            """/api/media?k=img|video|sticker|finder|voice|file&p=相对路径或标记&v=thumb|full：
            解密后的图片、视频缩略图、可拖动的视频、代取的表情、视频号封面、转好的语音，或下载原文件。"""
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
                elif q.get("k") == "sticker":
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
    try:
        app = App(Path(config_path))  # Handler 里用的 app 就是这个，要到真有请求时才取，这时候已经建好
        app.start()
    except BaseException:
        server.server_close()
        raise
    return server, app


def serve(config_path: Path, port: int):
    server, app = make_server(config_path, port)
    with server:
        print(f"本机控制台 http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.monitor.request_stop(remember=False)  # 退出不算「停止监控」，下次起来接着监控
