"""发送目的地：通用 webhook（带 HMAC 签名）或前哨网关（文章链接批量上传）。

目的地连同 webhook 签名密钥存在 config 同级的 destinations.json（权限 600），仅本机自用。
前哨网关口令沿用 wechat_cli 的 keychain 存储，不落盘。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import wechat_cli as gateway
import wechat_records

CONTENT_MODES = ("records", "links")  # records：结构化 JSON（wechat-message/1），只给 webhook；links：公众号文章链接
NAME_RE = re.compile(r"^.{1,60}$")


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class DestinationError(Exception):
    """面向用户的目的地配置/投递错误。"""


class DestinationStore:
    """destinations.json 的读写 + 投递。线程安全。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = Lock()
        self.status = {}  # id -> 最近一次投递 {time, ok, detail}

    # ---- 存储 ----
    def _load(self) -> list:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
        return data if isinstance(data, list) else []

    def _save(self, rows: list) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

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
        if kind not in ("webhook", "qianshao"):
            raise DestinationError("目的地类型无效")
        if content not in CONTENT_MODES:
            raise DestinationError("内容模式无效")
        with self.lock:
            rows = self._load()
            dest = {"id": secrets.token_hex(4), "name": name, "type": kind,
                    "content": content, "created": now()}
            reveal = None
            if kind == "webhook":
                url = (data.get("url") or "").strip()
                if not re.match(r"^https?://", url):
                    raise DestinationError("webhook 地址要以 http:// 或 https:// 开头")
                dest["url"] = url
                dest["bearer"] = (data.get("bearer") or "").strip()
                dest["secret"] = secrets.token_urlsafe(24)
                reveal = dest["secret"]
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
        result = {"id": dest["id"]}
        if reveal:
            result["secret"] = reveal
            result["note"] = "signing secret 只显示这一次，用于校验 X-Wechat-Signature"
        return result

    def delete(self, dest_id: str) -> dict:
        with self.lock:
            rows = self._load()
            left = [d for d in rows if d["id"] != dest_id]
            if len(left) == len(rows):
                raise DestinationError("没有这个目的地")
            self._save(left)
        self.status.pop(dest_id, None)
        return {"deleted": dest_id}

    def _get(self, dest_id: str) -> dict:
        for d in self._load():
            if d["id"] == dest_id:
                return d
        raise DestinationError("没有这个目的地")

    # ---- 投递 ----
    def deliver_to(self, ids: list, session: dict, messages: list, cli_bin: str) -> list:
        """把某会话的新消息投给监控组选的那几个目的地，返回每个目的地的结果；已删掉的跳过。"""
        return [self._deliver(d, session, messages, cli_bin) for d in self._load() if d["id"] in ids]

    def test(self, dest_id: str, cli_bin: str) -> dict:
        dest = self._get(dest_id)
        sample = {"chat": "测试会话", "username": "test"}
        text = "这是一条测试消息 https://mp.weixin.qq.com/s/TESTtest123"
        record = {"schema": wechat_records.SCHEMA, "id": "test:1", "server_id": "",
                  "chat": {"id": "test", "name": "测试会话", "kind": "private"}, "sender": {"id": "test", "name": "测试"},
                  "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "timestamp": int(time.time()), "type": "text", "text": text,
                  "links": [{"url": "https://mp.weixin.qq.com/s/TESTtest123", "kind": "article", "from": "text"}],
                  "wechat_type": 1, "wechat_subtype": 0}
        msgs = [{"time": now(), "sender": "测试", "text": text, "raw": "[测试] 这是一条测试消息", "record": record}]
        return self._deliver(dest, sample, msgs, cli_bin, test=True)

    def _deliver(self, dest: dict, session: dict, messages: list, cli_bin: str, test: bool = False) -> dict:
        try:
            if dest["type"] == "webhook":
                detail = self._deliver_webhook(dest, session, messages, test)
            else:
                detail = self._deliver_qianshao(dest, messages)
            record = {"time": now(), "ok": True, "detail": detail}
        except (DestinationError, HTTPError, URLError, OSError, ValueError, subprocess.SubprocessError) as e:  # SubprocessError：钥匙串里读不到前哨口令（security 命令失败）
            record = {"time": now(), "ok": False, "detail": _reason(e)}
        self.status[dest["id"]] = record
        return {"id": dest["id"], "name": dest["name"], **record}

    def _payload(self, dest: dict, session: dict, messages: list, test: bool) -> dict:
        body = {"event": "wechat-test" if test else "wechat-messages", "time": now(),
                "session": {"chat": session.get("chat", ""), "username": session.get("username", "")}}
        if dest["content"] == "links":
            links = []
            seen = set()
            for m in messages:
                for url in _links_in(m):
                    if url not in seen:
                        seen.add(url)
                        links.append(url)
            body["links"] = links
        else:
            body["schema"] = wechat_records.SCHEMA
            body["messages"] = [wechat_records.public(m["record"]) for m in messages if m.get("record")]
        return body

    def _deliver_webhook(self, dest: dict, session: dict, messages: list, test: bool) -> str:
        body = self._payload(dest, session, messages, test)
        if dest["content"] == "links" and not body.get("links") and not test:
            return "无文章链接，未发送"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        sig = hmac.new(dest["secret"].encode(), data, hashlib.sha256).hexdigest()
        headers = {"Content-Type": "application/json", "X-Wechat-Signature": "sha256=" + sig}
        if dest.get("bearer"):
            headers["Authorization"] = "Bearer " + dest["bearer"]
        req = Request(dest["url"], data=data, method="POST", headers=headers)
        with urlopen(req, timeout=30) as resp:
            return "HTTP %s" % resp.status

    def _deliver_qianshao(self, dest: dict, messages: list) -> str:
        links = []
        seen = set()
        for m in messages:
            for url in _links_in(m):
                if url not in seen:
                    seen.add(url)
                    links.append(url)
        if not links:
            return "无文章链接，未发送"
        gw = dest["gateway"]
        token = gateway.upload_token(gw)
        batch_id = hashlib.sha256(json.dumps(sorted(links), separators=(",", ":")).encode()).hexdigest()
        receipt = gateway.request(gw, token, gateway.BATCHES, {"batch_id": batch_id, "urls": sorted(links)})
        return "已上传 %d 条，批次 %s" % (len(links), (receipt.get("batch_id") or batch_id)[:12])


def _links_in(message: dict) -> list:
    import wechat_pipeline
    return wechat_pipeline.article_links(message.get("text", "") or message.get("raw", ""))


def _reason(error: Exception) -> str:
    if isinstance(error, HTTPError):
        return "HTTP %s" % error.code
    if isinstance(error, URLError):
        return "连接失败"
    if isinstance(error, DestinationError):
        return str(error)
    if isinstance(error, subprocess.SubprocessError):  # security 命令的输出不往外带
        return "读不到前哨口令（钥匙串里没有或读取失败），请删掉这个目的地重新添加"
    return "投递失败：%s" % type(error).__name__
