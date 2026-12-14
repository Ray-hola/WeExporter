"""拉取口：单独的一个小监听口，接收端带令牌来取发件流里的批次、取完确认。协议见 docs/protocol.md 第 5 节。

只有两个接口：
  GET  /v1/feed/next?after=&limit=                          → {"batches", "next_after", "has_more"}
  POST /v1/feed/ack  {"through_seq": n} 或 {"batch_ids": []}  → {"acked": 这次确认的批数}
令牌（Authorization: Bearer）决定取哪个「拉取口」目的地的发件流；令牌只存 sha256（DestinationStore.by_token 比），
没带、对不上一律 401，不说有没有这个发件流。这个口没有控制台页面、不认控制台的令牌、不发 CORS 头，一行日志都不打（请求里有令牌）。
开关和地址（设置里的 feed）由控制台管：FeedServer.start 绑定并在后台线程里服务，stop 放开端口。
开在局域网时谁都连得上：同时最多处理 MAX_CONN 个连接（多的直接关掉），从连上到认出令牌最多 REQUEST_SEC 秒（慢慢滴请求的到点断开）——
没令牌的人开一堆慢连接，耗不光控制台进程的文件描述符（launchd 默认软上限 256，发件流、收件箱每次操作都要开库）。
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import socketserver
import threading
import time
from urllib.parse import parse_qs, urlsplit

from wechat_outbox import FEED_LIMIT_MAX

MAX_BODY = 16 * 1024  # ack 的体最多多大
DRAIN_MAX = 64 * 1024  # 体超限时，声明在这个大小以内的先读掉再回 413：不读就关连接，对方还在发的话会被重置，413 都收不到
SEQ_MAX = 2 ** 63 - 1  # SQLite 整数的上限，再大的 seq 查不了
UINT_RE = re.compile(r"[0-9]{1,19}")
MAX_CONN = 16  # 同时最多处理几个连接，多的直接关掉
REQUEST_SEC = 10  # 从连上到认出令牌最多多久（之后的回应可能很大，按单次读写的超时走）
IO_SEC = 15  # 单次读写最多等多久


def _uint(q: dict, name: str, default: int, low: int) -> int:
    """查询串里的整数参数：没给用 default；只认数字（不收正负号、空格、小数、空串），小于 low 或超出整数范围抛 ValueError。"""
    text = q.get(name)
    if text is None:
        return default
    if not UINT_RE.fullmatch(text) or not low <= int(text) <= SEQ_MAX:
        raise ValueError(f"{name} 要是整数（{low} 起）")
    return int(text)


class _Httpd(ThreadingHTTPServer):
    """连接数有上限：verify_request 不阻塞地取一个名额，取不到这个连接直接关掉；处理完（shutdown_request）放回。"""

    def __init__(self, *args, **kw):
        self._slots = threading.BoundedSemaphore(MAX_CONN)
        self._held = set()  # 占着名额的连接（被拒的连接也会走 shutdown_request，不能多放）
        self._held_lock = threading.Lock()
        super().__init__(*args, **kw)

    def verify_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            return False
        with self._held_lock:
            self._held.add(request)
        return True

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self._held_lock:
                held = request in self._held
                self._held.discard(request)
            if held:
                self._slots.release()

    def handle_error(self, request, client_address):
        pass  # 默认往 stderr 打 traceback：这个口一行日志都不打

    def server_bind(self):
        # 不走 HTTPServer 的：它绑完要反查主机名（getfqdn），没网时能卡好几秒，而 start 是在设置保存的请求里调的
        socketserver.TCPServer.server_bind(self)
        self.server_port = self.server_address[1]


def _handler(feed: "FeedServer"):
    class Handler(BaseHTTPRequestHandler):
        responded = False  # 已经开始回应了（出意外时不能再补一个 500，只能断开）

        def setup(self):
            super().setup()
            self.connection.settimeout(IO_SEC)
            # 单次读的超时管不住每次滴一个字节的：到总时限把连接 shutdown，卡在读上的立刻返回。认出令牌就取消（authorized）
            self.cut = threading.Timer(REQUEST_SEC, self.hang_up)
            self.cut.daemon = True
            self.cut.start()

        def handle(self):
            try:
                super().handle()
            except OSError:  # 对方断开、总时限到了被 shutdown：没什么可回的，安静结束
                pass

        def hang_up(self):
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:  # 已经关了
                pass

        def finish(self):
            self.cut.cancel()
            super().finish()

        def log_message(self, *args):
            pass

        def send_response(self, *args, **kw):
            self.responded = True
            super().send_response(*args, **kw)

        def reply(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self.serve("GET")

        def do_POST(self):
            self.serve("POST")

        def serve(self, method):
            try:
                try:
                    url = urlsplit(self.path)
                except ValueError:  # 地址写得离谱（比如 [ 没配对）
                    url = urlsplit("")
                if (method, url.path) == ("GET", "/v1/feed/next"):
                    self.next(url.query)
                elif (method, url.path) == ("POST", "/v1/feed/ack"):
                    self.ack()
                else:  # 先看路径再看令牌：这个口上只有这两个接口，别的哪怕带着令牌也是 404
                    self.reply(404, {"error": "没有这个接口"})
            except Exception as e:
                self.crashed(e)

        def crashed(self, e):
            """没人接住的意外（多半是发件流读写出错）：回一个通用的 500，不带细节。对方自己走了（断开、超时）不算意外。"""
            if isinstance(e, (ConnectionError, TimeoutError)):
                return
            if not self.responded:
                try:
                    self.reply(500, {"error": "服务出了点意外，请重试。"})
                except OSError:
                    pass

        def authorized(self):
            """Authorization: Bearer <令牌> 对得上哪个拉取口目的地就返回它；对不上回 401、返回 None。"""
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            dest = feed.destinations.by_token(token.strip()) if scheme.lower() == "bearer" else None
            if dest is None:
                self.reply(401, {"error": "令牌不对"})
            else:  # 认出来了：回应（最多 50 批 × 1 MB）在慢的链路上要写一阵子，不按总时限断
                self.cut.cancel()
            return dest

        def next(self, query):
            dest = self.authorized()
            if dest is None:
                return
            q = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}
            try:
                after = _uint(q, "after", 0, 0)
                limit = _uint(q, "limit", FEED_LIMIT_MAX, 1)  # 比 50 大的 feed_next 夹到 50
            except ValueError as e:
                self.reply(400, {"error": str(e)})
                return
            self.reply(200, feed.outbox.feed_next(dest["id"], after, limit))

        def ack(self):
            size = self.headers.get("Content-Length", "")
            size = int(size) if size.isascii() and size.isdigit() and len(size) <= 12 else None
            # 先把体读掉（声明得不大的话）再回应：401、413 这些早早回了就关连接，对方还在发的话会被重置
            body = self.rfile.read(size) if size and size <= DRAIN_MAX else b""
            dest = self.authorized()
            if dest is None:
                return
            if size is None:
                self.reply(400, {"error": "请求格式不正确。"})
                return
            if size > MAX_BODY:
                self.reply(413, {"error": "请求体太大（最多 %d KB）。" % (MAX_BODY // 1024)})
                return
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                data = None
            has_seq, has_ids = isinstance(data, dict) and "through_seq" in data, isinstance(data, dict) and "batch_ids" in data
            if has_seq == has_ids:  # 不是对象、两样都没给、两样都给了
                self.reply(400, {"error": '体要写成 {"through_seq": 整数} 或 {"batch_ids": [批次 id…]}，二选一。'})
                return
            if has_seq:
                valid = type(data["through_seq"]) is int and 0 <= data["through_seq"] <= SEQ_MAX
            else:
                valid = isinstance(data["batch_ids"], list) and all(isinstance(b, str) for b in data["batch_ids"])
            if not valid:
                self.reply(400, {"error": "through_seq 要是整数，batch_ids 要是字符串列表。"})
                return
            acked = feed.outbox.ack(dest["id"], time.time(), through_seq=data.get("through_seq"), batch_ids=data.get("batch_ids"))
            if acked and feed.on_ack:
                try:
                    feed.on_ack(dest, acked)
                except Exception:  # 批次已经确认了，回调（收件箱标「已被取走」）出错不该让对方以为没确认成
                    pass
            self.reply(200, {"acked": len(acked)})

    return Handler


class FeedServer:
    """拉取口服务。on_ack(dest, batch_ids) 在每次确认了批次之后调（dest 是令牌对上的那个目的地，batch_ids 是这次确认的，按 seq）；
    出错不影响回应。start 绑不上抛 OSError；start / stop 重复调没事，stop 之后同一个对象能再 start。"""

    def __init__(self, outbox, destinations, host: str, port: int, on_ack=None):
        self.outbox, self.destinations, self.host, self.port, self.on_ack = outbox, destinations, host, port, on_ack
        self.httpd = None
        self._thread = None
        self._lock = threading.Lock()

    @property
    def address(self) -> str:
        """"host:port"；起着的时候端口是真绑到的（port 给 0 时由系统挑）。"""
        httpd = self.httpd
        return f"{self.host}:{httpd.server_port if httpd else self.port}"

    def start(self) -> None:
        with self._lock:
            if self.httpd:
                return
            httpd = _Httpd((self.host, self.port), _handler(self))  # 绑不上抛 OSError
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, name="weexporter-feed", daemon=True)
            thread.start()
            self.httpd, self._thread = httpd, thread

    def stop(self) -> None:
        with self._lock:
            httpd, thread, self.httpd, self._thread = self.httpd, self._thread, None, None
            if httpd:
                httpd.shutdown()
                httpd.server_close()
                thread.join()
