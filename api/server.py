#!/usr/bin/env python3
"""把 wechat-cli 查询、消息留存和链接知识本包装成本机 HTTP API，供机器人或 agent 调用。

只读：不发送、回复、修改或删除微信消息。
默认只监听 127.0.0.1。除 /health 和 /openapi.json 外，请求都要带 Authorization: Bearer <api.key>。

服务里带着消息库监视：库文件有变化、停下来约 8 秒后产生一条事件。
谁想知道微信有新动静，可以用 POST /hooks 注册自己的回调地址（推送，可注册多个），
也可以用 GET /events 长轮询拉取（适合没有公网地址的本机 agent）。

配置、密钥、日志都放在本脚本所在文件夹：
  config.json   可选：host、port、wechat_cli（可执行文件的完整路径）、tz（留存换算时区，默认本机）、
                message_dir（默认用 wechat-cli 记下的 db_dir）
  api.key       接口密钥，第一次启动时生成，权限 600，不要提交到 git
  hooks.json    已注册的回调，含各自的签名密钥，权限 600，不要提交到 git
  api.log       请求记录，只记方法、路径和状态码，不记参数和聊天内容
数据写在上一级的 archive/<会话名>/ 和 knowledge/<会话名>/。
"""
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CONFIG_PATH = os.path.join(HERE, "config.json")
KEY_PATH = os.path.join(HERE, "api.key")
HOOKS_PATH = os.path.join(HERE, "hooks.json")
LOG_PATH = os.path.join(HERE, "api.log")
EXTRACT = os.path.join(ROOT, "tools", "extract_link_urls.py")
MERGE = os.path.join(ROOT, "scripts", "merge_archive.py")
NOTEBOOK = os.path.join(ROOT, "scripts", "build_link_notebook.py")
WATCHER = os.path.join(ROOT, "hook", "watch_wechat.py")
DEFAULT_PORT = 18766
MAX_BODY = 64 * 1024
TIMEOUT = 300
POLL_SEC = 3
QUIET_SEC = 8
MAX_EVENTS = 200
MAX_WAIT = 60
WRITE_LOCK = threading.Lock()  # 留存和知识本同一时间只让一个请求写
HOOKS_LOCK = threading.Lock()

config = {}
api_key = ""
wechat_cli = ""
events = deque(maxlen=MAX_EVENTS)  # 只在内存里，重启清空
events_cond = threading.Condition()
hook_status = {}  # hook id -> 最近一次推送的时间和结果


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg + "\n"
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line)
    try:
        os.chmod(LOG_PATH, 0o600)
    except OSError:
        pass


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_or_create_key():
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_urlsafe(32)
    fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    log("已生成 api.key")
    return key


# ---------------- 参数 ----------------

def text(args, name, required=False):
    v = args.get(name)
    if isinstance(v, list):
        v = v[0] if v else None
    if v is None or v == "":
        if required:
            raise ApiError(400, "缺少参数 %s" % name)
        return None
    return str(v)


def number(args, name, kind=int):
    v = text(args, name)
    if v is None:
        return None
    try:
        return kind(v)
    except ValueError:
        raise ApiError(400, "参数 %s 要是数字" % name)


def flag(args, name):
    v = args.get(name)
    if isinstance(v, list):
        v = v[0] if v else None
    return v is True or str(v).lower() in ("true", "1", "yes")


def cli_opts(args, *names):
    # 用 --opt=value 的写法，值以 - 开头也不会被当成选项
    flags = {"start": "--start-time", "end": "--end-time", "limit": "--limit",
             "offset": "--offset", "type": "--type"}
    out = []
    for name in names:
        v = number(args, name) if name in ("limit", "offset") else text(args, name)
        if v is not None:
            out.append("%s=%s" % (flags[name], v))
    return out


def chat_dirs(chat):
    name = re.sub(r"[\\/:\x00-\x1f]", "_", chat).strip(" .")[:100]
    if not name:
        raise ApiError(400, "chat 不能用作文件夹名")
    return os.path.join(ROOT, "archive", name), os.path.join(ROOT, "knowledge", name)


def read_json(path, missing):
    if not os.path.exists(path):
        raise ApiError(404, missing)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------- 子进程 ----------------

def run(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ApiError(504, "%s 超时" % os.path.basename(argv[0]))


def last_line(p):
    lines = (p.stderr or p.stdout or "").strip().splitlines()
    return lines[-1][:300] if lines else "没有输出"


def run_json(argv, name):
    p = run(argv)
    try:
        data = json.loads(p.stdout)
    except ValueError:
        raise ApiError(502, "%s 失败：%s" % (name, last_line(p)))
    if p.returncode != 0:
        raise ApiError(502, "%s 失败：%s" % (name, data.get("error") if isinstance(data, dict) else last_line(p)))
    return data


def run_cli(sub, *argv):
    # --format 要放在 argv 前面：argv 里可能有 "--"，之后的都会被当成位置参数
    return run_json([wechat_cli, sub, "--format=json", *argv], "wechat-cli " + sub)


def run_script(path, *argv):
    return run_json([sys.executable, "-I", path, *argv], os.path.basename(path))


# ---------------- 接口 ----------------

def h_health(args):
    return {"ok": True}


def h_openapi(args):
    return openapi()


def h_sessions(args):
    return run_cli("sessions", *cli_opts(args, "limit"))


def h_history(args):
    chat = text(args, "chat", True)
    return run_cli("history", *cli_opts(args, "start", "end", "limit", "offset", "type"), "--", chat)


def h_search(args):
    q = text(args, "q", True)
    chats = args.get("chat") or []
    chats = [chats] if isinstance(chats, str) else chats
    return run_cli("search", *["--chat=%s" % c for c in chats],
                   *cli_opts(args, "start", "end", "limit", "offset", "type"), "--", q)


def h_archive_sync(args):
    chat = text(args, "chat", True)
    archive_dir, _ = chat_dirs(chat)
    history = run_cli("history", *cli_opts(args, "start", "end", "limit"), "--", chat)
    with WRITE_LOCK, tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "history.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False)
        argv = ["--history", path, "--archive", os.path.join(archive_dir, "merged_messages.json"), "--source", "api"]
        if config.get("tz"):
            argv.append("--tz=%s" % config["tz"])
        return run_script(MERGE, *argv)


def h_archive(args):
    chat = text(args, "chat", True)
    archive_dir, _ = chat_dirs(chat)
    msgs = read_json(os.path.join(archive_dir, "merged_messages.json"), "这个会话还没有留存，先调用 /archive/sync")
    since = text(args, "since")
    if since:
        msgs = [m for m in msgs if (m.get("time_taipei") or "") >= since]
    limit = number(args, "limit") or 200
    return {"chat": chat, "matched": len(msgs), "messages": msgs[-limit:]}


def h_links_refresh(args):
    chat = text(args, "chat", True)
    username = text(args, "username", True)
    archive_dir, knowledge_dir = chat_dirs(chat)
    argv = [sys.executable, "-I", EXTRACT, "--chat=%s" % username, "--include-quotes", "--format", "json"]
    for name in ("hours", "start", "end"):
        v = number(args, name, float) if name == "hours" else text(args, name)
        if v is not None:
            argv.append("--%s=%s" % (name, v))
    with WRITE_LOCK, tempfile.TemporaryDirectory() as tmp:
        p = run(argv)
        if p.returncode == 2:
            raise ApiError(404, "找不到这个会话：%s" % username)
        if p.returncode != 0:
            raise ApiError(502, "extract_link_urls.py 失败：%s" % last_line(p))
        links = os.path.join(tmp, "links.json")
        with open(links, "w", encoding="utf-8") as f:
            f.write(p.stdout)
        argv = ["--links", os.path.join(archive_dir, "links_merged.json"), "--add", links,
                "--out-dir", knowledge_dir, "--chat", username]
        merged = os.path.join(archive_dir, "merged_messages.json")
        if os.path.exists(merged):
            argv += ["--archive", merged]
        return run_script(NOTEBOOK, *argv)


def h_links(args):
    chat = text(args, "chat", True)
    _, knowledge_dir = chat_dirs(chat)
    return read_json(os.path.join(knowledge_dir, "links.json"), "这个会话还没有知识本，先调用 /links/refresh")


# ---------------- 事件和回调 ----------------

def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_hooks():
    if not os.path.exists(HOOKS_PATH):
        return []
    with open(HOOKS_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_hooks(hooks):
    tmp = HOOKS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(hooks, f, ensure_ascii=False, indent=2)
    os.replace(tmp, HOOKS_PATH)


def find_hook(hook_id):
    with HOOKS_LOCK:
        hook = next((h for h in load_hooks() if h["id"] == hook_id), None)
    if hook is None:
        raise ApiError(404, "没有这个 hook：%s" % hook_id)
    return hook


def deliver(hook, body):
    """POST 一条事件。X-Wechat-Signature 是用该 hook 的 secret 对请求体算的 HMAC-SHA256。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "WeExporter",
        "X-Wechat-Event-Id": str(body.get("id", 0)),
        "X-Wechat-Signature": "sha256=" + hmac.new(hook["secret"].encode(), data, hashlib.sha256).hexdigest(),
    }
    if hook.get("bearer"):
        headers["Authorization"] = "Bearer " + hook["bearer"]
    req = urllib.request.Request(hook["url"], data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
    except urllib.error.HTTPError as e:
        status = e.code
    except Exception as e:
        status = type(e).__name__
    hook_status[hook["id"]] = {"time": now(), "status": status}
    log("推送 hook %s：%s" % (hook["id"], status))  # 不记 url，里面可能带对方的密钥
    return status


def emit_event():
    """消息库有变化时调用：记一条事件，推给所有已注册的 hook。"""
    with HOOKS_LOCK:
        hooks = load_hooks()
    event = {"event": "wechat-db-changed", "time": now()}
    # 只有要求带消息的 hook 存在时才取新消息：new-messages 会推进 wechat-cli 自己的进度记录
    if any(h.get("include_messages") for h in hooks):
        try:
            event["messages"] = run_cli("new-messages")
        except ApiError as e:
            event["messages_error"] = str(e)
    with events_cond:
        last = events[-1]["id"] if events else 0
        event["id"] = max(last + 1, int(time.time() * 1000))
        events.append(event)
        events_cond.notify_all()
    bare = {k: v for k, v in event.items() if k not in ("messages", "messages_error")}
    for h in hooks:
        threading.Thread(target=deliver, args=(h, event if h.get("include_messages") else bare),
                         daemon=True).start()
    return event


def h_events(args):
    after = number(args, "after") or 0
    wait = min(max(number(args, "wait", float) or 0, 0), MAX_WAIT)
    deadline = time.time() + wait
    with events_cond:
        while True:
            found = [e for e in events if e["id"] > after]
            remaining = deadline - time.time()
            if found or remaining <= 0:
                return {"events": found, "last_id": found[-1]["id"] if found else after}
            events_cond.wait(remaining)


def h_hooks(args):
    with HOOKS_LOCK:
        hooks = load_hooks()
    return {"hooks": [{"id": h["id"], "url": h["url"], "include_messages": bool(h.get("include_messages")),
                       "created": h.get("created"), "last": hook_status.get(h["id"])} for h in hooks]}


def h_hooks_add(args):
    url = text(args, "url", True)
    if not re.match(r"^https?://", url):
        raise ApiError(400, "url 要以 http:// 或 https:// 开头")
    hook = {"id": secrets.token_hex(4), "url": url, "bearer": text(args, "bearer") or "",
            "include_messages": flag(args, "include_messages"),
            "secret": secrets.token_urlsafe(24), "created": now()}
    with HOOKS_LOCK:
        hooks = load_hooks()
        hooks.append(hook)
        save_hooks(hooks)
    log("新增 hook %s" % hook["id"])
    return {"id": hook["id"], "secret": hook["secret"],
            "note": "secret 只在这里显示一次，用它校验请求头 X-Wechat-Signature"}


def h_hooks_delete(args):
    hook_id = text(args, "id", True)
    with HOOKS_LOCK:
        hooks = load_hooks()
        left = [h for h in hooks if h["id"] != hook_id]
        if len(left) == len(hooks):
            raise ApiError(404, "没有这个 hook：%s" % hook_id)
        save_hooks(left)
    hook_status.pop(hook_id, None)
    log("删除 hook %s" % hook_id)
    return {"deleted": hook_id}


def h_hooks_test(args):
    hook = find_hook(text(args, "id", True))
    return {"id": hook["id"], "status": deliver(hook, {"event": "test", "id": 0, "time": now()})}


def load_watcher():
    spec = importlib.util.spec_from_file_location("watch_wechat", WATCHER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def watch(watcher, msg_dir):
    last = watcher.fingerprint(msg_dir)
    pending, changed_at = False, 0.0
    while True:
        time.sleep(POLL_SEC)
        fp = watcher.fingerprint(msg_dir)
        if fp != last:
            last, pending, changed_at = fp, True, time.time()
        elif pending and time.time() - changed_at >= QUIET_SEC:
            pending = False
            try:
                emit_event()
            except Exception as e:
                log("处理事件出错：%s" % type(e).__name__)


CHAT =("chat", "string", True, "会话名，和 wechat-cli history 用的一样")
START = ("start", "string", False, "起始时间 YYYY-MM-DD [HH:MM[:SS]]，本机时区")
END = ("end", "string", False, "结束时间，格式同 start")
LIMIT = ("limit", "integer", False, "返回数量")
OFFSET = ("offset", "integer", False, "分页偏移")
TYPE = ("type", "string", False, "消息类型：text、image、link、file、system 等")

# (方法, 路径) -> (处理函数, 说明, 参数)
ROUTES = {
    ("GET", "/health"): (h_health, "检查服务是否在运行，不需要密钥", []),
    ("GET", "/openapi.json"): (h_openapi, "本接口的 OpenAPI 描述，不需要密钥", []),
    ("GET", "/sessions"): (h_sessions, "最近会话列表（wechat-cli sessions）", [LIMIT]),
    ("GET", "/history"): (h_history, "某个会话的消息记录（wechat-cli history）",
                          [CHAT, START, END, LIMIT, OFFSET, TYPE]),
    ("GET", "/search"): (h_search, "搜索消息内容（wechat-cli search）", [
        ("q", "string", True, "关键词"),
        ("chat", "array", False, "限定会话，可写多次"),
        START, END, LIMIT, OFFSET, TYPE]),
    ("POST", "/archive/sync"): (h_archive_sync, "把会话消息追加进留存，不删除已有记录；返回新增条数",
                                [CHAT, START, END, LIMIT]),
    ("GET", "/archive"): (h_archive, "读取会话的消息留存", [
        CHAT,
        ("since", "string", False, "只要这个台北时间之后的消息，YYYY-MM-DD[ HH:MM]"),
        ("limit", "integer", False, "最多返回最近多少条，默认 200")]),
    ("POST", "/links/refresh"): (h_links_refresh, "提取链接卡片并更新链接知识本", [
        CHAT,
        ("username", "string", True, "会话 username，例如 xxx@chatroom，可从 /sessions 查到"),
        ("hours", "number", False, "只看最近 N 小时"),
        START, END]),
    ("GET", "/links"): (h_links, "读取会话的链接知识本", [CHAT]),
    ("GET", "/events"): (h_events, "消息库变化事件（长轮询）：返回 after 之后的事件，没有就最多等 wait 秒", [
        ("after", "integer", False, "上次拿到的 last_id，第一次传 0"),
        ("wait", "number", False, "没有新事件时最多等多少秒，0–60，默认 0")]),
    ("GET", "/hooks"): (h_hooks, "列出已注册的回调（不含 secret）", []),
    ("POST", "/hooks"): (h_hooks_add, "注册回调：消息库有变化时向 url 发 POST，带 X-Wechat-Signature 签名", [
        ("url", "string", True, "接收事件的地址，http:// 或 https://"),
        ("bearer", "string", False, "对方要求的令牌，推送时放在 Authorization: Bearer 里"),
        ("include_messages", "boolean", False, "推送时附带新消息（wechat-cli new-messages 的结果），默认否")]),
    ("POST", "/hooks/delete"): (h_hooks_delete, "删除回调", [("id", "string", True, "hook id")]),
    ("POST", "/hooks/test"): (h_hooks_test, "向某个回调发一条测试事件，返回对方的状态码", [("id", "string", True, "hook id")]),
}
PUBLIC = {h_health, h_openapi}


def openapi():
    def schema(t):
        return {"type": "array", "items": {"type": "string"}} if t == "array" else {"type": t}

    paths = {}
    for (method, path), (fn, summary, params) in ROUTES.items():
        op = {"operationId": fn.__name__[2:], "summary": summary,
              "responses": {"200": {"description": "JSON"}}}
        if fn not in PUBLIC:
            op["security"] = [{"bearer": []}]
        if params and method == "GET":
            op["parameters"] = [{"name": n, "in": "query", "required": r, "description": d, "schema": schema(t)}
                                for n, t, r, d in params]
        elif params:
            body = {"type": "object",
                    "properties": {n: dict(schema(t), description=d) for n, t, r, d in params}}
            required = [n for n, t, r, d in params if r]
            if required:
                body["required"] = required
            op["requestBody"] = {"required": bool(required),
                                 "content": {"application/json": {"schema": body}}}
        paths.setdefault(path, {})[method.lower()] = op
    host = config.get("host") or "127.0.0.1"
    return {
        "openapi": "3.1.0",
        "info": {"title": "wechat-cli API", "version": "1.0",
                 "description": "只读查询微信聊天记录、维护消息留存和链接知识本。不发送、回复、修改或删除消息。"},
        "servers": [{"url": "http://%s:%s" % (host, config.get("port") or DEFAULT_PORT)}],
        "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
        "paths": paths,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "wechat-cli-api"

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        url = urlsplit(self.path)
        try:
            route = ROUTES.get((method, url.path))
            if route is None:
                raise ApiError(404, "没有这个接口，见 /openapi.json")
            fn = route[0]
            if fn not in PUBLIC and not self.authorized():
                raise ApiError(401, "缺少或错误的 Authorization: Bearer <api.key>")
            self.reply(200, fn(self.read_args(method, url)))
        except ApiError as e:
            self.reply(e.status, {"error": str(e)})
        except Exception as e:
            log("内部错误：%s" % type(e).__name__)
            self.reply(500, {"error": "内部错误：%s" % type(e).__name__})

    def authorized(self):
        auth = self.headers.get("Authorization") or ""
        return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip().encode(), api_key.encode())

    def read_args(self, method, url):
        if method == "GET":
            return parse_qs(url.query)
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ApiError(413, "请求体太大")
        try:
            args = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ApiError(400, "请求体要是 JSON")
        if not isinstance(args, dict):
            raise ApiError(400, "请求体要是 JSON 对象")
        return args

    def reply(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, code="-", size="-"):
        log("%s %s %s" % (self.command, urlsplit(self.path).path, code))

    def log_message(self, format, *args):
        pass  # 默认日志会带上查询参数，里面可能有会话名


def main():
    global config, api_key, wechat_cli
    os.chmod(HERE, 0o700)
    config = load_config()
    api_key = load_or_create_key()
    wechat_cli = (config.get("wechat_cli") or shutil.which("wechat-cli")
                  or os.path.expanduser("~/.local/bin/wechat-cli"))
    host = config.get("host") or "127.0.0.1"
    port = int(config.get("port") or DEFAULT_PORT)
    watcher = load_watcher()
    msg_dir = watcher.discover_message_dir(config.get("message_dir") or "")
    if not watcher.fingerprint(msg_dir):
        raise SystemExit("在 %s 里找不到 message_0.db，请检查 config.json 的 message_dir" % msg_dir)
    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=watch, args=(watcher, msg_dir), daemon=True).start()
    log("API 开始监听 %s:%d，监视消息库" % (host, port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("API 停止")


if __name__ == "__main__":
    main()
