"""目的地单测：weimporter / pull 的添加、拉取令牌只存哈希、by_token，以及 push 一批的结果分类
（成功 / 重试 / 搁置）。接收端是本进程里的真 HTTP 处理器（BaseHTTPRequestHandler），经 socketpair 接上 http.client——
和 test_console 一样不走回环 TCP（沙箱里连不上）；钥匙串用假的 subprocess.run 顶替，不碰真钥匙串。

用法：.venv/bin/python tests/test_destinations.py
"""
import hashlib, hmac, http.client, json, os, socket, ssl, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ["HOME"] = str(HOME)
os.environ["XDG_CONFIG_HOME"] = str(HOME / "config")
for k in [k for k in os.environ if k.lower().endswith("_proxy")]:  # 本机代理设置不该影响这里
    del os.environ[k]
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

import wechat_destinations as dest

# ---------- 假钥匙串：解析 `security -i` 的 stdin，按 find-generic-password 读回；记下每次的 argv ----------
KEYCHAIN = {}  # (service, account) -> 令牌
RUNS = []


def fake_run(argv, input=None, text=None, capture_output=None, check=None, **kw):
    RUNS.append({"argv": list(argv), "input": input})
    if argv[:2] == ["/usr/bin/security", "-i"]:
        parts = input.split()
        assert parts[0] == "add-generic-password", parts
        KEYCHAIN[(parts[parts.index("-s") + 1], parts[parts.index("-a") + 1])] = parts[parts.index("-w") + 1]
        return subprocess.CompletedProcess(argv, 0, "", "")
    if argv[:2] == ["/usr/bin/security", "find-generic-password"]:
        key = (argv[argv.index("-s") + 1], argv[argv.index("-a") + 1])
        if key not in KEYCHAIN:
            raise subprocess.CalledProcessError(44, argv, output="", stderr="SECRET-keychain-output")
        return subprocess.CompletedProcess(argv, 0, KEYCHAIN[key] + "\n", "")
    raise AssertionError("不该跑的命令：%r" % (argv,))


subprocess.run = fake_run

# ---------- 本进程里的接收端：REPLY 决定回什么，SEEN 记下收到的请求 ----------
REPLY = {"status": 200, "headers": {}, "body": b"{}", "hangup": False, "raw": None}
SEEN = []


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        SEEN.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        if REPLY["hangup"]:  # 收了请求不回应，直接断开
            self.close_connection = True
            return
        if REPLY["raw"]:  # 自己写回应（慢慢滴的那种）
            REPLY["raw"](self.wfile)
            return
        out = REPLY["body"](body) if callable(REPLY["body"]) else REPLY["body"]
        self.send_response(REPLY["status"])
        for k, v in REPLY["headers"].items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def serve(sock):
    try:
        Receiver(sock, ("test", 0), None)
    except OSError:  # 客户端读完状态行就关了（错误回应不读正文），回应写到一半断开：正常，不用报
        pass
    finally:
        sock.close()


LIVE_PORT, DEAD_PORT, CERT_PORT = 18081, 18082, 18083
ORIGIN = "http://127.0.0.1:%d" % LIVE_PORT
DEAD = "http://127.0.0.1:%d" % DEAD_PORT


def fake_connect(self):
    """http.client 连 127.0.0.1:18081 就接到上面的 Receiver（socketpair），别的端口一律「连接被拒」。"""
    if (self.host, self.port) == ("127.0.0.1", CERT_PORT):  # 证书验不过（真的 HTTPS 里是 urllib 包成 URLError 抛出来）
        raise ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    if (self.host, self.port) != ("127.0.0.1", LIVE_PORT):
        raise ConnectionRefusedError(61, "Connection refused")
    a, b = socket.socketpair()
    threading.Thread(target=serve, args=(b,), daemon=True).start()
    a.settimeout(10)  # 万一哪里写错了，别让测试挂住
    self.sock = a


http.client.HTTPConnection.connect = fake_connect


def reply(status=200, headers=None, body=b"{}", hangup=False, raw=None):
    REPLY.update(status=status, headers=headers or {}, body=body, hangup=hangup, raw=raw)
    SEEN.clear()


def push_err(d, body):
    """push 失败时返回那个 PushError；没失败返回 None。"""
    try:
        store.push(d, body)
    except dest.PushError as e:
        return e
    return None


RECORDS = {"batch_id": "a" * 64, "seq": 7, "schema": "wechat-message/1", "source_id": "wechat-1a2b3c4d5e6f", "kind": "live",
           "group": {"id": "g1", "name": "情报"}, "records": [{"id": "r@chatroom:1", "text": "你好"}, {"id": "r@chatroom:2", "text": "世界"}]}
LINKS = {"batch_id": "c" * 64, "urls": ["https://mp.weixin.qq.com/s/aaa", "https://mp.weixin.qq.com/s/bbb", "https://mp.weixin.qq.com/s/ccc"]}

# ---------- 常量和 PushError ----------
check("TYPES / 路径 / 钥匙串 service 照抄", dest.TYPES == ("webhook", "qianshao", "weimporter", "pull")
      and dest.WEIMPORTER_PATH == "/v1/records/batches" and dest.WEIMPORTER_KEYCHAIN == "weexporter.weimporter",
      (dest.TYPES, dest.WEIMPORTER_PATH, dest.WEIMPORTER_KEYCHAIN))
e = dest.PushError("原因", True)
check("PushError：reason / permanent / retry_after（默认 None）/ dest_wide（默认 False），str 就是原因",
      (e.reason, e.permanent, e.retry_after, e.dest_wide, str(e)) == ("原因", True, None, False, "原因") and isinstance(e, Exception), vars(e))
check("PushError：dest_wide 可以给（目的地级的错：令牌、地址、证书）", dest.PushError("令牌不对", True, dest_wide=True).dest_wide is True)
e = dest.PushError("等等", False, 90.0)
check("PushError：带 retry_after", (e.reason, e.permanent, e.retry_after) == ("等等", False, 90.0), vars(e))

# ---------- add：weimporter ----------
store = dest.DestinationStore(tmpdir() / "destinations.json")
WI_TOKEN = "Wi" + "x" * 40
r = store.add({"name": "收端", "type": "weimporter", "url": ORIGIN + "/", "token": WI_TOKEN})
WI = r["id"]
d = store.get(WI)
check("weimporter：地址去掉末尾 /，content 固定 records", d["type"] == "weimporter" and d["url"] == ORIGIN and d["content"] == "records", d)
check("weimporter：返回只有 id，没有令牌", set(r) == {"id"} and WI_TOKEN not in json.dumps(r), r)
account = hashlib.sha256((ORIGIN + "\n" + WI).encode()).hexdigest()
check("weimporter：令牌进钥匙串（service weexporter.weimporter，account = sha256(地址 + 换行 + 目的地 id)：同一个地址的两个目的地各存各的）",
      KEYCHAIN == {("weexporter.weimporter", account): WI_TOKEN}, KEYCHAIN)
check("weimporter：令牌走 stdin，不进任何命令的 argv", RUNS and all(WI_TOKEN not in " ".join(x["argv"]) for x in RUNS)
      and any(WI_TOKEN in (x["input"] or "") for x in RUNS), RUNS)
check("weimporter：destinations.json 里没有令牌明文", WI_TOKEN not in store.path.read_text(encoding="utf-8"), None)
check("weimporter：public 带地址、没有令牌", next(x for x in store.public() if x["id"] == WI)["url"] == ORIGIN
      and WI_TOKEN not in json.dumps(store.public()), store.public())
check("weimporter：传了 content=links 也还是 records（固定）",
      store.get(store.add({"name": "收端2", "type": "weimporter", "url": "https://wi.example.org/base//", "token": WI_TOKEN, "content": "links"})["id"])["content"] == "records", None)
check("weimporter：地址可带路径前缀，去掉末尾 /", store.public()[-1]["url"] == "https://wi.example.org/base", store.public()[-1])
bad = lambda **kw: raises(lambda: store.add({"name": "x", "type": "weimporter", "url": ORIGIN, "token": WI_TOKEN, **kw}), dest.DestinationError)
check("weimporter：地址要 https://（http 只给本机），带账号 / 参数 / 锚点的不收", bad(url="ftp://x.example") and bad(url="wi.example.org") and bad(url="")
      and bad(url="https://u:p@x.example") and bad(url="https://x.example?a=1") and bad(url="https://x.example#f") and bad(url="https:///x"), None)
check("weimporter：令牌要至少 32 个 URL 安全字符", bad(token="short") and bad(token="") and bad(token="a b" * 20) and bad(token="令牌" * 20)
      and raises(lambda: store.add({"name": "x", "type": "weimporter", "url": ORIGIN}), dest.DestinationError), None)
check("目的地类型无效、名称为空仍然拒绝", raises(lambda: store.add({"name": "x", "type": "ftp", "content": "records"}), dest.DestinationError, "类型")
      and raises(lambda: store.add({"name": " ", "type": "pull"}), dest.DestinationError, "名称"), None)
n_before = len(store.public())
KEYCHAIN.clear()
real_fake = subprocess.run


def boom(argv, **kw):
    raise subprocess.CalledProcessError(1, argv, stderr="SECRET-keychain-output")


subprocess.run = boom
msg = ""
try:
    store.add({"name": "存不进", "type": "weimporter", "url": ORIGIN, "token": WI_TOKEN})
except dest.DestinationError as ex:
    msg = str(ex)
finally:
    subprocess.run = real_fake
check("weimporter：钥匙串存不进去 → 中文提示、不带命令输出、不留半截目的地", "钥匙串" in msg and "SECRET" not in msg and len(store.public()) == n_before, msg)
KEYCHAIN[("weexporter.weimporter", account)] = WI_TOKEN  # 补回，后面的 push 要用

# ---------- add：pull（拉取口） ----------
pr = store.add({"name": "给服务器拉", "type": "pull"})
PULL_TOKEN = pr["token"]
check("pull：返回 id、token、note", set(pr) == {"id", "token", "note"} and pr["note"] == "拉取令牌只显示这一次", pr)
check("pull：令牌是 token_urlsafe(32)（43 个 URL 安全字符）", len(PULL_TOKEN) == 43 and set(PULL_TOKEN) <= set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"), PULL_TOKEN)
pd = store.get(pr["id"])
check("pull：content 固定 records，存的是 sha256，不带明文令牌", pd["type"] == "pull" and pd["content"] == "records"
      and pd["token_sha256"] == hashlib.sha256(PULL_TOKEN.encode()).hexdigest() and "token" not in pd, pd)
check("pull：destinations.json 里没有明文令牌（含权限 600）", PULL_TOKEN not in store.path.read_text(encoding="utf-8")
      and oct(store.path.stat().st_mode & 0o777) == "0o600", oct(store.path.stat().st_mode))
check("pull：public 里没有 token_sha256 / 令牌", "token_sha256" not in json.dumps(store.public()) and PULL_TOKEN not in json.dumps(store.public())
      and any(x["id"] == pr["id"] and x["type"] == "pull" for x in store.public()), store.public())
check("pull 的钥匙串不动（只有 weimporter 那条）", len(KEYCHAIN) == 1, KEYCHAIN)
check("pull：两次添加的令牌不一样", store.add({"name": "另一个", "type": "pull", "content": "links"})["token"] != PULL_TOKEN, None)
check("by_token：对的令牌找到那个目的地，错的 / 空的 / 不是字符串的找不到",
      store.by_token(PULL_TOKEN)["id"] == pr["id"] and store.by_token(PULL_TOKEN + "x") is None and store.by_token("") is None
      and store.by_token(None) is None and store.by_token(123) is None, None)
w = store.add({"name": "hook", "type": "webhook", "url": ORIGIN + "/hook", "content": "records", "bearer": "THEIR"})
check("by_token：只看 pull 类，别的类型的密钥 / 令牌不算", store.by_token(w["secret"]) is None and store.by_token("THEIR") is None
      and store.by_token(WI_TOKEN) is None, None)
rows = store._load()
rows.append({"id": "fake0001", "name": "冒充", "type": "webhook", "content": "records", "url": ORIGIN, "secret": "s", "bearer": "",
             "token_sha256": hashlib.sha256(b"imposter-token").hexdigest()})
store._save(rows)
check("by_token：非 pull 类的行里就算有 token_sha256 也不认", store.by_token("imposter-token") is None, None)
store.delete("fake0001")
check("get：没有这个目的地报错", raises(lambda: store.get("nope"), dest.DestinationError, "没有这个目的地"), None)
check("delete 之后 by_token 找不到", (lambda i: (store.delete(i), store.by_token(PULL_TOKEN))[1])(pr["id"]) is None, None)

# ---------- push：webhook ----------
WH = store.get(w["id"])
reply(200, body=b"")
check("webhook：没有回执内容返回 {}", store.push(WH, RECORDS) == {}, None)
got = SEEN[0]
check("webhook：POST 到填的完整地址，JSON，正文是原样的批", got["path"] == "/hook" and got["headers"]["content-type"] == "application/json"
      and json.loads(got["body"]) == RECORDS, got["path"])
check("webhook：签名头 = sha256= + HMAC(密钥, 发出去的原始字节)", got["headers"]["x-wechat-signature"]
      == "sha256=" + hmac.new(w["secret"].encode(), got["body"], hashlib.sha256).hexdigest(), got["headers"])
check("webhook：带 Bearer", got["headers"]["authorization"] == "Bearer THEIR", got["headers"])
w2 = store.add({"name": "无 bearer", "type": "webhook", "url": ORIGIN + "/h2", "content": "links"})
reply(200, body=b"not json")
check("webhook：回执不是 JSON 也算发出（{}），没配 Bearer 就不带这个头", store.push(store.get(w2["id"]), LINKS) == {}
      and "authorization" not in SEEN[0]["headers"], SEEN[0]["headers"])
reply(200, body=b'["a"]')
check("webhook：回执是 JSON 但不是对象 → {}", store.push(WH, RECORDS) == {}, None)
reply(202, body=json.dumps({"batch_id": RECORDS["batch_id"], "total": 2, "imported": 2, "status": "accepted"}).encode())
check("webhook：2xx 返回回执（202 也算）", store.push(WH, RECORDS) == {"batch_id": RECORDS["batch_id"], "total": 2, "imported": 2, "status": "accepted"}, None)
reply(200, body=json.dumps({"ok": True}).encode())
check("webhook：回执里没有 batch_id / total 就不查", store.push(WH, RECORDS) == {"ok": True}, None)

# ---------- push：weimporter ----------
WID = store.get(WI)
reply(200, body=lambda b: json.dumps({"batch_id": json.loads(b)["batch_id"], "total": len(json.loads(b)["records"]), "imported": 2, "status": "accepted"}).encode())
rc = store.push(WID, RECORDS)
got = SEEN[0]
check("weimporter：POST 到 <地址>/v1/records/batches，JSON，正文是原样的批", got["path"] == "/v1/records/batches"
      and got["headers"]["content-type"] == "application/json" and json.loads(got["body"]) == RECORDS, got["path"])
check("weimporter：Bearer 是钥匙串里的令牌", got["headers"]["authorization"] == "Bearer " + WI_TOKEN, got["headers"])
check("weimporter：不签名（不带 X-Wechat-Signature）", "x-wechat-signature" not in got["headers"], got["headers"])
check("weimporter：带 User-Agent（避免 Cloudflare 1010 拦截默认 Python-urllib）", got["headers"].get("user-agent") == "WeExporter", got["headers"])
check("weimporter：返回对方的回执", rc == {"batch_id": RECORDS["batch_id"], "total": 2, "imported": 2, "status": "accepted"}, rc)
base_dest = store.get(store.add({"name": "带前缀", "type": "weimporter", "url": ORIGIN + "/api/", "token": WI_TOKEN})["id"])
reply(200)
store.push(base_dest, RECORDS)
check("weimporter：地址带路径前缀就拼在前缀后面", SEEN[0]["path"] == "/api/v1/records/batches", SEEN[0]["path"])

# 回执对不上
for label, body, d0, bad_receipt in [
        ("batch_id 不一样", RECORDS, WID, {"batch_id": "f" * 64}),
        ("total 不是这批条数（多）", RECORDS, WID, {"batch_id": RECORDS["batch_id"], "total": 3}),
        ("total 不是这批条数（少）", RECORDS, WID, {"total": 1}),
        ("total 不是整数", RECORDS, WID, {"total": "2"}),
        ("batch_id 是 null", RECORDS, WID, {"batch_id": None}),
        ("webhook 链接批 total 对不上 urls 条数", LINKS, WH, {"total": 2})]:
    reply(200, body=json.dumps(bad_receipt).encode())
    err = push_err(d0, body)
    check("回执对不上：" + label + " → PushError(回执对不上, 可重试)", err is not None and err.reason == "回执对不上" and err.permanent is False
          and err.retry_after is None, err and vars(err))
reply(200, body=json.dumps({"batch_id": LINKS["batch_id"], "total": 3}).encode())
check("回执对得上：链接批的条数是 len(urls)", store.push(WH, LINKS) == {"batch_id": LINKS["batch_id"], "total": 3}, None)

# 钥匙串里读不到令牌
KEYCHAIN.clear()
reply(200)
err = push_err(WID, RECORDS)
check("钥匙串读不到令牌 → 搁置并挂起目的地，原因「读不到令牌…」提示「更新令牌」（不是删掉重加），不带命令输出，也没发出去",
      err is not None and err.permanent is True and err.dest_wide is True and err.reason.startswith("读不到令牌") and "更新令牌" in err.reason
      and "删" not in err.reason and "SECRET" not in err.reason and SEEN == [], err and vars(err))
KEYCHAIN[("weexporter.weimporter", account)] = "bad token with spaces"
err = push_err(WID, RECORDS)
check("钥匙串里的令牌格式不对也一样搁置", err is not None and err.permanent is True and err.reason.startswith("读不到令牌") and "bad token" not in err.reason and SEEN == [], err and vars(err))
KEYCHAIN[("weexporter.weimporter", account)] = WI_TOKEN

# ---------- push：结果分类（webhook / weimporter / qianshao 都一样） ----------
dest.gateway.upload_token = lambda gw: "Q" * 40
QS = store.get(store.add({"name": "前哨", "type": "qianshao", "gateway": ORIGIN, "content": "links", "password": "P" * 40})["id"])
CASES = [("webhook", WH, RECORDS), ("weimporter", WID, RECORDS), ("qianshao", QS, LINKS)]

for status, permanent, wide, reason in [
        (400, True, False, None), (409, True, False, None), (413, True, False, None), (422, True, False, None),
        (401, True, True, "令牌不对"), (403, True, True, "令牌不对"),
        (500, False, False, None), (502, False, False, None), (503, False, False, None), (504, False, False, None),
        (408, False, False, None), (425, False, False, None), (404, True, True, None), (405, True, True, None), (410, True, True, None)]:
    for name, d0, body in CASES:
        reply(status, body=b'{"error":"SECRET-response-body"}')
        err = push_err(d0, body)
        ok = err is not None and err.permanent is permanent and err.dest_wide is wide and err.retry_after is None and (reason is None or err.reason == reason) \
            and "SECRET" not in err.reason and (reason or str(status)) in err.reason
        check("HTTP %d（%s）→ %s" % (status, name, "重试" if not permanent else "搁置这一批" if not wide else "搁置并挂起目的地"), ok, err and vars(err))

for name, d0, body in CASES:
    reply(429, headers={"Retry-After": "90"})
    err = push_err(d0, body)
    check("429 + Retry-After: 90（%s）→ retry_after == 90，不搁置" % name, err is not None and err.retry_after == 90 and err.permanent is False, err and vars(err))
    for label, value in [("日期形式", "Wed, 21 Oct 2026 07:28:00 GMT"), ("乱写", "soon"), ("负数", "-5"), ("小数", "1.5"), ("空", "")]:
        reply(429, headers={"Retry-After": value})
        err = push_err(d0, body)
        check("429 + Retry-After %s（%s）→ 只认整数秒，这里当没给" % (label, name), err is not None and err.retry_after is None and err.permanent is False, err and vars(err))
    reply(429)
    err = push_err(d0, body)
    check("429 没有 Retry-After（%s）→ retry_after 为 None，不搁置" % name, err is not None and err.retry_after is None and err.permanent is False, err and vars(err))
    reply(302, headers={"Location": ORIGIN + "/elsewhere"})
    err = push_err(d0, body)
    check("3xx 不跟随（%s）→ 搁置并挂起目的地，没有被偷偷改成 GET 重发" % name, err is not None and err.permanent is True and err.dest_wide is True
          and len(SEEN) == 1 and SEEN[0]["path"] != "/elsewhere", (err and vars(err), SEEN))
    reply(429, headers={"Retry-After": "999999"})
    err = push_err(d0, body)
    check("429 + Retry-After 很大（%s）→ 封顶 3600 秒" % name, err is not None and err.retry_after == 3600 and err.permanent is False, err and vars(err))

# 地址 / 令牌里有发不出去的字符：配置问题，搁置，不抛别的异常
for label, d0 in [("Bearer 含非 latin-1 字符", {**WH, "bearer": "令牌"}), ("Bearer 含换行", {**WH, "bearer": "a\r\nX-Evil: 1"}),
                  ("地址不是 URL", {**WH, "url": "not a url"})]:
    reply(200)
    err = push_err(d0, RECORDS)
    check("push：" + label + " → 搁置并挂起目的地（PushError），没发出去", err is not None and err.permanent is True and err.dest_wide is True and SEEN == [], err and vars(err))

# 网络错误：连接被拒
dead_wh = {**WH, "url": DEAD + "/hook"}
dead_wi = {**WID, "url": DEAD}
dead_qs = {**QS, "gateway": DEAD}
KEYCHAIN[("weexporter.weimporter", hashlib.sha256((DEAD + "\n" + WI).encode()).hexdigest())] = WI_TOKEN
for name, d0, body in [("webhook", dead_wh, RECORDS), ("weimporter", dead_wi, RECORDS), ("qianshao", dead_qs, LINKS)]:
    err = push_err(d0, body)
    check("连接被拒（%s）→ 重试，不搁置" % name, err is not None and err.permanent is False and err.retry_after is None and "连接" in err.reason, err and vars(err))

# 对方收了请求却不回应就断开
for name, d0, body in CASES:
    reply(hangup=True)
    err = push_err(d0, body)
    check("对方没回应就断开（%s）→ 重试，不搁置" % name, err is not None and err.permanent is False and len(SEEN) == 1, (err and vars(err), SEEN))

# ---------- push：前哨链接网关 ----------
reply(200, body=lambda b: json.dumps({"batch_id": json.loads(b)["batch_id"], "total": len(json.loads(b)["urls"])}).encode())
rc = store.push(QS, LINKS)
got = SEEN[0]
check("qianshao：POST 到网关的 /v1/wechat/batches，Bearer 是上传口令，正文只有 batch_id 和 urls",
      got["path"] == "/v1/wechat/batches" and got["headers"]["authorization"] == "Bearer " + "Q" * 40
      and json.loads(got["body"]) == LINKS and rc == {"batch_id": LINKS["batch_id"], "total": 3}, (got["path"], got["headers"], rc))
reply(200, body=b"<html>ok</html>")
check("qianshao：回执不是 JSON 也算发出（{}）", store.push(QS, LINKS) == {}, None)
reply(200, body=json.dumps({"batch_id": "e" * 64, "total": 3}).encode())
err = push_err(QS, LINKS)
check("qianshao：回执 batch_id 不对 → 回执对不上", err is not None and err.reason == "回执对不上" and err.permanent is False, err and vars(err))


def no_token(gw):
    raise subprocess.CalledProcessError(44, ["/usr/bin/security"], stderr="SECRET-keychain-output")


dest.gateway.upload_token = no_token
reply(200)
err = push_err(QS, LINKS)
check("qianshao：上传口令读不到 → 搁置，原因「读不到令牌…」，没发出去", err is not None and err.permanent is True and err.reason.startswith("读不到令牌")
      and "SECRET" not in err.reason and SEEN == [], err and vars(err))


def bad_token(gw):
    raise ValueError("上传口令格式不正确")


dest.gateway.upload_token = bad_token
err = push_err(QS, LINKS)
check("qianshao：口令格式不对也一样搁置", err is not None and err.permanent is True and err.reason.startswith("读不到令牌"), err and vars(err))
dest.gateway.upload_token = lambda gw: "Q" * 40

# ---------- push：不收推送的类型 ----------
err = push_err({"id": "p", "type": "pull", "name": "拉", "content": "records"}, RECORDS)
check("pull 类不能推：直接搁置，目的地级", err is not None and err.permanent is True and err.dest_wide is True, err and vars(err))
err = push_err({"id": "p", "type": "mystery", "name": "?", "content": "records"}, RECORDS)
check("未知类型不能推：直接搁置", err is not None and err.permanent is True, err and vars(err))

# ---------- 旧投递路径删掉了：监控、手动发送都走发件流（push） ----------
check("旧的直接投递（deliver_to / _deliver / _payload / _deliver_webhook / _deliver_qianshao）都没了",
      not any(hasattr(dest.DestinationStore, n) for n in ("deliver_to", "_deliver", "_payload", "_deliver_webhook", "_deliver_qianshao")), None)

# ---------- test：发一批测试（走 push，不进发件流），结果记成这个目的地的「最近一次」 ----------
reply(200, body=lambda b: json.dumps({"batch_id": json.loads(b)["batch_id"], "total": len(json.loads(b)["records"])}).encode())
tr = store.test(WI)
env = json.loads(SEEN[0]["body"]) if SEEN else {}
check("test weimporter：POST 到 /v1/records/batches，信封一条测试记录（kind=test，接收端认得出、该丢掉；组「测试」，来源 wechat-test）",
      SEEN and SEEN[0]["path"] == "/v1/records/batches" and env.get("schema") == "wechat-message/1" and env.get("kind") == "test"
      and env.get("source_id") == "wechat-test" and env.get("group") == {"id": "test", "name": "测试"} and len(env.get("records", [])) == 1
      and env["records"][0]["chat"]["name"] == "测试会话" and len(env["batch_id"]) == 64, env)
check("test weimporter：返回 ok、名字、时间、原因；最近一次记进 public 的 last", tr["ok"] is True and tr["id"] == WI and tr["name"] == "收端"
      and tr["detail"] and tr["time"] and next(x for x in store.public() if x["id"] == WI)["last"] == {k: tr[k] for k in ("time", "ok", "detail")}, tr)
from datetime import datetime, timedelta, timezone
taipei_now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
check("test 的时间、目的地的添加时间是台北时间", tr["time"][:16] == taipei_now and store.get(WI)["created"][:16] <= taipei_now
      and store.get(WI)["created"][:10] == taipei_now[:10], (tr["time"], store.get(WI)["created"], taipei_now))
first_id = env.get("records", [{}])[0].get("id")
store.test(WI)
check("test：每次的测试记录 id 不一样（收端按 batch_id 幂等，同号不同内容会回 409）",
      first_id and len(SEEN) == 2 and json.loads(SEEN[-1]["body"])["records"][0]["id"] != first_id, (first_id, SEEN and json.loads(SEEN[-1]["body"])["records"][0]["id"]))
reply(200)
tl = store.test(w2["id"])
check("test 链接型 webhook：正文只有 batch_id、urls（一个测试文章链接），带签名",
      SEEN and set(json.loads(SEEN[0]["body"])) == {"batch_id", "urls"} and json.loads(SEEN[0]["body"])["urls"] == ["https://mp.weixin.qq.com/s/TESTtest123"]
      and SEEN[0]["headers"]["x-wechat-signature"].startswith("sha256=") and tl["ok"] is True, SEEN and SEEN[0]["body"])
reply(401)
tf = store.test(WH["id"])
check("test 失败：ok=False，原因是 push 的中文原因（不抛）；最近一次记成失败", tf["ok"] is False and tf["detail"] == "令牌不对"
      and next(x for x in store.public() if x["id"] == WH["id"])["last"]["ok"] is False, tf)
reply(200, body=json.dumps({"batch_id": "f" * 64}).encode())
check("test 回执对不上也是 ok=False", store.test(WH["id"])["ok"] is False, None)
pl = store.add({"name": "拉取", "type": "pull"})["id"]
reply(200)
tp = store.test(pl)
check("test 拉取口：没有可推的地址，ok=False 说清楚，什么都没发", tp["ok"] is False and "拉取" in tp["detail"] and SEEN == [], tp)
check("test 没有这个目的地 → DestinationError", raises(lambda: store.test("nope"), dest.DestinationError, "没有这个目的地"), None)

# ---------- 最终评审修复 ----------
# FS2：WeImporter 只收 https；明文 http 只给本机和 Tailscale（100.64.0.0/10）
st2 = dest.DestinationStore(tmpdir() / "destinations.json")
add_wi = lambda url: st2.add({"name": "收端", "type": "weimporter", "url": url, "token": WI_TOKEN})
for url in ("https://wi.example.org", "http://127.0.0.1:9000", "http://localhost:9000/base", "http://[::1]:9000", "http://100.64.0.1", "http://100.127.255.254:8080"):
    check("FS2：WeImporter 地址 %s 可以" % url, not raises(lambda: add_wi(url), dest.DestinationError), None)
for url in ("http://192.168.1.5:9000", "http://10.0.0.5", "http://172.16.0.1", "http://wi.example.org", "http://100.128.0.1", "http://100.63.255.255",
            "http://127.0.0.2", "http://8.8.8.8"):
    check("FS2：WeImporter 明文 http 地址 %s 拒，提示说要 https、为什么" % url, raises(lambda: add_wi(url), dest.DestinationError, "https")
          and raises(lambda: add_wi(url), dest.DestinationError, "明文"), None)
reply(200)
err = push_err({**WID, "url": "http://192.168.1.5:9000"}, RECORDS)
check("FS2：以前存下的明文 http 局域网地址，推的时候也拒：搁置并挂起目的地，什么都没发出去（令牌不出门）",
      err is not None and err.permanent is True and err.dest_wide is True and "https" in err.reason and SEEN == [], err and vars(err))

# FS3：一次推送总时限（对方慢慢滴回执、慢慢滴头也拖不过），超时按可重试的失败
real_sec = dest.PUSH_SEC
dest.PUSH_SEC = 1.0


def drip(head, step=0.2, times=25):
    def write(w):
        try:
            w.write(head)
            for _ in range(times):
                time.sleep(step)
                w.write(b" ")
        except OSError:
            pass
    return write


try:
    for label, head in (("回执", b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n{"),
                        ("响应头", b"HTTP/1.1 200 OK\r\nX-Slow: ")):
        for name, d0, body in CASES:
            reply(raw=drip(head))
            began = time.monotonic()
            err = push_err(d0, body)
            spent = time.monotonic() - began
            check("FS3：对方慢慢滴%s（%s）→ 到总时限就断开，可重试的失败，不挂住" % (label, name),
                  err is not None and err.permanent is False and "慢" in err.reason and spent < 3, (err and vars(err), round(spent, 2)))
finally:
    dest.PUSH_SEC = real_sec
reply(200, body=lambda b: json.dumps({"batch_id": json.loads(b)["batch_id"], "total": len(json.loads(b)["urls"])}).encode())
check("FS3：总时限不影响正常推送", store.push(QS, LINKS) == {"batch_id": LINKS["batch_id"], "total": 3}, None)
big = json.dumps({"batch_id": LINKS["batch_id"], "total": 3, "pad": "x" * 2_000_000}).encode()
for name, d0, body in CASES:
    reply(200, body=big)
    check("FS3：回执超过 1 MB（%s）→ 只读 1 MB，当没有回执（前哨也一样，不再整个读进内存）" % name, store.push(d0, body) == {}, None)

# FM7：证书验不过 → 搁置并挂起目的地，原因「证书不对」，不当成连接失败重试 24 小时
for name, d0, body in [("webhook", {**WH, "url": "http://127.0.0.1:%d/hook" % CERT_PORT}, RECORDS),
                       ("weimporter", {**WID, "url": "http://127.0.0.1:%d" % CERT_PORT}, RECORDS),
                       ("qianshao", {**QS, "gateway": "http://127.0.0.1:%d" % CERT_PORT}, LINKS)]:
    KEYCHAIN[("weexporter.weimporter", hashlib.sha256((d0.get("url", "") + "\n" + d0["id"]).encode()).hexdigest())] = WI_TOKEN
    err = push_err(d0, body)
    check("FM7：证书验不过（%s）→ 搁置并挂起目的地，原因说证书" % name, err is not None and err.permanent is True and err.dest_wide is True
          and "证书" in err.reason, err and vars(err))

# FM6：同一个基地址的两个 WeImporter 目的地各存各的令牌；旧的（account 只有地址）读一次搬过来
KEYCHAIN.clear()
SAME = ORIGIN + "/same"
one = store.add({"name": "一号", "type": "weimporter", "url": SAME, "token": "A" * 40})["id"]
two = store.add({"name": "二号", "type": "weimporter", "url": SAME, "token": "B" * 40})["id"]
auth_of = lambda i: (reply(200), store.push(store.get(i), RECORDS), SEEN[0]["headers"]["authorization"])[2]
check("FM6：同一个地址的两个 WeImporter：后加的不覆盖先加的令牌", auth_of(one) == "Bearer " + "A" * 40 and auth_of(two) == "Bearer " + "B" * 40
      and len(KEYCHAIN) == 2, KEYCHAIN)
rows = store._load()
rows.append({"id": "legacy01", "name": "旧的", "type": "weimporter", "content": "records", "url": ORIGIN + "/old", "created": "x"})
store._save(rows)
KEYCHAIN[("weexporter.weimporter", hashlib.sha256((ORIGIN + "/old").encode()).hexdigest())] = "L" * 40
check("FM6：旧版存的令牌（account = sha256(地址)）照样读得到", auth_of("legacy01") == "Bearer " + "L" * 40, None)
check("FM6：读到旧的就搬到新的 account 下", KEYCHAIN.get(("weexporter.weimporter", hashlib.sha256((ORIGIN + "/old\nlegacy01").encode()).hexdigest())) == "L" * 40, KEYCHAIN)

# FD3：更新令牌不换 id（发件流还在）；拉取口换一个令牌
RUNS.clear()
check("FD3：WeImporter update_token：钥匙串里这个目的地的令牌换掉，推的时候用新的", store.update_token(one, "N" * 40) is None
      and auth_of(one) == "Bearer " + "N" * 40 and auth_of(two) == "Bearer " + "B" * 40, KEYCHAIN)
check("FD3：令牌走 stdin，不进 argv", RUNS and all("N" * 40 not in " ".join(x["argv"]) for x in RUNS), RUNS)
check("FD3：令牌格式不对：报错、钥匙串不动", raises(lambda: store.update_token(one, "short"), dest.DestinationError, "令牌") and auth_of(one) == "Bearer " + "N" * 40)
subprocess.run = boom
try:
    msg = ""
    try:
        store.update_token(one, "M" * 40)
    except dest.DestinationError as ex:
        msg = str(ex)
finally:
    subprocess.run = real_fake
check("FD3：钥匙串存不进去：中文提示、不带命令输出", "钥匙串" in msg and "SECRET" not in msg, msg)
QS2 = store.add({"name": "前哨2", "type": "qianshao", "gateway": ORIGIN, "content": "links", "password": "P" * 40})["id"]
store.update_token(QS2, "Z" * 40)
check("FD3：前哨 update_token：口令存进前哨的钥匙串项（同一个网关共用一个口令）",
      KEYCHAIN.get(("qianshao.wechat-article-upload", hashlib.sha256(ORIGIN.encode()).hexdigest())) == "Z" * 40, KEYCHAIN)
check("FD3：前哨口令格式不对报错", raises(lambda: store.update_token(QS2, "bad token"), dest.DestinationError, "令牌"))
store.update_token(WH["id"], "NEWBEARER")
reply(200)
store.push(store.get(WH["id"]), RECORDS)
check("FD3：webhook update_token：换的是对方令牌（Bearer）", SEEN[0]["headers"]["authorization"] == "Bearer NEWBEARER", SEEN[0]["headers"])
store.update_token(WH["id"], "")
reply(200)
store.push(store.get(WH["id"]), RECORDS)
check("FD3：webhook 对方令牌改成空 = 不带 Authorization", "authorization" not in SEEN[0]["headers"], SEEN[0]["headers"])
pull_r = store.add({"name": "拉", "type": "pull"})
check("FD3：拉取口不能 update_token（令牌是这边生成的，用 rotate_token）", raises(lambda: store.update_token(pull_r["id"], "x" * 43), dest.DestinationError, "换"))
fresh = store.rotate_token(pull_r["id"])
check("FD3：rotate_token：新令牌只返回这一次，旧的立刻不好使，id 不变", isinstance(fresh, str) and len(fresh) == 43 and fresh != pull_r["token"]
      and store.by_token(fresh)["id"] == pull_r["id"] and store.by_token(pull_r["token"]) is None and fresh not in store.path.read_text(encoding="utf-8"), fresh)
check("FD3：rotate_token 只给拉取口；没有这个目的地报错", raises(lambda: store.rotate_token(one), dest.DestinationError)
      and raises(lambda: store.rotate_token("nope"), dest.DestinationError, "没有这个目的地") and raises(lambda: store.update_token("nope", "N" * 40), dest.DestinationError, "没有这个目的地"))

summary()
