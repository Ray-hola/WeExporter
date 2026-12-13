"""视频号分享链接 → 视频、封面、元数据，再请元宝总结。控制台的「视频号」页用。

聊天记录里的视频号消息没有分享链接（只有 objectId），要在微信里点「分享 → 复制链接」贴进来。
解析：带元宝网页端的登录态请求元宝的「解析视频号链接」，拿到临时凭据，再向视频号公开预览页的接口
换出可直接播放的 mp4 地址（不加密）。思路来自 ltaoo/wx_channels_download 和 ythx-101/sph-download（MIT）。
总结：新建一个元宝对话，把视频号作为附件发过去请它总结，读完流式回答后删掉这个对话。
这些都是元宝、视频号网页端自己用的接口，不是公开 API，随时可能变。

登录态是元宝网页端的 Cookie，要有 hy_user、hy_token（hy_user 以 a_ 开头的是匿名访客，不算登录），
存在 ~/.wechat-cli/yuanbao.cookie（权限 600）。菜单栏 app 的「登录元宝」窗口登录后自动写进来。
"""
from __future__ import annotations

from datetime import datetime
import html
import json
import os
from pathlib import Path
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import wechat_media

COOKIE_FILE = wechat_media.STATE_DIR / "yuanbao.cookie"
OUT_DIR = Path.home() / "Downloads" / "视频号"
YUANBAO = "https://yuanbao.tencent.com"
PREVIEW = "https://channels.weixin.qq.com"
FEED_API = PREVIEW + "/finder-preview/api/feed/get_feed_info"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
AGENT_ID = "naQivTmsDa"  # 元宝网页端的默认助手
MAX_VIDEO = 1024 * 1024 * 1024
AUTH_CODES = {"20000", "401", "1001", "20036"}  # 元宝表示「没登录 / 登录过期」的业务码
SHARE_ID = re.compile(r"weixin\.qq\.com/sph/([A-Za-z0-9_-]{4,40})|finder-preview/pages/sph\?[^#\s]*?\bid=([A-Za-z0-9_-]{4,40})")
FOLDER = re.compile(r"[^/\\\x00]{1,120}")
SUMMARY_PROMPT = "请总结这个视频号视频：先用一句话说它讲了什么，再分条列出要点和提到的具体数据、公司、产品，最后说明适合谁看。"


class YuanbaoError(Exception):
    pass


class LoginRequired(YuanbaoError):
    """没登录元宝，或登录过期。"""


# ---------- 登录态 ----------

def parse_cookie(text: str) -> dict:
    out = {}
    for item in (text or "").split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def logged_in(cookie: str) -> bool:
    f = parse_cookie(cookie)
    return bool(f.get("hy_token")) and bool(f.get("hy_user")) and not f["hy_user"].startswith("a_")


def load_cookie() -> str:
    try:
        return COOKIE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def save_cookie(text: str) -> None:
    text = " ".join((text or "").split())
    if not logged_in(text):
        raise ValueError("这不是登录后的元宝 Cookie（要有 hy_user、hy_token）。")
    COOKIE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = COOKIE_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, COOKIE_FILE)


# ---------- 网络 ----------

def share_ids(text: str) -> list:
    """一段文字里所有视频号分享链接的短码，去重保序（微信「复制链接」得到的是 https://weixin.qq.com/sph/短码）。"""
    return list(dict.fromkeys(a or b for a, b in SHARE_ID.findall(text or "")))


def share_url(short_id: str) -> str:
    return f"https://weixin.qq.com/sph/{short_id}"


def _post(url: str, payload: dict, headers: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _yuanbao_headers(cookie: str) -> dict:
    user = parse_cookie(cookie).get("hy_user", "")
    return {"Accept": "application/json, text/plain, */*", "Content-Type": "application/json", "User-Agent": UA,
            "Origin": YUANBAO, "Referer": YUANBAO + "/", "X-Requested-With": "XMLHttpRequest", "X-Source": "web",
            "X-Platform": "mac", "X-Language": "zh-CN", "X-Id": user, "T-Userid": user, "Cookie": cookie}


def _check_auth(code) -> None:
    if str(code or "") in AUTH_CODES:
        raise LoginRequired("元宝登录过期了，重新登录一下。")


def _yuanbao(path: str, payload: dict, cookie: str, timeout: int = 20) -> dict:
    if not logged_in(cookie):
        raise LoginRequired("还没登录元宝。")
    try:
        got = _post(YUANBAO + path, payload, _yuanbao_headers(cookie), timeout)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise LoginRequired("元宝登录过期了，重新登录一下。") from None
        raise YuanbaoError(f"元宝返回 HTTP {e.code}") from None
    _check_auth((got.get("error") or {}).get("code") or got.get("code"))
    return got


def _text(value) -> str:
    clean = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", str(value or ""), flags=re.I))
    return html.unescape(clean).strip()


def public_meta(short_id: str) -> dict:
    """视频号公开预览页的数据：文案、作者、发布时间、封面。不用登录，也拿不到视频地址。"""
    headers = {"Accept": "application/json, text/plain, */*", "Content-Type": "application/json", "User-Agent": UA,
               "Origin": PREVIEW, "Referer": f"{PREVIEW}/finder-preview/pages/sph?id={short_id}"}
    try:
        got = _post(FEED_API, {"baseReq": {"generalToken": ""}, "shortUri": short_id}, headers)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise YuanbaoError(f"视频号预览页打不开（{type(e).__name__}）") from None
    if got.get("errCode") != 0:
        raise YuanbaoError(f"视频号预览页返回错误 {got.get('errCode')}：{got.get('errMsg') or ''}".strip())
    data = got.get("data") or {}
    feed, author = data.get("feedInfo") or {}, data.get("authorInfo") or {}
    pics = feed.get("picInfo") or []
    return {"id": short_id, "share_url": share_url(short_id), "author": _text(author.get("nickname")),
            "description": _text(feed.get("description")), "create_time": feed.get("createtime") or 0,
            "cover_url": feed.get("coverUrl") or next((p.get("url") for p in pics if p.get("url")), ""),
            "notice": _text((data.get("errMsg") or {}).get("title"))}


def video_url(short_id: str, cookie: str) -> tuple:
    """(可直接下载的 mp4 地址, export_id)。export_id 是元宝认的视频号编号，总结时用。"""
    got = _yuanbao("/api/weixin/get_parse_result", {"type": "video_channel_url", "url": share_url(short_id), "scene": 1}, cookie)
    data = got.get("data") or {}
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(data.get("playable_url") or "").query)
    token = (query.get("token") or [""])[0]
    export_id = (query.get("eid") or [data.get("wx_export_id") or ""])[0]
    if not token or not export_id:
        raise YuanbaoError("元宝没解析出这条视频号（可能是图文、已删除或不让看）")
    rid = "%x-%08x" % (int(time.time()), random.getrandbits(32))
    page = PREVIEW + "/finder-preview/pages/feed"
    referer = (f"{page}?entry_card_type=48&comment_scene=39&appid=0&token={urllib.parse.quote(token, safe='')}"
               f"&entry_scene=0&eid={urllib.parse.quote(export_id, safe='')}")
    headers = {"Accept": "application/json, text/plain, */*", "Content-Type": "application/json", "User-Agent": UA,
               "Origin": PREVIEW, "Referer": referer}
    try:
        feed = _post(f"{FEED_API}?_rid={rid}&_pageUrl={urllib.parse.quote(page, safe=':')}",
                     {"baseReq": {"generalToken": token}, "exportId": export_id}, headers)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise YuanbaoError(f"视频号预览接口打不开（{type(e).__name__}）") from None
    data = feed.get("data") or {}
    err = data.get("errMsg") or {}
    if feed.get("errCode") != 0 or err.get("type") or _text(err.get("title")):
        raise YuanbaoError("这条视频放不了：" + (_text(err.get("title")) or str(feed.get("errMsg") or feed.get("errCode"))))
    info = data.get("feedInfo") or {}
    url = next((v.get("videoUrl") for v in (info.get("h264VideoInfo"), info.get("h265VideoInfo")) if v and v.get("videoUrl")),
               info.get("videoUrl"))
    if not url:
        raise YuanbaoError("这条是图文，没有视频")
    return url, export_id


def download(url: str, path: Path, progress=lambda done, total: None, referer: str = PREVIEW + "/") -> int:
    """流式下载；先写 .part，确认开头是 mp4 再改名。返回字节数。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": referer})
    part = path.with_name(path.name + ".part")
    done = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            if total > MAX_VIDEO:
                raise YuanbaoError("视频超过 1 GB，不下了")
            while chunk := r.read(1 << 16):
                if done == 0 and path.suffix == ".mp4" and chunk[4:8] != b"ftyp":
                    raise YuanbaoError("下载到的不是能直接播放的 mp4")
                done += len(chunk)
                if done > MAX_VIDEO:
                    raise YuanbaoError("视频超过 1 GB，不下了")
                f.write(chunk)
                progress(done, total)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    os.replace(part, path)
    return done


# ---------- 总结 ----------

def _chat_text(lines) -> str:
    """元宝的流式回答：一行一个 data: {...}，正文在 type=text 的 msg 里（思考过程是别的 type，不要）。"""
    parts = []
    for line in lines:
        line = line.decode("utf-8", "replace").strip() if isinstance(line, bytes) else line.strip()
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if not body.startswith("{"):
            continue
        try:
            obj = json.loads(body)
        except ValueError:
            continue
        if obj.get("type") == "text":
            parts.append(obj.get("msg") or "")
    return "".join(parts).strip()


def _ask(conv: str, prompt: str, multimedia: list, cookie: str) -> str:
    body = {"model": "gpt_175B_0404", "prompt": prompt, "plugin": "Adaptive", "displayPrompt": prompt, "displayPromptType": 1,
            "options": {"imageIntention": {"needIntentionModel": True, "backendUpdateFlag": 2, "intentionStatus": True}},
            "multimedia": multimedia, "agentId": AGENT_ID, "supportHint": 1, "version": "v2",
            "chatModelId": "hunyuan_gpt_175B_0404"}
    req = urllib.request.Request(f"{YUANBAO}/api/chat/{conv}", data=json.dumps(body).encode(),
                                 headers=_yuanbao_headers(cookie), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return _chat_text(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise LoginRequired("元宝登录过期了，重新登录一下。") from None
        raise YuanbaoError(f"元宝对话返回 HTTP {e.code}") from None


def summarize(short_id: str, export_id: str, cookie: str, prompt: str = SUMMARY_PROMPT) -> str:
    """新建一个元宝对话请它总结，用完删掉。先把视频号作为附件发（元宝网页端转发视频号就是这样），
    不认的话再把链接写进问题里。"""
    conv = _yuanbao("/api/user/agent/conversation/create", {"agentId": AGENT_ID}, cookie).get("id")
    if not conv:
        raise YuanbaoError("元宝没能新建对话")
    try:
        attached = [{"type": "finderFeed", "exportId": export_id, "url": share_url(short_id)}]
        return (_ask(conv, prompt, attached, cookie)
                or _ask(conv, f"{prompt}\n{share_url(short_id)}", [], cookie))
    finally:
        try:
            _yuanbao("/api/user/agent/conversation/v1/clear", {"conversationIds": [conv], "uiOptions": {"noToast": True}}, cookie)
        except YuanbaoError:
            pass


# ---------- 一条链接走完全程 ----------

def folder_name(meta: dict) -> str:
    day = datetime.fromtimestamp(meta["create_time"]).strftime("%Y-%m-%d") if meta.get("create_time") else "未知日期"
    author = re.sub(r'[\\/:*?"<>|\s.]+', "_", meta.get("author") or "").strip("_")[:24] or "视频号"
    return f"{day}_{author}_{meta['id']}"


def fetch(short_id: str, out_dir: Path, cookie: str, progress=lambda stage, done=0, total=0: None) -> Path:
    """解析、下载视频和封面、请元宝总结，都存进 out_dir/<日期_作者_短码>/。已经下过的不重下。
    总结失败不算整条失败，原因记在 meta.json 里。"""
    progress("读取视频信息")
    meta = public_meta(short_id)
    folder = out_dir / folder_name(meta)
    folder.mkdir(parents=True, exist_ok=True)
    meta_file = folder / "meta.json"
    old = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    meta = {**old, **meta}
    progress("请元宝解析")
    url, export_id = video_url(short_id, cookie)
    video = folder / "video.mp4"
    if not video.is_file():
        download(url, video, lambda done, total: progress("下载视频", done, total))
    if meta.get("cover_url") and not (folder / "cover.jpg").is_file():
        try:
            download(meta["cover_url"], folder / "cover.jpg")
        except (OSError, YuanbaoError):
            pass
    meta.update(size=video.stat().st_size, downloaded_at=old.get("downloaded_at") or int(time.time()))
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    if not meta.get("summary"):
        progress("请元宝总结")
        try:
            meta["summary"] = summarize(short_id, export_id, cookie)
            meta["summary_error"] = "" if meta["summary"] else "元宝没有回答"
        except LoginRequired:
            raise
        except (OSError, YuanbaoError) as e:
            meta["summary_error"] = str(e) or type(e).__name__
        meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if meta.get("summary"):
            (folder / "summary.md").write_text(f"# {meta['author']}\n\n{meta['share_url']}\n\n{meta['summary']}\n", encoding="utf-8")
    return folder


def downloads(out_dir: Path) -> list:
    """下载过的视频号，新的在前。"""
    items = []
    for meta_file in out_dir.glob("*/meta.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        folder = meta_file.parent
        items.append({"folder": folder.name, "id": meta.get("id", ""), "share_url": meta.get("share_url", ""),
                      "author": meta.get("author", ""), "description": meta.get("description", ""),
                      "create_time": meta.get("create_time", 0), "downloaded_at": meta.get("downloaded_at", 0),
                      "size": meta.get("size", 0), "summary": meta.get("summary", ""), "summary_error": meta.get("summary_error", ""),
                      "video": (folder / "video.mp4").is_file(), "cover": (folder / "cover.jpg").is_file()})
    return sorted(items, key=lambda x: x["downloaded_at"], reverse=True)


def file_in(out_dir: Path, folder: str, name: str) -> Path:
    """控制台取下载好的视频、封面：只认 out_dir 下一层的文件夹和这两个文件名。"""
    if name not in ("video.mp4", "cover.jpg") or not FOLDER.fullmatch(folder or "") or folder.startswith("."):
        raise YuanbaoError("路径不对")
    path = out_dir / folder / name
    if path.parent.parent != out_dir or not path.is_file():
        raise YuanbaoError("文件不在")
    return path


class Jobs:
    """排队下载，一次一条（元宝、视频号的接口都限频），状态给控制台轮询。
    遇到没登录或登录过期就停下，标成「要登录」；重新登录后 resume() 接着下。"""

    def __init__(self, out_dir: Path, fetch=fetch, cookie=load_cookie):
        self.out_dir, self._fetch, self._cookie = out_dir, fetch, cookie
        self.jobs, self.expired = [], False
        self.lock = threading.Lock()
        self.thread = None

    def add(self, text: str) -> int:
        ids = share_ids(text)
        if not ids:
            raise ValueError("没找到视频号分享链接：在微信里点视频号的「分享 → 复制链接」，再贴进来。")
        with self.lock:
            busy = {j["id"] for j in self.jobs if j["state"] in ("排队", "进行中")}
            fresh = [i for i in ids if i not in busy]
            self.jobs += [{"id": i, "state": "排队", "stage": "", "done": 0, "total": 0, "error": "", "folder": ""} for i in fresh]
            del self.jobs[:-50]
        self._start()
        return len(fresh)

    def resume(self) -> None:
        with self.lock:
            self.expired = False
            for j in self.jobs:
                if j["state"] == "要登录":
                    j.update(state="排队", error="")
        self._start()

    def status(self) -> list:
        with self.lock:
            return [dict(j) for j in reversed(self.jobs)]

    def _start(self) -> None:
        with self.lock:
            if not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()

    def _run(self) -> None:
        while True:
            with self.lock:
                job = next((j for j in self.jobs if j["state"] == "排队"), None)
                if job is None or self.expired:
                    return
                job["state"] = "进行中"

            def progress(stage, done=0, total=0):
                job.update(stage=stage, done=done, total=total)
            try:
                job["folder"] = self._fetch(job["id"], self.out_dir, self._cookie(), progress).name
                job["state"] = "完成"
            except LoginRequired as e:
                with self.lock:
                    self.expired = True
                    for j in self.jobs:
                        if j is job or j["state"] == "排队":
                            j.update(state="要登录", error=str(e))
            except Exception as e:  # 一条失败不影响后面的
                job.update(state="失败", error=str(e) or type(e).__name__)
