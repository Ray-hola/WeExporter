"""WeExporter CLI entrypoint and Qianshao gateway helpers."""
from __future__ import annotations

import argparse
import errno
import hashlib
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler

BATCHES = "/v1/wechat/batches"
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
KEYCHAIN_SERVICE = "qianshao.wechat-article-upload"
TOKEN_ENV = "QIANSHAO_WECHAT_UPLOAD_TOKEN"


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


def upload_token(gateway: str) -> str:
    token = os.environ.get(TOKEN_ENV) or keychain_token(gateway)
    if not TOKEN.fullmatch(token):
        raise ValueError("上传口令格式不正确")
    return token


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
    cli = argparse.ArgumentParser(description="启动 WeExporter 本机网页控制台")
    cli.add_argument("--config", type=Path, default=default_config(), help="客户端配置文件")
    commands = cli.add_subparsers(dest="command", required=True)

    web = commands.add_parser("web", help="启动本机网页控制台")
    web.add_argument("--port", type=int, default=8765, help="本地端口，默认 8765")

    args = cli.parse_args()
    config_path = args.config.expanduser()
    try:
        from weexporter_web import serve

        try:
            serve(config_path, args.port)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            cli.exit(1, f"端口 {args.port} 已被占用：控制台多半已经在另一个终端窗口里运行，先到那个窗口按 Ctrl+C 停掉再启动；"
                        f"或者换个端口：./start.sh --port {args.port + 1}\n")
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        message = str(error) if type(error) is ValueError else "读取本地文件、钥匙串或连接关口失败"
        cli.exit(1, f"{message}\n")


if __name__ == "__main__":
    main()
