"""Upload public WeChat article links from a local notebook to Qianshao."""
from __future__ import annotations

import argparse
import errno
import fcntl
from getpass import getpass
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ARTICLE_HOST = "mp.weixin.qq.com"
MAX_LINKS = 50
BATCHES = "/v1/wechat/batches"
BATCH_ID = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
KEYCHAIN_SERVICE = "qianshao.wechat-article-upload"


def public_article_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\x00-\x1f\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        query = dict(parse_qsl(parts.query, max_num_fields=32))
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != ARTICLE_HOST:
        return ""
    if re.fullmatch(r"/s/[A-Za-z0-9_-]+", parts.path):
        return urlunsplit(("https", ARTICLE_HOST, parts.path, "", ""))
    if parts.path != "/s" or not query.get("__biz") or not re.fullmatch(r"\d+", query.get("mid", "")):
        return ""
    keys = ("__biz", "mid", "idx", "sn", "chksm")
    fields = [(key, query[key]) for key in keys if key in query and query[key]]
    return urlunsplit(("https", ARTICLE_HOST, "/s", urlencode(fields, safe="="), ""))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def gateway_origin(value: str) -> str:
    url = urlsplit(value)
    loopback = url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}
    if (
        not (url.scheme == "https" or loopback)
        or not url.hostname or url.username or url.password
        or url.path not in ("", "/") or url.query or url.fragment
    ):
        raise ValueError("Use an HTTPS gateway origin (HTTP is limited to loopback)")
    return f"{url.scheme}://{url.netloc}"

def request(gateway, token, path, body=None):
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json", "User-Agent": "WeExporter"}
    data = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    req = Request(gateway_origin(gateway) + path, data=data, headers=headers)
    try:
        with build_opener(NoRedirect).open(req, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        error.close()
        raise

def keychain_token(gateway: str, token: str | None = None) -> str:
    account = hashlib.sha256(gateway_origin(gateway).encode()).hexdigest()
    security = "/usr/bin/security"
    fields = ["-s", KEYCHAIN_SERVICE, "-a", account]
    if token is not None:
        if not TOKEN.fullmatch(token):
            raise ValueError("Use a random upload token of at least 32 URL-safe characters")
        # Send the token through stdin. The command's argv and history contain no token.
        command = f"add-generic-password -U {' '.join(fields)} -w {token}\n"
        subprocess.run([security, "-i"], input=command, text=True, capture_output=True, check=True)
    result = subprocess.run(
        [security, "find-generic-password", *fields, "-w"], capture_output=True, text=True, check=True,
    ).stdout.strip()
    if not TOKEN.fullmatch(result) or (token is not None and token != result):
        raise ValueError("The configured upload token could not be read from Keychain")
    return result

def notebook_file(path: Path) -> Path:
    if path.is_dir():
        for name in ("links.json", "links.md"):
            candidate = path / name
            if candidate.is_file():
                return candidate
        raise ValueError("知识本目录里需要有 links.json 或 links.md")
    if path.suffix.lower() not in (".json", ".md") or not path.is_file():
        raise ValueError("请选择知识本目录、links.json 或 links.md")
    return path


def notebook_state_source(path: Path) -> Path:
    if path.is_dir():
        return path / "links.md"
    if path.name == "links.json":
        return path.with_name("links.md")
    return path


def notebook_addresses(path: Path) -> list[str]:
    file_path = notebook_file(path)
    text = file_path.read_text(encoding="utf-8")
    if file_path.suffix.lower() == ".json":
        notebook = json.loads(text)
        links = notebook.get("links") if isinstance(notebook, dict) else None
        if not isinstance(links, list):
            raise ValueError("links.json 需要包含 links 列表")
        addresses = [entry.get("url", "") for entry in links if isinstance(entry, dict)]
    else:
        addresses = []
        for line in text.splitlines():
            if line.strip() == "## 按时间":
                break
            match = re.match(r"^-\s*\[.*?\]\((https?://[^\s)]+)\)", line)
            if match:
                addresses.append(match.group(1))

    return addresses


def notebook_urls(path: Path) -> list[str]:
    urls = {}
    for address in notebook_addresses(path):
        if not isinstance(address, str):
            continue
        candidate = html.unescape(address)
        if candidate.startswith("http://"):
            candidate = "https://" + candidate[7:]
        url = public_article_url(candidate)
        if url:
            urls[url] = None
    return list(urls)


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".wechat-upload-", mode="w", encoding="utf-8", delete=False,
    ) as fp:
        scratch = Path(fp.name)
        try:
            json.dump(state, fp, separators=(",", ":"))
            fp.flush()
            os.fsync(fp.fileno())
        except BaseException:
            scratch.unlink(missing_ok=True)
            raise
    try:
        os.replace(scratch, path)
    finally:
        scratch.unlink(missing_ok=True)

def upload_next(gateway, token, notebook: Path, state_path: Path) -> dict:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.with_name(state_path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _upload_next(gateway, token, notebook, state_path)

def _upload_next(gateway, token, notebook: Path, state_path: Path) -> dict:
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state["gateway"] != gateway_origin(gateway):
            raise ValueError("This upload state belongs to another gateway")
    else:
        state = {"gateway": gateway_origin(gateway), "sent": [], "pending": None}
    sent = set(state["sent"])
    batch = state["pending"]
    if batch is None:
        urls = sorted(url for url in notebook_urls(notebook) if url not in sent)[:MAX_LINKS]
        if not urls:
            return {"status": "up_to_date"}
        batch_id = hashlib.sha256(json.dumps(urls, separators=(",", ":")).encode()).hexdigest()
        batch = {"batch_id": batch_id, "urls": urls}
        state["pending"] = batch
        save_state(state_path, state)
    receipt = request(gateway, token, BATCHES, batch)
    if receipt.get("batch_id") != batch["batch_id"] or receipt.get("total") != len(batch["urls"]):
        raise ValueError("Gateway returned an unexpected receipt")
    state["sent"] = sorted(sent.union(batch["urls"]))
    state["pending"] = None
    state["last_batch_id"] = batch["batch_id"]
    state["last_receipt"] = receipt
    save_state(state_path, state)
    return receipt

TOKEN_ENV = "QIANSHAO_WECHAT_UPLOAD_TOKEN"


def watch(gateway, token, notebook: Path, state_path: Path, interval: int, *, stop=None, report=None) -> None:
    last_snapshot = None
    retry = True
    reported_error = False
    wait = time.sleep if stop is None else stop.wait
    while stop is None or not stop.is_set():
        try:
            selected = notebook_file(notebook)
            info = selected.stat()
            snapshot = (selected, info.st_ino, info.st_size, info.st_mtime_ns)
        except (OSError, ValueError):
            snapshot = None

        delay = interval
        if retry or snapshot != last_snapshot:
            try:
                receipt = upload_next(gateway, token, notebook, state_path)
            except HTTPError as error:
                if error.code < 500 and error.code not in (408, 429):
                    raise
                if error.code == 429:
                    retry_after = error.headers.get("Retry-After", "")
                    if re.fullmatch(r"\d{1,4}", retry_after):
                        delay = max(interval, int(retry_after))
                retry = True
            except (OSError, ValueError):
                retry = True
            else:
                last_snapshot = snapshot
                retry = receipt.get("total") == MAX_LINKS
                if report and (receipt["status"] != "up_to_date" or reported_error):
                    report(receipt)
                elif report is None and receipt["status"] != "up_to_date":
                    print(json.dumps(receipt, ensure_ascii=False), flush=True)
                reported_error = False
                wait(interval)
                continue

            if not reported_error:
                if report:
                    report({"status": "retrying"})
                else:
                    print("暂未完成上传，本机保留待重试状态。", file=sys.stderr, flush=True)
                reported_error = True

        wait(delay)


def connection_settings(config_path: Path):
    if not config_path.is_file():
        raise ValueError("请先保存连接设置")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    gateway = gateway_origin(config["gateway"])
    notebook = Path(config["notebook"])
    state_source = config.get("state_source", str(notebook))
    key = hashlib.sha256(f"{gateway}\n{state_source}".encode()).hexdigest()
    return gateway, notebook, config_path.parent / "batches" / f"{key}.json"


def read_upload_state(state_path: Path) -> dict:
    if not state_path.is_file():
        return {}
    return json.loads(state_path.read_text(encoding="utf-8"))


def latest_batch(state: dict) -> str | None:
    return (state.get("pending") or {}).get("batch_id") or state.get("last_batch_id")


def upload_token(gateway: str) -> str:
    token = os.environ.get(TOKEN_ENV) or keychain_token(gateway)
    if not TOKEN.fullmatch(token):
        raise ValueError("上传口令格式不正确")
    return token


def configure_client(config_path: Path, gateway: str, notebook: Path, password: str = ""):
    gateway = gateway_origin(gateway)
    notebook = notebook.expanduser().resolve(strict=True)
    notebook_file(notebook)
    if password:
        keychain_token(gateway, password)
    else:
        upload_token(gateway)
    save_state(config_path, {
        "gateway": gateway, "notebook": str(notebook),
        "state_source": str(notebook_state_source(notebook)),
    })


def default_config() -> Path:
    """设置文件的默认位置；控制台的目的地、监控状态、进群前链接都放在它旁边。

    改名前的旧目录 wechat-cli-upload 继续用，不搬数据：设了 XDG 时旧目录在就用（控制台不写 config.json，只看目录），
    没设 XDG 时照旧只认旧目录里的 config.json。"""
    xdg = os.getenv("XDG_CONFIG_HOME")
    base = Path(xdg or Path.home() / ".config")
    new, old = base / "we-exporter" / "config.json", base / "wechat-cli-upload" / "config.json"
    if new.is_file():
        return new
    if old.is_file() or (xdg and old.parent.is_dir()):
        return old
    return new if xdg else Path(__file__).resolve().parent / ".local" / "config.json"


def main():
    cli = argparse.ArgumentParser(description="把微信链接知识本中的公众号文章链接增量上传到前哨")
    cli.add_argument("--config", type=Path, default=default_config(), help="客户端配置文件")
    commands = cli.add_subparsers(dest="command", required=True)

    configure = commands.add_parser("configure", help="配置上传地址、链接知识本和上传口令")
    configure.add_argument("--gateway", required=True, help="公网 HTTPS 关口地址")
    configure.add_argument(
        "--links", "--links-md", dest="links", type=Path, required=True,
        help="知识本目录、links.json 或 links.md",
    )
    commands.add_parser("upload", help="上传一批新增链接，最多 50 条")
    polling = commands.add_parser("watch", help="监控知识本文件变化并自动上传")
    polling.add_argument("--interval", type=int, default=5, help="检查间隔，单位秒，默认 5")
    web = commands.add_parser("web", help="启动本机网页控制台")
    web.add_argument("--port", type=int, default=8765, help="本地端口，默认 8765")
    status = commands.add_parser("status", help="查看最近一次上传或指定批次")
    status.add_argument("--batch-id", help="缺省时查看本机最近一次批次")

    args = cli.parse_args()
    config_path = args.config.expanduser()
    try:
        if args.command == "web":
            from weexporter_web import serve

            try:
                serve(config_path, args.port)
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                cli.exit(1, f"端口 {args.port} 已被占用：控制台多半已经在另一个终端窗口里运行，先到那个窗口按 Ctrl+C 停掉再启动；"
                            f"或者换个端口：./start.sh --port {args.port + 1}\n")
            return
        if args.command == "configure":
            password = "" if os.environ.get(TOKEN_ENV) else getpass("前哨上传口令：").strip()
            configure_client(config_path, args.gateway, args.links, password)
            print("配置已保存。运行 we-exporter upload 开始上传。")
            return

        gateway, notebook, state_path = connection_settings(config_path)
        token = upload_token(gateway)
        if args.command == "watch":
            if args.interval < 1:
                raise ValueError("检查间隔至少为 1 秒")
            try:
                watch(gateway, token, notebook, state_path, args.interval)
            except KeyboardInterrupt:
                print("监控已停止。")
            return
        if args.command == "upload":
            result = upload_next(gateway, token, notebook, state_path)
        else:
            batch_id = args.batch_id
            if not batch_id:
                batch_id = latest_batch(read_upload_state(state_path))
            if not batch_id or not BATCH_ID.fullmatch(batch_id):
                raise ValueError("还没有可查询的批次，请先上传或指定有效批次 ID")
            result = request(gateway, token, BATCHES + "/" + batch_id)
        print(json.dumps(result, ensure_ascii=False))
    except HTTPError as error:
        messages = {
            401: "上传口令无效或已撤销，请重新配置",
            404: "关口或批次未找到",
            409: "批次内容冲突，客户端保留了未确认批次",
            429: "上传过于频繁，本机会保留待重试批次",
        }
        cli.exit(1, f"HTTP {error.code}，{messages.get(error.code, '关口请求失败')}\n")
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        message = str(error) if type(error) is ValueError else "读取本地文件、钥匙串或连接关口失败"
        cli.exit(1, f"{message}\n")


if __name__ == "__main__":
    main()
