"""本机网页控制台：初始化、选会话、配目的地、跑监控。只监听 127.0.0.1。"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import functools
import secrets
import subprocess
from threading import Event, Thread
import time
from urllib.parse import parse_qs, quote, urlsplit

import wechat_links
import wechat_yuanbao
import wechat_media
import wechat_pipeline as pipeline
from wechat_destinations import DestinationError, DestinationStore
from wechat_monitor import Monitor

ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
POST_ACTIONS = {"init", "image-key", "watch", "history", "export", "export-links", "monitor-start", "monitor-stop",
                "channels-add", "channels-reveal", "yuanbao-cookie",
                "destination-add", "destination-delete", "destination-test"}
MAX_BODY = 16 * 1024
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


class App:
    """把三个后端模块收在一处，端点都走它。"""

    def __init__(self, config_path: Path):
        self.destinations = DestinationStore(config_path.with_name("destinations.json"))
        self.monitor = Monitor(cli_bin(), self.destinations, config_path.with_name("monitor-state.json"))
        self.links_before = config_path.with_name("links-before")  # 进群前的链接，见 wechat_links
        self.channels = wechat_yuanbao.Jobs(wechat_yuanbao.OUT_DIR)  # 视频号下载，见 wechat_yuanbao

    def state(self) -> dict:
        return {"setup": pipeline.setup_status(cli_bin()), "monitor": self.monitor.status(),
                "destinations": self.destinations.public()}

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
        if name == "watch":
            users = data.get("usernames")
            if not isinstance(users, list):
                raise ValueError("请选择要监控的会话。")
            return {"watched": self.monitor.set_watched(users)}
        if name == "history":
            offset = data.get("offset", 0)
            if type(offset) is not int or not 0 <= offset <= 1_000_000:
                raise ValueError("翻页参数不正确。")
            query = self.query(data)
            title, msgs = pipeline.query_messages(cli_bin(), **query, offset=offset, media=True)
            return {"title": title, "messages": msgs, "offset": offset,
                    "has_more": len(msgs) == pipeline.PAGE_SIZE, "search": bool(query["keyword"])}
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
        if name == "monitor-start":
            if not self.monitor.watched():
                raise ValueError("请先在「监控谁」里选择会话。")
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
        if fmt not in ("txt", "md"):
            raise ValueError("导出格式无效。")
        query = self.query(data)
        if query["keyword"]:
            title, msgs, offset = "", [], 0
            while len(msgs) < EXPORT_SEARCH_MAX:
                title, page = pipeline.query_messages(cli_bin(), **query, offset=offset,
                                                      limit=pipeline.SEARCH_MAX, timeout=180)
                msgs = page + msgs  # 越往后越早
                if len(page) < pipeline.SEARCH_MAX:
                    break
                offset += pipeline.SEARCH_MAX
            truncated = len(msgs) >= EXPORT_SEARCH_MAX
        else:
            title, msgs = pipeline.query_messages(cli_bin(), **query, limit=EXPORT_MAX, timeout=300)
            truncated = len(msgs) >= EXPORT_MAX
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
    app = App(Path(config_path))
    assets = Path(__file__).with_name("web")
    csrf = secrets.token_urlsafe(24)
    # 浏览器放音频会分几次按 Range 取同一条，转好的 WAV 留几条，不必每次重新解码
    voice_wav = functools.lru_cache(maxsize=16)(pipeline.voice_wav)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, *args):
            pass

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

        def do_GET(self):
            if not self.host_allowed():
                return
            if self.path == "/api/state":
                try:
                    self.reply(200, {**app.state(), "csrf": csrf})
                except pipeline.PipelineError as e:
                    self.reply(200, {"setup": {"state": "error"}, "monitor": self.monitor_safe(),
                                     "destinations": app.destinations.public(), "error": str(e), "csrf": csrf})
            elif self.path == "/api/sessions":
                try:
                    self.reply(200, app.sessions())
                except pipeline.PipelineError as e:
                    self.reply(400, {"error": str(e)})
            elif self.path == "/api/channels":
                out = app.channels.out_dir
                self.reply(200, {"yuanbao": {"logged_in": wechat_yuanbao.logged_in(wechat_yuanbao.load_cookie()),
                                             "expired": app.channels.expired},
                                 "jobs": app.channels.status(), "items": wechat_yuanbao.downloads(out), "out_dir": str(out)})
            elif self.path == "/api/destinations":
                self.reply(200, {"destinations": app.destinations.public()})
            elif self.path.startswith("/api/media?"):
                self.media()
            elif self.path in ASSETS:
                name, media = ASSETS[self.path]
                self.send(200, (assets / name).read_bytes(), media)
            else:
                self.reply(404, {"error": "页面不存在。"})

        def monitor_safe(self):
            try:
                return app.monitor.status()
            except Exception:
                return {"running": False, "monitor": "idle", "watched": [], "activity": []}

        def do_POST(self):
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

    return ThreadingHTTPServer(("127.0.0.1", port), Handler), app


def serve(config_path: Path, port: int):
    server, app = make_server(config_path, port)
    with server:
        print(f"本机控制台 http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.monitor.request_stop()
