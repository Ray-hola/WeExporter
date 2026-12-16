"""GitHub Release 自动检查、后台预下载校验与用户确认后的原子替换重启。

原则：
- 仅在正式打包的 .app（见 can_self_update）中允许下载与替换；源码模式、开发版外壳及 AppTranslocation 一律禁用自更新。
- 后台线程最多做到「下载 + SHA-256 校验 + ditto 解压 + codesign 严格验签 + 内置 Python 冒烟自检」（ready 状态），
  绝不静默替换重启（ad-hoc 构建更新后 macOS TCC 完全磁盘访问权限需用户确认一次，静默重启会中断 24/7 监控）。
- 全部网络、子进程、时钟、环境变量与版本号读取均可注入，便于纯离线确定性单测。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import plistlib
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.parsers.expat import ExpatError

import wechat_pipeline as pipeline
import wechat_privileged
from wechat_records import TAIPEI
import wechat_setup
from wechat_setup import SetupBusy
import wechat_wxapp

RELEASES_API = "https://api.github.com/repos/Ray-hola/WeExporter/releases/latest"
RELEASES_PAGE = "https://github.com/Ray-hola/WeExporter/releases/"
DOWNLOAD_PREFIX = "https://github.com/Ray-hola/WeExporter/releases/download/"
ALLOWED_HOSTS = (
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)
BUNDLE_ID = "io.github.Ray-hola.weexporter".lower()
APP_NAME = "微信监控转发.app"

HERE = Path(__file__).resolve().parent
PRIVILEGED = HERE / "wechat_privileged.py"
TAG_RE = re.compile(r"v?(\d+(?:\.\d+)*)")
ZIP_NAME_RE = re.compile(r"WeExporter-(\d+(?:\.\d+)*)\.zip")

CHECK_INTERVAL = 21600  # 6 小时例行检查
RETRY_BACKOFF = 1800    # 网络错误 / 限流后 30 分钟退避（绝不把失败当成无更新缓存 24 小时）
API_MAX_BYTES = 1 << 20
SHA_MAX_BYTES = 4096
NOTES_MAX_CHARS = 65536
CHUNK = 1 << 20
SMOKE_CODE = "import wechat_cli, Crypto, zstandard, pysilk"

RELAUNCH_SCRIPT = (
    'app_pid="$1"; srv_pid="$2"; app_path="$3"; i=0; '
    'while [ "$i" -lt 100 ]; do '
    'alive=0; '
    '[ -n "$app_pid" ] && kill -0 "$app_pid" 2>/dev/null && alive=1; '
    '[ -n "$srv_pid" ] && kill -0 "$srv_pid" 2>/dev/null && alive=1; '
    '[ "$alive" -eq 0 ] && break; '
    '/bin/sleep 0.1; i=$((i + 1)); '
    'done; '
    'exec /usr/bin/open "$app_path"'
)


class UpdateBusy(SetupBusy):
    """已有检查、下载或安装任务在进行中（控制台映射为 HTTP 409）。"""


class _Canceled(Exception):
    """用户主动取消当前下载。"""


class _UpdateFail(Exception):
    """已知原因的更新失败，携带面向用户的中文说明与后续动作提示。"""

    def __init__(self, message: str, action: str = ""):
        super().__init__(message)
        self.message = message
        self.action = action


class _TccAppMgmtError(Exception):
    """macOS TCC「App 管理」权限拒绝修改应用程序。"""


def _allowed_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" and (u.hostname or "").lower() in ALLOWED_HOSTS


class _GitHubRedirects(urllib.request.HTTPRedirectHandler):
    """重定向只允许跳往 ALLOWED_HOSTS 下的 HTTPS 地址，防止下载被劫持到第三方域名或降级为 HTTP。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _allowed_url(resolved):
            fp.close()
            raise urllib.error.URLError(f"被重定向到不受信任的地址，已拒绝：{resolved[:120]}")
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None:
            for hdr in ("Authorization", "Cookie"):
                new_req.headers.pop(hdr, None)
                new_req.unredirected_hdrs.pop(hdr, None)
        return new_req


def _default_urlopen(req: urllib.request.Request | str, timeout: float = 20):
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if not _allowed_url(url):
        raise urllib.error.URLError(f"拒绝连接白名单之外的地址：{url[:120]}")
    if isinstance(req, str):
        req = urllib.request.Request(req, headers={"User-Agent": "WeExporter"})
    return urllib.request.build_opener(_GitHubRedirects).open(req, timeout=timeout)


def can_self_update(
    app_path: str | None = None,
    project_file: Path | None = None,
    *,
    statvfs_fn=os.statvfs,
) -> bool:
    """严格判定当前进程是否运行在可原地自更新的正式版 .app 包内。"""
    raw = os.environ.get("WEEXPORTER_APP", "") if app_path is None else (app_path or "")
    if not isinstance(raw, str) or not raw or not os.path.isabs(raw) or "/AppTranslocation/" in raw:
        return False
    trimmed = raw.rstrip("/")
    if not trimmed.endswith(".app"):
        return False
    app = Path(trimmed)
    try:
        st = os.lstat(app)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
        resolved_app = app.resolve()
        if "/AppTranslocation/" in str(resolved_app):
            return False
        proj = Path(__file__ if project_file is None else project_file).resolve()
        expected_proj = (resolved_app / "Contents" / "Resources" / "project").resolve()
        if not proj.is_relative_to(expected_proj):
            return False
        plist_path = app / "Contents" / "Info.plist"
        pst = os.lstat(plist_path)
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISREG(pst.st_mode):
            return False
        info = plistlib.loads(plist_path.read_bytes())
        if not isinstance(info, dict) or info.get("CFBundleIdentifier") != BUNDLE_ID:
            return False
        vfs = statvfs_fn(app.parent)
        if vfs.f_flag & getattr(os, "ST_RDONLY", 1):
            return False
    except (OSError, ValueError, ExpatError):
        return False
    return True


def _sh(run, argv: list[str], *, timeout: float = 60, env: dict | None = None) -> subprocess.CompletedProcess:
    kw = {"capture_output": True, "encoding": "utf-8", "errors": "replace", "timeout": timeout}
    if env is not None:
        kw["env"] = env
    try:
        return run(argv, **kw)
    except TypeError:
        kw.pop("env", None)
        return run(argv, **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, -1, "", f"{type(e).__name__}: {e}")


def _why(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or "") + "\n" + (proc.stdout or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return f"（{lines[-1][:160]}）" if lines else ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest().lower()


def _parse_release(data) -> dict | None:
    """校验并提取 GitHub /releases/latest 响应。草稿、预发布、非本项目 Release 页链接一律拒绝。"""
    if not isinstance(data, dict):
        return None
    if data.get("draft") is True or data.get("prerelease") is True:
        return None
    tag = data.get("tag_name")
    url = data.get("html_url")
    m = TAG_RE.fullmatch(tag.strip()) if isinstance(tag, str) else None
    if not m or not isinstance(url, str) or not url.startswith(RELEASES_PAGE):
        return None
    ver = m.group(1)
    notes = data.get("body") if isinstance(data.get("body"), str) else ""
    published_at = data.get("published_at") if isinstance(data.get("published_at"), str) else ""

    zip_name = f"WeExporter-{ver}.zip"
    sha_name = f"WeExporter-{ver}.zip.sha256"
    zip_url, zip_size = "", None
    sha_url, sha_size = "", None
    assets = data.get("assets")
    if isinstance(assets, list):
        for item in assets:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            dl_url = item.get("browser_download_url")
            size = item.get("size")
            if (
                not isinstance(name, str)
                or not isinstance(dl_url, str)
                or not dl_url.startswith(DOWNLOAD_PREFIX)
                or not _allowed_url(dl_url)
                or type(size) is not int
                or size <= 0
            ):
                continue
            if name == zip_name:
                zip_url, zip_size = dl_url, size
            elif name == sha_name and size <= SHA_MAX_BYTES:
                sha_url, sha_size = dl_url, size

    return {
        "version": ver,
        "url": url,
        "zip_url": zip_url,
        "zip_size": zip_size,
        "sha256_url": sha_url,
        "sha256_size": sha_size,
        "notes": notes[:NOTES_MAX_CHARS],
        "published_at": published_at,
    }


def _parse_sha256_text(text: str, version: str) -> str:
    pattern = r"\s*([0-9a-fA-F]{64})\s+\*?WeExporter-" + re.escape(version) + r"\.zip\s*"
    m = re.fullmatch(pattern, text)
    if not m:
        raise _UpdateFail("校验文件（.sha256）格式不正确，已中止更新", "release_page")
    return m.group(1).lower()


class Updater:
    """管理自更新状态机、持久化状态（update-state.json）与更新包目录（updates/）。"""

    def __init__(
        self,
        folder: Path,
        *,
        settings=None,
        setup=None,
        on_before_swap=None,
        on_swap_aborted=None,
        on_relaunch=None,
        privileged=None,
        fetch=None,
        urlopen=None,
        run=subprocess.run,
        popen=subprocess.Popen,
        now=time.time,
        app_env=None,
        version_fn=wechat_setup.app_version,
        project_file: Path | None = None,
        statvfs_fn=os.statvfs,
        relaunch_delay: float = 0.25,
    ):
        self.folder = Path(folder)
        self.state_file = self.folder / "update-state.json"
        self.updates_dir = self.folder / "updates"
        self.settings = settings
        self.setup = setup
        self._on_before_swap = on_before_swap
        self._on_swap_aborted = on_swap_aborted
        self._on_relaunch = on_relaunch
        self._privileged = privileged
        self._fetch = fetch
        self._urlopen = urlopen or _default_urlopen
        self._run = run
        self._popen = popen
        self.now = now
        self._app_env = app_env
        self._version_fn = version_fn
        self._project_file = Path(__file__) if project_file is None else Path(project_file)
        self._statvfs_fn = statvfs_fn
        self._relaunch_delay = relaunch_delay

        self._lock = threading.RLock()
        self._check_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        self._relaunch_timer: threading.Timer | None = None
        self._cancel_event: threading.Event | None = None
        self._active_token: object | None = None
        self._worker_busy = False

        self._state = "idle"
        self._progress: dict[str, int] | None = None
        self._error = ""
        self._error_action = ""
        self._last_error_at: float | None = None

        self._persisted = self._load()
        self._init_on_startup()

    # —— 环境与配置辅助 ——
    def _env(self) -> Mapping[str, str]:
        if self._app_env is None:
            return os.environ
        if callable(self._app_env):
            env = self._app_env()
            return env if isinstance(env, Mapping) else {}
        if isinstance(self._app_env, Mapping):
            return self._app_env
        return {}

    def _bundled(self) -> bool:
        if self._app_env is None:
            return pipeline.bundled()
        return bool(self._env().get("WEEXPORTER_APP"))

    def can_update(self) -> bool:
        app_path = self._env().get("WEEXPORTER_APP", "")
        return can_self_update(app_path=app_path, project_file=self._project_file, statvfs_fn=self._statvfs_fn)

    def _auto_download_enabled(self) -> bool:
        if self.settings is None:
            return True
        try:
            cfg = self.settings.get() if hasattr(self.settings, "get") else self.settings()
            return bool(cfg.get("auto_download_update", True)) if isinstance(cfg, Mapping) else True
        except Exception:
            return True

    def _setup_done(self) -> bool:
        if self.setup is None or not hasattr(self.setup, "done"):
            return False
        try:
            return bool(self.setup.done())
        except Exception:
            return False

    def _clear_setup_appmgmt(self) -> None:
        if self.setup is None:
            return
        if hasattr(self.setup, "clear_appmgmt"):
            try:
                self.setup.clear_appmgmt()
            except Exception:
                pass

    # —— 状态持久化与启动升级检测 ——
    def _load(self) -> dict:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        raw = raw if isinstance(raw, dict) else {}
        checked_at = raw.get("checked_at")
        if not (isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool)):
            checked_at = None
        else:
            checked_at = int(checked_at)
        etag = raw.get("etag") if isinstance(raw.get("etag"), str) else ""
        rel = raw.get("release") if isinstance(raw.get("release"), dict) else None
        vz = raw.get("verified_zip") if isinstance(raw.get("verified_zip"), dict) else None
        last_seen = raw.get("last_seen_version")
        if not isinstance(last_seen, str):
            alt = raw.get("last_seen_app_version")
            last_seen = alt if isinstance(alt, str) else ""
        updated_from = raw.get("updated_from") if isinstance(raw.get("updated_from"), str) and raw.get("updated_from") else None
        return {
            "checked_at": checked_at,
            "etag": etag,
            "release": rel,
            "verified_zip": vz,
            "last_seen_version": last_seen,
            "updated_from": updated_from,
        }

    def _save(self) -> None:
        """原子写入 update-state.json（0600）。调用方需持有 self._lock。"""
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._persisted, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_file)

    def _save_quiet(self) -> None:
        try:
            self._save()
        except OSError:
            pass

    def _clean_updates_dir(self, *, keep_version: str | None = None, cur_ver: str = "") -> None:
        if not self.updates_dir.exists() or self.updates_dir.is_symlink():
            return
        try:
            entries = list(self.updates_dir.iterdir())
        except OSError:
            return
        for p in entries:
            name = p.name
            if name.startswith("stage-") and p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
                continue
            if name.endswith(".part"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            m = ZIP_NAME_RE.fullmatch(name)
            if m:
                zver = m.group(1)
                keep = (keep_version is not None and zver == keep_version) or (
                    keep_version is None and bool(cur_ver) and wechat_wxapp.older(cur_ver, zver)
                )
                if not keep:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _has_valid_ready_zip(self, rel: dict | None) -> bool:
        if not isinstance(rel, dict):
            return False
        vz = self._persisted.get("verified_zip")
        if not isinstance(vz, dict) or vz.get("version") != rel.get("version"):
            return False
        path_str = vz.get("path")
        expected_size = rel.get("zip_size") or vz.get("size")
        if not isinstance(path_str, str) or not path_str:
            return False
        p = Path(path_str)
        try:
            st = os.lstat(p)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False
        if isinstance(expected_size, int) and expected_size > 0 and st.st_size != expected_size:
            return False
        return True

    def _init_on_startup(self) -> None:
        with self._lock:
            cur_ver = self._version_fn()
            old_ver = self._persisted.get("last_seen_version") or ""
            dirty = False

            if old_ver and cur_ver and old_ver != cur_ver:
                self._clean_updates_dir(cur_ver=cur_ver)
                vz = self._persisted.get("verified_zip")
                if isinstance(vz, dict) and not wechat_wxapp.older(cur_ver, str(vz.get("version") or "")):
                    self._persisted["verified_zip"] = None
                self._persisted["updated_from"] = None if self._setup_done() else old_ver
                self._persisted["last_seen_version"] = cur_ver
                self._clear_setup_appmgmt()
                dirty = True
            else:
                self._clean_updates_dir(cur_ver=cur_ver)
                if cur_ver and old_ver != cur_ver:
                    self._persisted["last_seen_version"] = cur_ver
                    dirty = True
                if self._persisted.get("updated_from") and self._setup_done():
                    self._persisted["updated_from"] = None
                    dirty = True

            rel = self._persisted.get("release")
            if isinstance(rel, dict) and isinstance(rel.get("version"), str) and wechat_wxapp.older(cur_ver, rel["version"]):
                if self.can_update() and self._has_valid_ready_zip(rel):
                    self._state = "ready"
                else:
                    if self._persisted.get("verified_zip") is not None and not self._has_valid_ready_zip(rel):
                        self._persisted["verified_zip"] = None
                        dirty = True
                    self._state = "available"
            elif self._persisted.get("checked_at") is not None:
                self._state = "up_to_date"
            else:
                self._state = "idle"

            if dirty:
                self._save_quiet()

    # —— 后台定时循环 ——
    def start(self, every: float = CHECK_INTERVAL) -> None:
        with self._lock:
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return
            self._stop_event.clear()
            delay = min(5.0, max(0.0, float(every)))

            def loop():
                if self._stop_event.wait(delay):
                    return
                while not self._stop_event.is_set():
                    try:
                        self.check(force=False)
                    except Exception:
                        pass
                    if self._stop_event.wait(every):
                        break

            self._loop_thread = threading.Thread(target=loop, name="weexporter-updater", daemon=True)
            self._loop_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            ev = self._cancel_event
            if ev is not None:
                ev.set()
            loop_t = self._loop_thread
            self._loop_thread = None
        if loop_t is not None and loop_t is not threading.current_thread():
            loop_t.join(timeout=2.0)

    # —— 状态快照 ——
    def info(self, cached_only: bool = True, fallback_release: dict | None = None) -> dict:
        if not cached_only:
            with self._lock:
                cold = self._persisted.get("checked_at") is None and fallback_release is None
                busy = self._worker_busy or self._state in ("checking", "downloading", "verifying", "installing", "relaunching")
                in_backoff = self._last_error_at is not None and 0 <= self.now() - self._last_error_at < RETRY_BACKOFF
            if cold and not busy and not in_backoff:
                try:
                    self.check(force=False)
                except Exception:
                    pass

        with self._lock:
            if self._persisted.get("updated_from") and self._setup_done():
                self._persisted["updated_from"] = None
                self._save_quiet()

            cur_ver = self._version_fn()
            bundled = self._bundled()
            can_upd = self.can_update()
            state = self._state
            checked_at = self._persisted.get("checked_at")
            rel = self._persisted.get("release")

            latest = None
            url = None
            size = None
            notes = ""

            if isinstance(rel, dict) and isinstance(rel.get("version"), str) and wechat_wxapp.older(cur_ver, rel["version"]):
                latest = rel["version"]
                url = rel.get("url") or None
                raw_size = rel.get("zip_size")
                size = raw_size if isinstance(raw_size, int) and raw_size > 0 else None
                notes = rel.get("notes") or ""
                if not can_upd and state in ("downloading", "verifying", "ready", "installing", "relaunching"):
                    state = "available"
            else:
                if state in ("available", "ready"):
                    state = "up_to_date" if checked_at is not None else "idle"
                if rel is None and isinstance(fallback_release, dict):
                    fb_ver = fallback_release.get("latest")
                    fb_url = fallback_release.get("url")
                    if (
                        isinstance(fb_ver, str)
                        and fb_ver
                        and isinstance(fb_url, str)
                        and fb_url.startswith(RELEASES_PAGE)
                        and wechat_wxapp.older(cur_ver, fb_ver)
                    ):
                        latest = fb_ver
                        url = fb_url
                        if state in ("idle", "up_to_date"):
                            state = "available"

            progress = dict(self._progress) if isinstance(self._progress, dict) and state == "downloading" else None
            return {
                "version": cur_ver,
                "latest": latest,
                "url": url,
                "bundled": bundled,
                "can_update": can_upd,
                "updated_from": self._persisted.get("updated_from"),
                "update": {
                    "state": state,
                    "checked_at": checked_at,
                    "size": size,
                    "notes": notes,
                    "progress": progress,
                    "error": self._error,
                    "error_action": self._error_action,
                },
            }

    # —— 检查 GitHub Release（含 ETag / 304 与 30 分钟错误退避）——
    def _fetch_release_meta(self, etag: str) -> tuple[int, dict | None, str]:
        if self._fetch is not None:
            try:
                res = self._fetch(RELEASES_API, etag=etag)
            except TypeError:
                res = self._fetch(RELEASES_API)
            if isinstance(res, tuple) and len(res) == 3:
                code, data, new_etag = res
                return int(code), data, (new_etag or "")
            if hasattr(res, "read"):
                with res as r:
                    status = getattr(r, "status", None) or (r.getcode() if hasattr(r, "getcode") else 200)
                    hdr_etag = r.headers.get("ETag", "") if getattr(r, "headers", None) else ""
                    if status == 304:
                        return 304, None, hdr_etag or etag
                    payload = json.loads(r.read(API_MAX_BYTES))
                    return int(status), payload, hdr_etag
            return 200, res, ""

        headers = {"Accept": "application/vnd.github+json", "User-Agent": "WeExporter"}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(RELEASES_API, headers=headers)
        try:
            with self._urlopen(req, timeout=20) as r:
                status = getattr(r, "status", None) or (r.getcode() if hasattr(r, "getcode") else 200)
                hdr_etag = r.headers.get("ETag", "") if getattr(r, "headers", None) else ""
                if status == 304:
                    return 304, None, hdr_etag or etag
                raw = r.read(API_MAX_BYTES + 1)
                if len(raw) > API_MAX_BYTES:
                    raise ValueError("GitHub 响应体积超出上限")
                return int(status), json.loads(raw), hdr_etag
        except urllib.error.HTTPError as e:
            try:
                if e.code == 304:
                    hdr_etag = e.headers.get("ETag", "") if e.headers else ""
                    return 304, None, hdr_etag or etag
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            raise

    def check(self, force: bool = True) -> dict:
        with self._lock:
            if self._worker_busy or self._state in ("checking", "downloading", "verifying", "installing", "relaunching"):
                if force:
                    raise UpdateBusy("更新正在进行中，请稍候")
                return self.info(cached_only=True)
            if not force:
                now = self.now()
                if self._last_error_at is not None and 0 <= now - self._last_error_at < RETRY_BACKOFF:
                    return self.info(cached_only=True)
                checked_at = self._persisted.get("checked_at")
                if checked_at is not None and 0 <= now - checked_at < CHECK_INTERVAL:
                    self._maybe_auto_download()
                    return self.info(cached_only=True)

        if not self._check_lock.acquire(blocking=force):
            return self.info(cached_only=True)
        try:
            with self._lock:
                if self._worker_busy or self._state in ("downloading", "verifying", "installing", "relaunching"):
                    if force:
                        raise UpdateBusy("更新正在进行中，请稍候")
                    return self.info(cached_only=True)
                prev_state = self._state
                etag = self._persisted.get("etag") or ""
                if not etag or (self._persisted.get("checked_at") is None and self._persisted.get("release") is None):
                    etag = ""
                self._state = "checking"
                self._error = ""
                self._error_action = ""

            try:
                status, data, new_etag = self._fetch_release_meta(etag)
            except urllib.error.HTTPError as e:
                with self._lock:
                    self._last_error_at = self.now()
                    if e.code in (403, 429):
                        msg = f"GitHub 接口访问受限（HTTP {e.code}），请稍后再试或前往 Release 页查看"
                    else:
                        msg = f"检查更新失败（HTTP {e.code}），请稍后再试"
                    if prev_state == "ready" and not force:
                        self._state = "ready"
                    else:
                        self._state = "failed"
                        self._error = msg
                        self._error_action = "release_page"
                return self.info(cached_only=True)
            except (OSError, ValueError, http.client.HTTPException):
                with self._lock:
                    self._last_error_at = self.now()
                    if prev_state == "ready" and not force:
                        self._state = "ready"
                    else:
                        self._state = "failed"
                        self._error = "连接 GitHub 检查更新失败，请检查网络后再试"
                        self._error_action = "release_page"
                return self.info(cached_only=True)

            with self._lock:
                cur_ver = self._version_fn()
                if status == 304:
                    self._persisted["checked_at"] = int(self.now())
                    if new_etag:
                        self._persisted["etag"] = new_etag
                    self._last_error_at = None
                    rel = self._persisted.get("release")
                    if isinstance(rel, dict) and isinstance(rel.get("version"), str) and wechat_wxapp.older(cur_ver, rel["version"]):
                        self._state = "ready" if (self.can_update() and self._has_valid_ready_zip(rel)) else "available"
                    else:
                        self._state = "up_to_date"
                    self._save_quiet()
                else:
                    rel = _parse_release(data)
                    if rel is None:
                        self._last_error_at = self.now()
                        if prev_state == "ready" and not force:
                            self._state = "ready"
                        else:
                            self._state = "failed"
                            self._error = "GitHub 返回的版本信息无效，请前往 Release 页查看"
                            self._error_action = "release_page"
                        return self.info(cached_only=True)

                    self._persisted["checked_at"] = int(self.now())
                    self._persisted["etag"] = new_etag or ""
                    self._persisted["release"] = rel
                    self._last_error_at = None
                    if wechat_wxapp.older(cur_ver, rel["version"]):
                        if self.can_update() and self._has_valid_ready_zip(rel):
                            self._state = "ready"
                        else:
                            self._persisted["verified_zip"] = None
                            self._clean_updates_dir(keep_version=rel["version"], cur_ver=cur_ver)
                            self._state = "available"
                    else:
                        self._persisted["verified_zip"] = None
                        self._clean_updates_dir(cur_ver=cur_ver)
                        self._state = "up_to_date"
                    self._save_quiet()

                self._maybe_auto_download()
            return self.info(cached_only=True)
        finally:
            self._check_lock.release()

    def _maybe_auto_download(self) -> None:
        """满足「有新版 + 正式打包环境 + 开启自动下载」时，在后台静默预下载并校验到 ready 状态。"""
        with self._lock:
            if self._worker_busy or self._state != "available":
                return
            if not self.can_update() or not self._auto_download_enabled():
                return
            rel = self._persisted.get("release")
            if not isinstance(rel, dict) or not rel.get("zip_url") or not rel.get("sha256_url") or not rel.get("zip_size"):
                return
            try:
                self.start_download(install=False)
            except (ValueError, UpdateBusy):
                pass

    # —— 下载、校验与暂存五步检查 ——
    def _require_self_update_allowed(self) -> Path:
        raw = self._env().get("WEEXPORTER_APP", "")
        if "/AppTranslocation/" in (raw or ""):
            raise ValueError("当前应用运行在临时隔离目录（AppTranslocation），请先将「微信监控转发.app」拖入「应用程序」文件夹后再更新")
        if not raw:
            raise ValueError("当前为源码或开发模式运行，不支持自动替换应用程序；请使用 git pull 或前往 Release 页下载")
        if not self.can_update():
            raise ValueError("当前运行位置不支持自动更新（可能位于只读磁盘映像或非正式安装包），请移至「应用程序」文件夹或前往 Release 页下载")
        return Path(raw.rstrip("/"))

    def start_download(self, install: bool = False) -> dict:
        self._require_self_update_allowed()
        ready_to_apply = False
        with self._lock:
            if self._worker_busy or self._state in ("checking", "downloading", "verifying", "installing", "relaunching"):
                raise UpdateBusy("更新正在进行中，请稍候")
            cur_ver = self._version_fn()
            rel = self._persisted.get("release")
            if not isinstance(rel, dict) or not isinstance(rel.get("version"), str) or not wechat_wxapp.older(cur_ver, rel["version"]):
                raise ValueError("当前没有可下载的新版本，请先检查更新")
            if not rel.get("zip_url") or not rel.get("sha256_url") or not isinstance(rel.get("zip_size"), int) or rel["zip_size"] <= 0:
                self._state = "failed"
                self._error = "该版本缺少安装包或校验文件，请前往 Release 页手动下载"
                self._error_action = "release_page"
                raise ValueError(self._error)

            if self._state == "ready" and self._has_valid_ready_zip(rel):
                if not install:
                    return self.info(cached_only=True)
                ready_to_apply = True

        if ready_to_apply:
            return self.apply()

        with self._lock:
            if self._worker_busy or self._state in ("checking", "downloading", "verifying", "installing", "relaunching"):
                raise UpdateBusy("更新正在进行中，请稍候")
            rel_copy = dict(self._persisted["release"])
            cancel_ev = threading.Event()
            token = object()
            self._active_token = token
            self._worker_busy = True
            self._cancel_event = cancel_ev
            self._state = "downloading"
            self._progress = {"done": 0, "total": int(rel_copy["zip_size"])}
            self._error = ""
            self._error_action = ""
            t = threading.Thread(
                target=self._download_worker,
                args=(rel_copy, bool(install), cancel_ev, token),
                name="weexporter-update-dl",
                daemon=True,
            )
            self._worker_thread = t
            t.start()
            return self.info(cached_only=True)

    def cancel(self) -> dict:
        with self._lock:
            ev = self._cancel_event
            if ev is not None:
                ev.set()
            if self._state == "downloading":
                self._active_token = None
                self._worker_busy = False
                self._cancel_event = None
                self._progress = None
                self._error = ""
                self._error_action = ""
                cur_ver = self._version_fn()
                rel = self._persisted.get("release")
                if isinstance(rel, dict) and isinstance(rel.get("version"), str) and wechat_wxapp.older(cur_ver, rel["version"]):
                    self._state = "ready" if self._has_valid_ready_zip(rel) else "available"
                else:
                    self._state = "idle"
        if self.updates_dir.exists() and not self.updates_dir.is_symlink():
            for part in self.updates_dir.glob("*.part"):
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
        return self.info(cached_only=True)

    def _open_asset(self, url: str, *, timeout: float):
        if not url.startswith(DOWNLOAD_PREFIX) or not _allowed_url(url):
            raise _UpdateFail("更新包下载地址不在受信任的 GitHub Release 路径下", "release_page")
        req = urllib.request.Request(url, headers={"User-Agent": "WeExporter"})
        return self._urlopen(req, timeout=timeout)

    def _ensure_updates_dir(self) -> None:
        self.updates_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(self.updates_dir)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise _UpdateFail("本地更新缓存目录异常（符号链接或非目录）", "release_page")
        os.chmod(self.updates_dir, 0o700)

    def _stage_and_verify(self, zip_path: Path, target_version: str) -> tuple[Path, Path]:
        """在 updates/ 下新建临时暂存目录，用 ditto -x -k 解压并完成五项严格校验；失败自动清理暂存目录。"""
        stage_dir = Path(tempfile.mkdtemp(prefix="stage-", dir=str(self.updates_dir)))
        os.chmod(stage_dir, 0o700)
        try:
            r = _sh(self._run, ["/usr/bin/ditto", "-x", "-k", str(zip_path), str(stage_dir)], timeout=120)
            if r.returncode != 0:
                raise _UpdateFail("解压更新包失败" + _why(r), "release_page")

            entries = [p for p in stage_dir.iterdir() if p.name != ".DS_Store"]
            staged_app = stage_dir / APP_NAME
            if entries != [staged_app]:
                raise _UpdateFail("更新包目录结构不符合预期（缺少微信监控转发.app）", "release_page")
            ast = os.lstat(staged_app)
            if stat.S_ISLNK(ast.st_mode) or not stat.S_ISDIR(ast.st_mode):
                raise _UpdateFail("更新包内的应用程序不是真实目录", "release_page")

            rq = _sh(self._run, ["/usr/bin/xattr", "-drs", "com.apple.quarantine", str(staged_app)], timeout=30)
            if rq.returncode != 0:
                raise _UpdateFail("清除安装包隔离属性失败" + _why(rq), "release_page")

            plist_path = staged_app / "Contents" / "Info.plist"
            try:
                pst = os.lstat(plist_path)
                if stat.S_ISLNK(pst.st_mode) or not stat.S_ISREG(pst.st_mode):
                    raise ValueError("Info.plist 不是普通文件")
                info = plistlib.loads(plist_path.read_bytes())
            except (OSError, ValueError, ExpatError) as e:
                raise _UpdateFail(f"读取更新包 Info.plist 失败（{e}）", "release_page") from e
            if not isinstance(info, dict) or info.get("CFBundleIdentifier") != BUNDLE_ID:
                raise _UpdateFail("更新包应用标识（CFBundleIdentifier）不匹配", "release_page")
            plist_ver = info.get("CFBundleShortVersionString")
            if not isinstance(plist_ver, str) or plist_ver != target_version:
                raise _UpdateFail(f"更新包版本号（{plist_ver!r}）与目标版本（{target_version}）不一致", "release_page")

            macos_bin = staged_app / "Contents" / "MacOS" / "WechatMonitor"
            py_bin = staged_app / "Contents" / "Resources" / "python" / "bin" / "python3"
            for exe, label in ((macos_bin, "主程序"), (py_bin, "内置 Python")):
                if not exe.is_file() or not os.access(exe, os.X_OK):
                    raise _UpdateFail(f"更新包缺少可执行文件（{label}）", "release_page")
                rl = _sh(self._run, ["/usr/bin/lipo", "-archs", str(exe)], timeout=20)
                archs = (rl.stdout or "").split()
                if rl.returncode != 0 or platform.machine() not in archs:
                    raise _UpdateFail(f"更新包{label}不支持当前芯片架构（{platform.machine()}）", "release_page")

            rc = _sh(self._run, ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_app)], timeout=120)
            if rc.returncode != 0:
                raise _UpdateFail("更新包代码签名校验未通过" + _why(rc), "release_page")

            smoke_home = stage_dir / ".smoke-home"
            smoke_home.mkdir(mode=0o700)
            smoke_env = {
                "HOME": str(smoke_home),
                "SSL_CERT_FILE": "/etc/ssl/cert.pem",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PATH": "/usr/bin:/bin",
            }
            rs = _sh(self._run, [str(py_bin), "-I", "-B", "-c", SMOKE_CODE], timeout=30, env=smoke_env)
            if rs.returncode != 0:
                raise _UpdateFail("更新包内置运行环境自检未通过" + _why(rs), "release_page")
            return stage_dir, staged_app
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    def _download_worker(self, rel: dict, install: bool, cancel_ev: threading.Event, token: object) -> None:
        ver = rel["version"]
        zip_size = int(rel["zip_size"])
        zip_path = self.updates_dir / f"WeExporter-{ver}.zip"
        part_path = self.updates_dir / f"WeExporter-{ver}.zip.{id(token)}.part"
        stage_dir: Path | None = None
        handed_to_install = False

        try:
            self._ensure_updates_dir()
            if cancel_ev.is_set():
                raise _Canceled()

            try:
                with self._open_asset(rel["sha256_url"], timeout=20) as r:
                    sha_raw = r.read(SHA_MAX_BYTES + 1)
            except (OSError, http.client.HTTPException) as e:
                raise _UpdateFail(f"下载校验文件失败（{e}）", "release_page") from e
            if len(sha_raw) > SHA_MAX_BYTES:
                raise _UpdateFail("校验文件体积异常，已中止更新", "release_page")
            expected_sha = _parse_sha256_text(sha_raw.decode("utf-8", "replace"), ver)

            if cancel_ev.is_set():
                raise _Canceled()

            # 若磁盘上已有大小与 SHA-256 完全一致的包，直接复用，免去重复下载
            cache_hit = False
            if zip_path.is_file() and not zip_path.is_symlink():
                try:
                    if zip_path.stat().st_size == zip_size and _sha256_file(zip_path) == expected_sha:
                        cache_hit = True
                    else:
                        zip_path.unlink(missing_ok=True)
                except OSError:
                    zip_path.unlink(missing_ok=True)

            if not cache_hit:
                self._clean_updates_dir(keep_version=None, cur_ver="")
                got = 0
                sha = hashlib.sha256()
                try:
                    fd = os.open(part_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as out_f, self._open_asset(rel["zip_url"], timeout=60) as resp:
                        while True:
                            if cancel_ev.is_set():
                                raise _Canceled()
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            if cancel_ev.is_set():
                                raise _Canceled()
                            got += len(chunk)
                            if got > zip_size:
                                raise _UpdateFail("下载文件大小超出预期，已中止并清理", "release_page")
                            out_f.write(chunk)
                            sha.update(chunk)
                            with self._lock:
                                if self._active_token is token:
                                    self._progress = {"done": got, "total": zip_size}
                    if cancel_ev.is_set():
                        raise _Canceled()
                    if got != zip_size:
                        raise _UpdateFail(f"下载文件不完整（收到 {got:,} 字节，应为 {zip_size:,} 字节）", "release_page")
                    if sha.hexdigest().lower() != expected_sha:
                        raise _UpdateFail("安装包 SHA-256 校验不一致，文件可能已损坏", "release_page")
                    os.chmod(part_path, 0o600)
                    os.replace(part_path, zip_path)
                except (OSError, http.client.HTTPException) as e:
                    if isinstance(e, _UpdateFail):
                        raise
                    raise _UpdateFail(f"下载更新包失败（{e}）", "release_page") from e
                finally:
                    try:
                        part_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            with self._lock:
                if cancel_ev.is_set() or self._active_token is not token:
                    raise _Canceled()
                self._state = "verifying"
                self._progress = None

            try:
                stage_dir, staged_app = self._stage_and_verify(zip_path, ver)
            except _UpdateFail:
                if not cache_hit:
                    try:
                        zip_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

            with self._lock:
                if self._active_token is not token:
                    raise _Canceled()
                self._persisted["verified_zip"] = {
                    "version": ver,
                    "sha256": expected_sha,
                    "size": zip_size,
                    "path": str(zip_path),
                }
                self._save_quiet()

            if not install:
                shutil.rmtree(stage_dir, ignore_errors=True)
                stage_dir = None
                with self._lock:
                    if self._active_token is token:
                        self._state = "ready"
                        self._progress = None
                        self._error = ""
                        self._error_action = ""
                return

            handed_to_install = True
            self._perform_install(stage_dir, staged_app, zip_path, ver, token=token)
            stage_dir = None
        except _Canceled:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                if self._active_token is token:
                    self._progress = None
                    cur_ver = self._version_fn()
                    cur_rel = self._persisted.get("release")
                    if isinstance(cur_rel, dict) and isinstance(cur_rel.get("version"), str) and wechat_wxapp.older(cur_ver, cur_rel["version"]):
                        self._state = "ready" if self._has_valid_ready_zip(cur_rel) else "available"
                    else:
                        self._state = "idle"
        except _UpdateFail as e:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                if self._active_token is token:
                    self._progress = None
                    self._state = "failed"
                    self._error = e.message
                    self._error_action = e.action or "release_page"
        except Exception as e:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                if self._active_token is token:
                    self._progress = None
                    self._state = "failed"
                    self._error = f"更新准备出错：{type(e).__name__}"
                    self._error_action = "release_page"
        finally:
            if not handed_to_install:
                with self._lock:
                    if self._active_token is token:
                        self._active_token = None
                        self._worker_busy = False
                        if self._cancel_event is cancel_ev:
                            self._cancel_event = None

    # —— 安装已就绪更新、原子互换与独立进程重启 ——
    def apply(self) -> dict:
        self._require_self_update_allowed()
        with self._lock:
            if self._worker_busy or self._state in ("checking", "downloading", "verifying", "installing", "relaunching"):
                raise UpdateBusy("更新正在进行中，请稍候")
            cur_ver = self._version_fn()
            rel = self._persisted.get("release")
            vz = self._persisted.get("verified_zip")
            if (
                self._state != "ready"
                or not isinstance(rel, dict)
                or not isinstance(vz, dict)
                or not wechat_wxapp.older(cur_ver, str(rel.get("version") or ""))
                or not self._has_valid_ready_zip(rel)
            ):
                raise ValueError("新版本尚未下载就绪，请先下载更新")

            ver = str(rel["version"])
            zip_path = Path(vz["path"])
            expected_sha = str(vz.get("sha256") or "").lower()
            token = object()
            self._active_token = token
            self._worker_busy = True
            self._state = "verifying"
            self._progress = None
            self._error = ""
            self._error_action = ""

        stage_dir: Path | None = None
        try:
            self._ensure_updates_dir()
            if not expected_sha or _sha256_file(zip_path) != expected_sha:
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError:
                    pass
                with self._lock:
                    self._persisted["verified_zip"] = None
                    self._save_quiet()
                raise _UpdateFail("本地更新包校验不一致（可能已被修改或损坏），请重新下载", "release_page")
            stage_dir, staged_app = self._stage_and_verify(zip_path, ver)
        except _UpdateFail as e:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                self._active_token = None
                self._worker_busy = False
                self._state = "failed"
                self._error = e.message
                self._error_action = e.action or "release_page"
            return self.info(cached_only=True)
        except Exception as e:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                self._active_token = None
                self._worker_busy = False
                self._state = "failed"
                self._error = f"校验本地更新包出错：{type(e).__name__}"
                self._error_action = "release_page"
            return self.info(cached_only=True)

        self._perform_install(stage_dir, staged_app, zip_path, ver, token=token)
        return self.info(cached_only=True)

    def _move_to_trash(self, backup: Path, old_ver: str) -> None:
        trash = Path.home() / ".Trash"
        try:
            trash.mkdir(parents=True, exist_ok=True)
            tst = os.lstat(trash)
            if stat.S_ISLNK(tst.st_mode) or not stat.S_ISDIR(tst.st_mode):
                raise OSError("Trash is not a directory")
            stamp = datetime.now(TAIPEI).strftime("%Y-%m-%d %H%M%S")
            target = wechat_privileged._unique_trash_target(trash, f"微信监控转发 {old_ver or '未知'} {stamp}")
            os.rename(backup, target)
        except OSError:
            shutil.rmtree(backup, ignore_errors=True)

    def _swap_user_writable(self, staged_app: Path, dest: Path, old_ver: str) -> bool:
        """用户可写快速路径：不弹密码框，在 dest.parent 内做两次同卷原子 rename（第 2 次失败当场回滚）。
        返回 True 表示已完成替换；返回 False 表示因目录无写权限或非当前用户所有，需走管理员提权回退。"""
        uid = os.getuid()
        dest_st = os.lstat(dest)
        if dest_st.st_uid != uid:
            return False

        holder: Path | None = None
        try:
            holder = Path(tempfile.mkdtemp(prefix=wechat_privileged.SELF_STAGING_PREFIX, dir=str(dest.parent)))
        except PermissionError as e:
            if e.errno == errno.EPERM:
                raise _TccAppMgmtError() from e
            return False

        in_parent_app = holder / dest.name
        backup = holder / "old.app"
        try:
            r = _sh(self._run, ["/usr/bin/ditto", str(staged_app), str(in_parent_app)], timeout=120)
            if r.returncode != 0:
                combined = (r.stderr or "") + "\n" + (r.stdout or "")
                if "Operation not permitted" in combined:
                    raise _TccAppMgmtError()
                if "Permission denied" in combined:
                    return False
                raise _UpdateFail("复制新版本到应用程序目录失败" + _why(r), "release_page")

            _sh(self._run, ["/usr/bin/xattr", "-drs", "com.apple.quarantine", str(in_parent_app)], timeout=30)

            try:
                os.rename(dest, backup)
            except PermissionError as e:
                if e.errno == errno.EACCES:
                    return False
                if e.errno == errno.EPERM:
                    raise _TccAppMgmtError() from e
                raise

            try:
                os.rename(in_parent_app, dest)
            except BaseException as e:
                if not os.path.lexists(dest) and os.path.lexists(backup):
                    try:
                        os.rename(backup, dest)
                    except OSError:
                        pass
                if isinstance(e, PermissionError) and e.errno == errno.EPERM:
                    raise _TccAppMgmtError() from e
                raise _UpdateFail(f"替换应用程序失败，已自动恢复原版本（{e}）", "release_page") from e

            self._move_to_trash(backup, old_ver)
            return True
        finally:
            if holder is not None:
                shutil.rmtree(holder, ignore_errors=True)

    def _swap_privileged(self, staged_app: Path, dest: Path, new_ver: str) -> None:
        owner = pwd.getpwuid(os.getuid()).pw_name
        trash = Path.home() / ".Trash"
        try:
            trash.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        log_path = self.updates_dir / "replace-self.log"
        if log_path.is_symlink():
            raise _UpdateFail("提权更新日志路径异常（符号链接）", "release_page")
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)

        cmd = shlex.join([
            sys.executable,
            "-I",
            str(PRIVILEGED),
            "replace-self",
            str(staged_app),
            str(dest),
            str(trash),
            owner,
        ])
        prompt = f"微信监控转发要更新到 {new_ver} 版"
        code = (self._privileged or pipeline.run_privileged)(cmd, log_path, prompt)
        if code != 0:
            try:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                log_text = ""
            if "Operation not permitted" in log_text:
                raise _TccAppMgmtError()
            lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()]
            detail = f"：{lines[-1][:160]}" if lines else f"（退出码 {code}）"
            raise _UpdateFail("替换应用程序失败" + detail, "release_page")

    def _spawn_relauncher(self, dest: Path) -> None:
        srv_pid = os.getpid()
        raw_app_pid = (self._env().get("WEEXPORTER_APP_PID") or "").strip()
        app_pid = raw_app_pid if raw_app_pid.isdigit() and int(raw_app_pid) > 1 else ""
        self._popen(
            ["/bin/sh", "-c", RELAUNCH_SCRIPT, "relaunch", app_pid, str(srv_pid), str(dest)],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            close_fds=True,
        )

    def _perform_install(self, stage_dir: Path, staged_app: Path, zip_path: Path, new_ver: str, *, token: object | None = None) -> None:
        swap_paused = False
        succeeded = False
        try:
            dest = self._require_self_update_allowed()
            if dest.name != APP_NAME:
                raise _UpdateFail(f"当前应用程序名称不是 {APP_NAME}，不支持自动替换", "release_page")
            try:
                wechat_privileged.check_bundle_tree(dest, os.getuid(), label="当前应用", verb="更新")
            except ValueError as e:
                raise _UpdateFail(str(e), "release_page") from e

            with self._lock:
                self._state = "installing"
                self._progress = None
                self._error = ""
                self._error_action = ""

            old_ver = self._version_fn()
            if self._on_before_swap is not None:
                self._on_before_swap()
                swap_paused = True

            if not self._swap_user_writable(staged_app, dest, old_ver):
                self._swap_privileged(staged_app, dest, new_ver)

            # 替换已落盘：清理更新包、启动独立 PID 等待重启脚本，并在 0.25s 后触发退出回调
            try:
                zip_path.unlink(missing_ok=True)
            except OSError:
                pass
            shutil.rmtree(stage_dir, ignore_errors=True)
            self._spawn_relauncher(dest)

            with self._lock:
                self._persisted["verified_zip"] = None
                self._save_quiet()
                self._state = "relaunching"
                self._progress = None
                self._error = ""
                self._error_action = ""
                if self._on_relaunch is not None:
                    timer = threading.Timer(self._relaunch_delay, self._on_relaunch)
                    timer.daemon = True
                    timer.start()
                    self._relaunch_timer = timer
            succeeded = True
        except pipeline.PipelineError as e:
            if swap_paused and self._on_swap_aborted is not None:
                try:
                    self._on_swap_aborted()
                except Exception:
                    pass
            shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                if str(e) == "已取消":
                    self._state = "ready"
                    self._error = "已取消输入密码，当前版本继续运行；随时可再点「重启并更新」"
                    self._error_action = ""
                else:
                    self._state = "failed"
                    self._error = str(e) or "弹出系统管理员密码框失败"
                    self._error_action = "release_page"
        except _TccAppMgmtError:
            if swap_paused and self._on_swap_aborted is not None:
                try:
                    self._on_swap_aborted()
                except Exception:
                    pass
            shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                self._state = "failed"
                self._error = "macOS「App 管理」权限未允许替换应用程序，请在系统设置中开启「微信监控转发」后再试"
                self._error_action = "appmgmt"
        except _UpdateFail as e:
            if swap_paused and self._on_swap_aborted is not None:
                try:
                    self._on_swap_aborted()
                except Exception:
                    pass
            shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                self._state = "failed"
                self._error = e.message
                self._error_action = e.action or "release_page"
        except Exception as e:
            if swap_paused and self._on_swap_aborted is not None:
                try:
                    self._on_swap_aborted()
                except Exception:
                    pass
            shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                self._state = "failed"
                self._error = f"安装更新出错：{type(e).__name__}"
                self._error_action = "release_page"
        finally:
            if not succeeded:
                shutil.rmtree(stage_dir, ignore_errors=True)
                with self._lock:
                    if token is None or self._active_token is token:
                        self._active_token = None
                        self._worker_busy = False
                        self._cancel_event = None
