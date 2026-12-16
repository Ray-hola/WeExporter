"""视频号分享链接 → 视频、封面、元数据。控制台的「视频号」页用。

聊天记录里的视频号消息没有分享链接（只有 objectId），要在微信里点「分享 → 复制链接」贴进来。
解析：带元宝网页端的登录态请求元宝的「解析视频号链接」，拿到临时凭据，再向视频号公开预览页的接口
换出可直接播放的 mp4 地址（不加密）。思路来自 ltaoo/wx_channels_download 和 ythx-101/sph-download（MIT）。
不做总结：元宝网页端的对话接口要带腾讯的设备签名（X-Uskey）、还查自动化，脚本发的消息一律回「服务繁忙」，不去绕。
这些都是元宝、视频号网页端自己用的接口，不是公开 API，随时可能变。

登录态是元宝网页端的 Cookie，要有 hy_user、hy_token（hy_user 以 a_ 开头的是匿名访客，不算登录），
存在 ~/.wechat-cli/yuanbao.cookie（权限 600）。菜单栏 app 的「登录元宝」窗口登录后自动写进来。
"""
from __future__ import annotations

import copy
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
MAX_VIDEO = 1024 * 1024 * 1024
RETRY_WAIT = 1  # 秒，连接断掉后第 n 次重试前等 n 倍
AUTH_CODES = {"20000", "20001", "401", "1001", "20036"}  # 元宝表示「没登录 / 登录过期」的业务码
SHARE_ID = re.compile(r"weixin\.qq\.com/sph/([A-Za-z0-9_-]{4,40})|finder-preview/pages/sph\?[^#\s]*?\bid=([A-Za-z0-9_-]{4,40})")
FOLDER = re.compile(r"[^/\\\x00]{1,120}")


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


def _open(req, timeout: int):
    """urlopen，连上之前就断掉（本机走代理，偶尔握手断开）再试，最多 3 次。
    这时请求还没交给服务器，重试不会重复提交；服务器回了错误（HTTPError）不重试。"""
    for attempt in range(3):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError:
            if attempt == 2:
                raise
            time.sleep(RETRY_WAIT * (attempt + 1))


def _post(url: str, payload: dict, headers: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with _open(req, timeout) as r:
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
    except (urllib.error.URLError, OSError) as e:
        raise YuanbaoError(f"连不上元宝（{type(getattr(e, 'reason', e)).__name__}）") from None
    except ValueError:
        raise YuanbaoError("元宝的回复不是 JSON（接口可能变了）") from None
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
    """可直接下载的 mp4 地址（有时效，拿到就下）。"""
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
    return url


def download(url: str, path: Path, progress=lambda done, total: None, referer: str = PREVIEW + "/") -> int:
    """流式下载；先写 .part，确认开头是 mp4 再改名。返回字节数。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": referer})
    part = path.with_name(path.name + ".part")
    done = 0
    try:
        with _open(req, 60) as r, open(part, "wb") as f:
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


# ---------- 微信里转发给「元宝」后的回复 ----------
# 在微信里把视频号（或文章）转发给联系人「元宝」，元宝回一张链接卡片 yb.tencent.com/wx/ct/f/<编号>，
# 点开是这段对话的公开页（Next.js，__NEXT_DATA__ 里一层层 JSON 字符串）：有被问的视频号和元宝的回答。
# 不用登录，也不经过元宝网页端那个要设备签名的对话接口。视频号的 exportId 在这里拿得到，但没有临时凭据，换不出视频。

REPLY_URL = re.compile(r"https://yb\.tencent\.com/wx/ct/f/[A-Za-z0-9_-]{6,80}")
WX_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
         "Mobile/15E148 MicroMessenger/8.0.50")


def _turns(node, out: list) -> None:
    """页面数据里所有的对话轮（带 speaker 和 speechesV2 的对象）；嵌着的 JSON 字符串也拆开找。"""
    if isinstance(node, dict):
        if "speaker" in node and "speechesV2" in node:
            out.append(node)
        for v in node.values():
            _turns(v, out)
    elif isinstance(node, list):
        for v in node:
            _turns(v, out)
    elif isinstance(node, str) and node[:1] in "{[" and len(node) > 2:
        try:
            _turns(json.loads(node), out)
        except ValueError:
            pass


def reply_page(url: str) -> dict:
    """{"url", "answer": 元宝的回答, "channels": [被问的视频号]}。答案还没出来时 answer 为空。"""
    if not REPLY_URL.fullmatch(url or ""):
        raise YuanbaoError("不是元宝的回复链接")
    try:
        with _open(urllib.request.Request(url, headers={"User-Agent": WX_UA}), 20) as r:
            page = r.read(4_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise YuanbaoError(f"元宝回复页打不开（HTTP {e.code}）") from None
    except (urllib.error.URLError, OSError) as e:
        raise YuanbaoError(f"连不上元宝（{type(getattr(e, 'reason', e)).__name__}）") from None
    found = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not found:
        raise YuanbaoError("元宝回复页的格式变了")
    turns = []
    try:
        _turns(json.loads(found.group(1)), turns)
    except ValueError:
        raise YuanbaoError("元宝回复页的格式变了") from None
    blocks = lambda human: [b for t in turns if (t.get("speaker") == "human") == human
                            for s in t.get("speechesV2") or [] for b in s.get("content") or [] if isinstance(b, dict)]
    answer = list(dict.fromkeys(b["msg"].strip() for b in blocks(False) if b.get("type") == "text" and (b.get("msg") or "").strip()))
    feeds = {}
    for b in blocks(True):
        if b.get("type") == "finderFeed" and (b.get("exportId") or b.get("wxExportId")):
            eid = b.get("exportId") or b.get("wxExportId")
            feeds.setdefault(eid, {"export_id": eid, "author": b.get("author") or "", "description": b.get("content") or "",
                                   "duration": b.get("duration") or 0, "cover_url": b.get("coverUrl") or ""})
    return {"url": url, "answer": "\n\n".join(answer), "channels": list(feeds.values())}


# ---------- 一条链接走完全程 ----------

def folder_name(meta: dict) -> str:
    day = datetime.fromtimestamp(meta["create_time"]).strftime("%Y-%m-%d") if meta.get("create_time") else "未知日期"
    author = re.sub(r'[\\/:*?"<>|\s.]+', "_", meta.get("author") or "").strip("_")[:24] or "视频号"
    return f"{day}_{author}_{meta['id']}"


_DOWNLOADS_LOCK = threading.Lock()
_DOWNLOADS_CACHE: dict[Path, tuple[tuple, list[dict]]] = {}


def invalidate_downloads_cache(out_dir: Path | None = None) -> None:
    """下载完成或目录变更时主动清掉 downloads 缓存。"""
    with _DOWNLOADS_LOCK:
        if out_dir is None:
            _DOWNLOADS_CACHE.clear()
        else:
            _DOWNLOADS_CACHE.pop(Path(out_dir), None)


def _downloads_sig(out_dir: Path) -> tuple | None:
    try:
        top = os.stat(out_dir)
    except OSError:
        return None
    subs = []
    try:
        with os.scandir(out_dir) as it:
            for e in it:
                if e.is_dir():
                    try:
                        mst = os.stat(os.path.join(e.path, "meta.json"))
                        subs.append((e.name, e.stat().st_mtime_ns, mst.st_mtime_ns, mst.st_size))
                    except OSError:
                        continue
    except OSError:
        return None
    subs.sort()
    return (top.st_mtime_ns, tuple(subs))


def fetch(short_id: str, out_dir: Path, cookie: str, progress=lambda stage, done=0, total=0: None) -> Path:
    """解析、下载视频和封面，存进 out_dir/<日期_作者_短码>/。已经下过的不重下，也不再找元宝。"""
    progress("读取视频信息")
    meta = public_meta(short_id)
    folder = out_dir / folder_name(meta)
    meta_file = folder / "meta.json"
    old = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    meta = {**old, **meta}
    video = folder / "video.mp4"
    if not video.is_file():
        progress("请元宝解析")
        url = video_url(short_id, cookie)
        folder.mkdir(parents=True, exist_ok=True)  # 解析成功再建，要登录时不留空文件夹
        download(url, video, lambda done, total: progress("下载视频", done, total))
    if meta.get("cover_url") and not (folder / "cover.jpg").is_file():
        try:
            download(meta["cover_url"], folder / "cover.jpg")
        except (OSError, YuanbaoError):
            pass
    meta.update(size=video.stat().st_size, downloaded_at=old.get("downloaded_at") or int(time.time()))
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    invalidate_downloads_cache(out_dir)
    return folder


def downloads(out_dir: Path) -> list:
    """下载过的视频号，新的在前（按目录与各子项 meta.json 的 mtime_ns 缓存）。"""
    out_dir = Path(out_dir)
    sig = _downloads_sig(out_dir)
    if sig is None:
        return []
    with _DOWNLOADS_LOCK:
        cached = _DOWNLOADS_CACHE.get(out_dir)
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])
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
                      "size": meta.get("size", 0),
                      "video": (folder / "video.mp4").is_file(), "cover": (folder / "cover.jpg").is_file()})
    res = sorted(items, key=lambda x: x["downloaded_at"], reverse=True)
    with _DOWNLOADS_LOCK:
        if len(_DOWNLOADS_CACHE) >= 16:
            _DOWNLOADS_CACHE.clear()
        _DOWNLOADS_CACHE[out_dir] = (sig, copy.deepcopy(res))
    return res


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
    遇到没登录或登录过期就停下，标成「要登录」；重新登录后 resume() 接着下。
    out_dir 随时可以改（设置里换了存放位置），正在下的这条不受影响，下一条起存到新位置。"""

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
                target_dir = self.out_dir
                job["folder"] = self._fetch(job["id"], target_dir, self._cookie(), progress).name
                job["state"] = "完成"
                invalidate_downloads_cache(target_dir)
            except LoginRequired as e:
                with self.lock:
                    self.expired = True
                    for j in self.jobs:
                        if j is job or j["state"] == "排队":
                            j.update(state="要登录", error=str(e))
            except Exception as e:  # 一条失败不影响后面的
                job.update(state="失败", error=str(e) or type(e).__name__)
