"""发送目的地：通用 webhook（带 HMAC 签名）、前哨网关（文章链接批量上传）、WeImporter（推到收端）、拉取口（对方带令牌来取）。

目的地连同 webhook 签名密钥存在 config 同级的 destinations.json（权限 600），仅本机自用。
前哨网关口令沿用 wechat_cli 的 keychain 存储，WeImporter 令牌同样进钥匙串（每个目的地一项），都不落盘；拉取令牌只存 sha256。
令牌错了在原目的地上 update_token / rotate_token，不用删了重加（删目的地会丢掉它的整条发件流）。
push 把一批发出去：成功返回回执，失败抛 PushError，由 permanent 说明是「搁置」还是「稍后重试」，dest_wide 说明错在目的地
（令牌、地址、证书：发送线程挂起整个目的地）还是只在这一批。一次推送连同读回执最多 PUSH_SEC 秒，回执最多读 1 MB。
"""
from __future__ import annotations

import copy
from functools import partial
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
from threading import Event, Lock, Timer
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener

import weexporter_cli as gateway
from wechat_outbox import RETRY_AFTER_MAX
import wechat_records

CONTENT_MODES = ("records", "links")  # records：结构化 JSON（wechat-message/1），给 webhook / WeImporter / 拉取口；links：公众号文章链接
TYPES = ("webhook", "qianshao", "weimporter", "pull")
WEIMPORTER_PATH = "/v1/records/batches"
WEIMPORTER_KEYCHAIN = "weexporter.weimporter"
NAME_RE = re.compile(r"^.{1,60}$")
RETRY_AFTER_RE = re.compile(r"[0-9]+")  # Retry-After 只认整数秒，日期形式当没给
MAX_RECEIPT = 1_000_000  # 回执最多读这么多，再大的不是正常回执（当没有回执）
PUSH_SEC = 60  # 一次推送从开始连到读完回执最多多久：对方慢慢滴回执、滴响应头也拖不过它
CONNECT_SEC = 30  # 连接、单次读写最多等多久
PLAIN_HOSTS = ("127.0.0.1", "localhost", "::1")  # WeImporter 可以用明文 http 的地址：本机
TAILSCALE = ipaddress.ip_network("100.64.0.0/10")  # 和 Tailscale 的地址（链路本身加密）
TEST_URL = "https://mp.weixin.qq.com/s/TESTtest123"  # 「发测试」用的文章链接
TEST_SOURCE = "wechat-test"  # 「发测试」的信封来源：不混进真实来源的记录


def now() -> str:
    """添加时间、「发测试」的时间（给人看的）：台北时间。"""
    return wechat_records.taipei_now_str()


class DestinationError(Exception):
    """面向用户的目的地配置/投递错误。"""


class PushError(Exception):
    """推一批失败。permanent=True：重试也没用，搁置；False：稍后重试，retry_after 是对方要求等的秒数（没给为 None）。
    reason 是给人看的中文原因，不带令牌、命令输出和对方返回的正文。"""

    def __init__(self, reason: str, permanent: bool, retry_after: float | None = None, dest_wide: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.permanent = permanent
        self.retry_after = retry_after
        self.dest_wide = dest_wide  # 错在目的地（令牌、地址、证书……），换哪一批发都一样：发送线程挂起整个目的地


class DestinationStore:
    """destinations.json 的读写 + 推送（push）。线程安全。监控、手动发送都经发件流（wechat_outbox）由发送线程调 push。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = Lock()
        self.status = {}  # id -> 最近一次「发测试」的结果 {time, ok, detail}
        self._cache: tuple[tuple[int, int, int], list] | None = None

    # ---- 存储 ----
    def _load(self) -> list:
        try:
            st = self.path.stat()
        except OSError:
            self._cache = None
            return []
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = self._cache
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
        rows = data if isinstance(data, list) else []
        self._cache = (sig, copy.deepcopy(rows))
        return rows

    def _save(self, rows: list) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        try:
            st = self.path.stat()
            self._cache = ((st.st_mtime_ns, st.st_size, st.st_ino), copy.deepcopy(rows))
        except OSError:
            self._cache = None

    def public(self) -> list:
        """给 UI 的列表：不含 secret。"""
        out = []
        for d in self._load():
            out.append({
                "id": d["id"], "name": d["name"], "type": d["type"],
                "url": d.get("url") or d.get("gateway", ""), "content": d["content"],
                "created": d.get("created"), "last": self.status.get(d["id"]),
            })
        return out

    def add(self, data: dict) -> dict:
        name = (data.get("name") or "").strip()
        kind = data.get("type")
        content = data.get("content")
        if not NAME_RE.match(name):
            raise DestinationError("请填写目的地名称（1–60 字）")
        if kind not in TYPES:
            raise DestinationError("目的地类型无效")
        if kind in ("weimporter", "pull"):  # 这两种只收发结构化记录，内容模式固定
            content = "records"
        elif content not in CONTENT_MODES:
            raise DestinationError("内容模式无效")
        with self.lock:
            rows = self._load()
            dest = {"id": secrets.token_hex(4), "name": name, "type": kind,
                    "content": content, "created": now()}
            reveal = {}
            if kind == "webhook":
                url = (data.get("url") or "").strip()
                if not re.match(r"^https?://", url):
                    raise DestinationError("webhook 地址要以 http:// 或 https:// 开头")
                dest["url"] = url
                dest["bearer"] = (data.get("bearer") or "").strip()
                dest["secret"] = secrets.token_urlsafe(24)
                reveal = {"secret": dest["secret"], "note": "signing secret 只显示这一次，用于校验 X-Wechat-Signature"}
            elif kind == "weimporter":  # 令牌进 keychain，不落盘
                url = _base_url((data.get("url") or "").strip())
                token = (data.get("token") or "").strip()
                if not gateway.TOKEN.fullmatch(token):
                    raise DestinationError("令牌要至少 32 位，只含字母、数字、下划线和短横线")
                try:
                    _weimporter_token(url + "\n" + dest["id"], token)
                except (subprocess.SubprocessError, OSError, ValueError):
                    raise DestinationError("令牌没能存进钥匙串，请重试")
                dest["url"] = url
            elif kind == "pull":  # 令牌只显示这一次，只存 sha256
                token = secrets.token_urlsafe(32)
                dest["token_sha256"] = hashlib.sha256(token.encode()).hexdigest()
                reveal = {"token": token, "note": "拉取令牌只显示这一次"}
            else:  # qianshao：只能发链接，口令进 keychain
                gw = gateway.gateway_origin((data.get("gateway") or data.get("url") or "").strip())
                if content != "links":  # 前哨只收文章链接
                    raise DestinationError("前哨网关只支持发送文章链接")
                password = (data.get("password") or "").strip()
                try:
                    if password:
                        gateway.keychain_token(gw, password)
                    else:
                        gateway.upload_token(gw)  # 确认 keychain 里已有
                except subprocess.SubprocessError:  # 钥匙串里没有、或存不进去：说清楚，不报成笼统的服务意外
                    raise DestinationError("钥匙串里没有这个网关的上传口令，请填上口令再添加" if not password
                                           else "上传口令没能存进钥匙串，请重试")
                dest["gateway"] = gw
            rows.append(dest)
            self._save(rows)
        return {"id": dest["id"], **reveal}

    def delete(self, dest_id: str) -> dict:
        with self.lock:
            rows = self._load()
            left = [d for d in rows if d["id"] != dest_id]
            if len(left) == len(rows):
                raise DestinationError("没有这个目的地")
            self._save(left)
        self.status.pop(dest_id, None)
        return {"deleted": dest_id}

    def get(self, dest_id: str) -> dict:
        for d in self._load():
            if d["id"] == dest_id:
                return d
        raise DestinationError("没有这个目的地")

    def update_token(self, dest_id: str, token: str) -> None:
        """换发送用的令牌，目的地 id 不变（发件流里排队、搁置的批次都还在，换好后「全部重试」）。
        WeImporter：存进钥匙串里这个目的地自己的一项；前哨：存进前哨的钥匙串项（wechat_cli 的存法，同一个网关共用一个口令）；
        webhook：换对方令牌（Authorization: Bearer），给空就是不带。拉取口的令牌是这边生成的，用 rotate_token。"""
        if not isinstance(token, str):
            raise DestinationError("请填写令牌")
        token = token.strip()
        with self.lock:
            rows = self._load()
            d = next((x for x in rows if x["id"] == dest_id), None)
            if d is None:
                raise DestinationError("没有这个目的地")
            if d["type"] == "pull":
                raise DestinationError("拉取口的令牌是这边生成的，用「换一个令牌」")
            if d["type"] == "webhook":
                if re.search(r"[\x00-\x1f\x7f]", token):
                    raise DestinationError("对方令牌里不能有换行之类的控制字符")
                d["bearer"] = token
                self._save(rows)
                return
            if not gateway.TOKEN.fullmatch(token):
                raise DestinationError("令牌要至少 32 位，只含字母、数字、下划线和短横线")
            try:
                if d["type"] == "weimporter":
                    _weimporter_token(d["url"] + "\n" + d["id"], token)
                else:
                    gateway.keychain_token(d["gateway"], token)
            except (subprocess.SubprocessError, OSError, ValueError):
                raise DestinationError("令牌没能存进钥匙串，请重试") from None

    def rotate_token(self, dest_id: str) -> str:
        """拉取口换一个令牌：生成新的、只存 sha256，返回新令牌（只给这一次）；旧令牌立刻不好使。id 和发件流不变。"""
        with self.lock:
            rows = self._load()
            d = next((x for x in rows if x["id"] == dest_id), None)
            if d is None:
                raise DestinationError("没有这个目的地")
            if d["type"] != "pull":
                raise DestinationError("只有拉取口的令牌能换新的；别的目的地用「更新令牌」")
            token = secrets.token_urlsafe(32)
            d["token_sha256"] = hashlib.sha256(token.encode()).hexdigest()
            self._save(rows)
        return token

    def by_token(self, token: str) -> dict | None:
        """拉取口用：令牌对得上哪个「拉取口」类目的地就返回它，对不上返回 None。只比 sha256，只看 pull 类。"""
        if not isinstance(token, str) or not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for d in self._load():  # 不提前返回：每个都比一遍
            if d.get("type") == "pull" and hmac.compare_digest(str(d.get("token_sha256", "")).encode(), digest.encode()):
                found = found or d
        return found

    # ---- 推送：发一批，成功返回回执，失败抛 PushError ----
    def push(self, dest: dict, body: dict) -> dict:
        """把一批（记录信封或 {batch_id, urls}）发给 dest，返回对方的回执（没有 JSON 回执返回 {}）。

        2xx 算发出，但回执里有 batch_id / total 的必须对得上这一批，对不上按失败（可重试）；
        其余按 PushError 分类：permanent 搁置、否则稍后重试。"""
        kind = dest.get("type")
        if kind not in ("webhook", "qianshao", "weimporter"):
            raise PushError("这类目的地不接受推送", permanent=True, dest_wide=True)
        count = len(body["records"]) if "records" in body else len(body.get("urls", []))
        try:
            if kind == "webhook":
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                receipt = _post(dest["url"], data, _webhook_headers(dest, data))
            elif kind == "weimporter":
                try:  # 以前存下的明文 http 局域网地址也拦住：令牌不出门
                    base = _base_url(dest["url"])
                except DestinationError as e:
                    raise PushError(str(e), permanent=True, dest_wide=True) from None
                token = _push_token(lambda: _weimporter_read(base, dest["id"]))
                receipt = _post(base + WEIMPORTER_PATH, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                                {"Authorization": "Bearer " + token})
            else:
                receipt = self._push_qianshao(dest, body)
        except PushError:
            raise
        except (HTTPError, URLError, OSError, http.client.HTTPException) as e:
            raise _push_error(e) from None
        except ValueError:  # 地址或令牌里有发不出去的字符（非 latin-1、换行等）：配置问题，重试也没用
            raise PushError("目的地的地址或令牌格式不对", permanent=True, dest_wide=True) from None
        if not isinstance(receipt, dict):
            receipt = {}
        total = receipt.get("total")
        if ("batch_id" in receipt and receipt["batch_id"] != body.get("batch_id")) \
                or ("total" in receipt and (type(total) is not int or total != count)):
            raise PushError("回执对不上", permanent=False)
        return receipt

    def _push_qianshao(self, dest: dict, body: dict) -> dict:
        """前哨链接网关：正文的写法照 wechat_cli.request（紧凑、ASCII），但走 _post（总时限、回执最多 1 MB），不走它不设上限的 json.load。"""
        try:
            gw = gateway.gateway_origin(dest["gateway"])
        except ValueError:
            raise PushError("前哨网关地址无效", permanent=True, dest_wide=True) from None
        token = _push_token(lambda: gateway.upload_token(gw))
        return _post(gw + gateway.BATCHES, json.dumps(body, separators=(",", ":")).encode(), {"Authorization": "Bearer " + token})

    # ---- 发测试：一批测试数据直接 push（不进发件流），结果记成这个目的地的「最近一次」 ----
    def test(self, dest_id: str) -> dict:
        """发一批测试数据，返回 {id, name, time, ok, detail}；发不出去 ok=False 带原因，不抛。拉取口是对方来取，没有可推的地址。
        记录批每次用不同的记录 id（收端按 batch_id 幂等：同号不同内容会回 409），来源记成 wechat-test、kind 是 test
        （接收端认得出，验完鉴权和格式就该丢掉，不落库），不混进真实来源。"""
        dest = self.get(dest_id)
        if dest["type"] == "pull":
            return {"id": dest["id"], "name": dest["name"], "time": now(), "ok": False,
                    "detail": "拉取口是接收端带拉取令牌来取，没有可以推的地址；在接收端取一次试试"}
        if dest["type"] == "qianshao" or dest.get("content") == "links":
            body = {"batch_id": hashlib.sha256(json.dumps([TEST_URL], separators=(",", ":")).encode()).hexdigest(), "urls": [TEST_URL]}
        else:
            stamp = int(time.time())
            record = {"schema": wechat_records.SCHEMA, "id": "test:" + secrets.token_hex(6), "server_id": "",
                      "chat": {"id": "test", "name": "测试会话", "kind": "private"}, "sender": {"id": "test", "name": "测试"},
                      "time": wechat_records.taipei_iso(stamp), "timestamp": stamp, "type": "text", "text": "这是一条测试消息 " + TEST_URL,
                      "links": [{"url": TEST_URL, "kind": "article", "from": "text"}], "wechat_type": 1, "wechat_subtype": 0}
            spec = {"schema": wechat_records.SCHEMA, "source_id": TEST_SOURCE, "ids": [record["id"]]}
            body = {"batch_id": hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
                    "seq": 0, "schema": wechat_records.SCHEMA, "source_id": TEST_SOURCE, "kind": "test",
                    "group": {"id": "test", "name": "测试"}, "records": [record]}
        try:
            receipt = self.push(dest, body)
            result = {"time": now(), "ok": True,
                      "detail": "测试批次已发出" + ("，回执 " + receipt["batch_id"][:12] if isinstance(receipt.get("batch_id"), str) else "")}
        except PushError as e:
            result = {"time": now(), "ok": False, "detail": e.reason}
        self.status[dest["id"]] = result
        return {"id": dest["id"], "name": dest["name"], **result}


def _base_url(value: str) -> str:
    """WeImporter 的基地址：https://主机[:端口][/前缀]，去掉末尾 /；不收账号、参数、锚点。
    明文 http:// 只给本机（127.0.0.1、localhost、::1）和 Tailscale（100.64.0.0/10）：别的地址走明文，同一网络里的人
    能看到令牌和全部记录，冒充的接收端还能回 202 让批次被当成已发（悄悄丢了）。"""
    base = value.rstrip("/")
    try:
        parts = urlsplit(base)
        ok = (re.match(r"^https?://", base) and parts.hostname and not parts.username and not parts.password
              and not parts.query and not parts.fragment and not re.search(r"[\s\x00-\x1f\x7f]", base))
        parts.port  # 端口写坏了（不是数字、超出范围）抛 ValueError
    except ValueError:
        ok = False
    if not ok:
        raise DestinationError("WeImporter 地址要以 https:// 开头，只写到主机（可带路径前缀）")
    if parts.scheme == "http" and not _plain_ok(parts.hostname):
        raise DestinationError("WeImporter 要用 https://：明文 http:// 会让同一网络里的人看到令牌和全部记录；"
                               "只有本机（127.0.0.1、localhost）和 Tailscale（100.64.x.x–100.127.x.x）的地址可以用 http://")
    return base


def _plain_ok(host: str) -> bool:
    """这个主机能不能走明文 http：本机，或 Tailscale 的 100.64.0.0/10。"""
    if host in PLAIN_HOSTS:
        return True
    try:
        return ipaddress.IPv4Address(host) in TAILSCALE
    except ValueError:
        return False


def _weimporter_read(base: str, dest_id: str) -> str:
    """读这个 WeImporter 目的地的令牌。它自己的一项（基地址 + 目的地 id）里没有，就读一次旧版只按基地址存的，
    读到了搬进它自己的一项（搬不进去不要紧，这次照用，下次再搬）。旧的那项不删：同一个地址的别的目的地可能还没搬。"""
    key = base + "\n" + dest_id
    try:
        return _weimporter_token(key)
    except (subprocess.SubprocessError, OSError, ValueError) as first:
        try:
            token = _weimporter_token(base)
        except (subprocess.SubprocessError, OSError, ValueError):
            raise first from None
    try:
        _weimporter_token(key, token)
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    return token


def _weimporter_token(key: str, token: str | None = None) -> str:
    """WeImporter 令牌的钥匙串存取，写法照 wechat_cli.keychain_token：令牌走 stdin，不进 argv。
    account = sha256(key)；key 是「基地址 + 换行 + 目的地 id」（同一个地址的两个目的地各存各的），旧版只用基地址。"""
    account = hashlib.sha256(key.encode()).hexdigest()
    security = "/usr/bin/security"
    fields = ["-s", WEIMPORTER_KEYCHAIN, "-a", account]
    if token is not None:
        if not gateway.TOKEN.fullmatch(token):
            raise ValueError("令牌格式不对")
        command = f"add-generic-password -U {' '.join(fields)} -w {token}\n"
        subprocess.run([security, "-i"], input=command, text=True, capture_output=True, check=True)
    result = subprocess.run([security, "find-generic-password", *fields, "-w"], capture_output=True, text=True, check=True).stdout.strip()
    if not gateway.TOKEN.fullmatch(result) or (token is not None and token != result):
        raise ValueError("钥匙串里的令牌读不出来")
    return result


def _push_token(read) -> str:
    """读发送令牌；读不到（钥匙串没有、命令失败、格式不对）就搁置并挂起目的地，原因里不带命令输出。"""
    try:
        return read()
    except (subprocess.SubprocessError, OSError, ValueError):
        raise PushError("读不到令牌（钥匙串里没有或读取失败），到目的地里点「更新令牌」重新填", permanent=True, dest_wide=True) from None


def _webhook_headers(dest: dict, data: bytes) -> dict:
    # 签名对的是实际发出去的字节
    headers = {"X-Wechat-Signature": "sha256=" + hmac.new(dest["secret"].encode(), data, hashlib.sha256).hexdigest()}
    if dest.get("bearer"):
        headers["Authorization"] = "Bearer " + dest["bearer"]
    return headers


class _PlainConn(http.client.HTTPConnection):
    """连上之后把 socket 记进 socks：到总时限时 _post 要 shutdown 它。"""

    def __init__(self, *args, socks: list, **kw):
        super().__init__(*args, **kw)
        self._socks = socks

    def connect(self):
        super().connect()
        self._socks.append(self.sock)


class _TlsConn(http.client.HTTPSConnection):
    def __init__(self, *args, socks: list, **kw):
        super().__init__(*args, **kw)
        self._socks = socks

    def connect(self):
        super().connect()
        self._socks.append(self.sock)


class _PlainHandler(HTTPHandler):
    def __init__(self, socks: list):
        super().__init__()
        self._socks = socks

    def http_open(self, req):
        return self.do_open(partial(_PlainConn, socks=self._socks), req)


class _TlsHandler(HTTPSHandler):
    def __init__(self, socks: list):
        super().__init__()
        self._socks = socks

    def https_open(self, req):
        return self.do_open(partial(_TlsConn, socks=self._socks), req, context=self._context)


def _post(url: str, data: bytes, headers: dict) -> dict:
    """POST JSON，不跟随重定向（跟随会把 POST 悄悄改成 GET，批次没送到却显示成功）；返回 JSON 回执，不是 JSON 对象、超过 1 MB 都返回 {}。
    整个请求（连上、发出、读响应头和回执）最多 PUSH_SEC 秒：socket 的超时只管单次读，对方每次滴几个字节就能一直拖着；
    到点把连接 shutdown，卡在读上的立刻返回，按「对方回得太慢」稍后重试。"""
    req = Request(url, data=data, method="POST", headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "WeExporter", **headers})
    socks, fired = [], Event()

    def cut():
        fired.set()
        for sock in list(socks):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:  # 已经关了
                pass

    timer = Timer(PUSH_SEC, cut)
    timer.daemon = True
    timer.start()
    try:
        with build_opener(gateway.NoRedirect, _PlainHandler(socks), _TlsHandler(socks)).open(req, timeout=min(CONNECT_SEC, PUSH_SEC)) as resp:
            raw = resp.read(MAX_RECEIPT)
    except HTTPError as e:  # 已经拿到了状态码：照状态码处理
        e.close()
        raise
    except Exception:
        if fired.is_set():
            raise PushError("对方回得太慢（超过 %d 秒）" % PUSH_SEC, permanent=False) from None
        raise
    finally:
        timer.cancel()
    if fired.is_set():  # 读到一半被断开（没写 Content-Length 的回应不会报错，只是读短了）
        raise PushError("对方回得太慢（超过 %d 秒）" % PUSH_SEC, permanent=False)
    try:
        receipt = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}
    return receipt if isinstance(receipt, dict) else {}


def _retry_after(error: HTTPError) -> float | None:
    """Retry-After 的秒数，最多 RETRY_AFTER_MAX（3600）；不是整数秒（日期形式、乱写）当没给。"""
    value = (error.headers.get("Retry-After") if error.headers is not None else None) or ""
    value = value.strip()
    if not RETRY_AFTER_RE.fullmatch(value):
        return None
    value = value.lstrip("0") or "0"
    return float(RETRY_AFTER_MAX if len(value) > 6 else min(int(value), RETRY_AFTER_MAX))


def _push_error(error: Exception) -> PushError:
    """把 HTTP 状态 / 网络错误归成 PushError：搁置还是稍后重试。原因不带对方返回的正文。"""
    if isinstance(error, HTTPError):
        code = error.code
        if code in (401, 403):
            return PushError("令牌不对", permanent=True, dest_wide=True)
        if code == 429:
            return PushError("对方限流（HTTP 429）", permanent=False, retry_after=_retry_after(error))
        if code in (400, 409, 413, 422):  # 只是这一批不收：搁置这一批，后面的照发
            return PushError("对方不收这批（HTTP %d）" % code, permanent=True)
        if code >= 500 or code in (408, 425):
            return PushError("对方出错（HTTP %d）" % code, permanent=False)
        return PushError("HTTP %d" % code, permanent=True, dest_wide=True)  # 其余 4xx（404 地址不对……）、没跟随的 3xx：换哪一批都一样
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):  # 证书不对不会自己好，重试 24 小时没用
        return PushError("证书不对（对方的 HTTPS 证书验证不过，检查地址）", permanent=True, dest_wide=True)
    if isinstance(error, TimeoutError) or (isinstance(error, URLError) and isinstance(error.reason, TimeoutError)):
        return PushError("连接超时", permanent=False)
    return PushError("连接失败", permanent=False)
