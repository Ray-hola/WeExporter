"""GitHub Release 自更新后端（wechat_updater）纯离线单测。

覆盖：can_self_update 严格边界、ETag 304、GitHub 403/断网 30 分钟退避（绝不缓存 24h None）、
重定向域名白名单、.sha256 与字节大小校验、下载取消、ditto/xattr/Info.plist/lipo/codesign/内置 Python 自检拦截、
后台自动下载停在 ready 绝不静默重启、用户可写目录两步原子 rename 与第 2 步失败瞬间回滚、EACCES 回退 replace-self、
密码框取消（-128）保留 ready 与恢复监控、TCC EPERM 标记 error_action=appmgmt、源码模式与 AppTranslocation 拦截、
独立 PID 等待重启器及升级后启动清理与 updated_from 生命周期。

用法：.venv/bin/python tests/test_updater.py
"""
from __future__ import annotations

import email.message
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import plistlib
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})
os.environ.pop("WEEXPORTER_APP", None)

import wechat_pipeline as pipeline
from wechat_settings import Settings
import wechat_setup as S
import wechat_updater as U

LEAKED: list[str] = []
threading.excepthook = lambda args: LEAKED.append(repr(args.exc_value))

T0 = 1797390000
MACHINE = platform.machine()
OWNER = pwd.getpwuid(os.getuid()).pw_name
REL_URL_120 = "https://github.com/Ray-hola/WeExporter/releases/tag/v1.2.0"
ZIP_URL_120 = "https://github.com/Ray-hola/WeExporter/releases/download/v1.2.0/WeExporter-1.2.0.zip"
SHA_URL_120 = "https://github.com/Ray-hola/WeExporter/releases/download/v1.2.0/WeExporter-1.2.0.zip.sha256"


class Clock:
    def __init__(self, t: float = T0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


class FakeResp:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict | None = None, chunk_gate: threading.Event | None = None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}
        self._gate = chunk_gate
        self._reads = 0

    def getcode(self) -> int:
        return self.status

    def read(self, n: int = -1) -> bytes:
        self._reads += 1
        if self._gate is not None and self._reads >= 2:
            self._gate.wait(5.0)
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_installed_bundle(
    parent: Path,
    *,
    version: str = "1.0.0",
    bundle_id: str = U.BUNDLE_ID,
    name: str = U.APP_NAME,
    marker: str = "v1.0.0",
) -> tuple[Path, Path]:
    """构造一个结构完整的假正式版 .app，返回 (app_path, project_file)。"""
    app = parent / name
    proj_dir = app / "Contents" / "Resources" / "project"
    macos_dir = app / "Contents" / "MacOS"
    py_bin_dir = app / "Contents" / "Resources" / "python" / "bin"
    for d in (proj_dir, macos_dir, py_bin_dir):
        d.mkdir(parents=True, exist_ok=True)
    with open(app / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version}, f)
    proj_file = proj_dir / "wechat_updater.py"
    proj_file.write_text("# bundled\n", encoding="utf-8")
    (app / "Contents" / "marker").write_text(marker, encoding="utf-8")
    for exe in (macos_dir / "WechatMonitor", py_bin_dir / "python3"):
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
    return app, proj_file


def make_zip_payload(content: bytes = b"PK\x03\x04fake-weexporter-1.2.0-" + b"x" * 2048, ver: str = "1.2.0") -> tuple[bytes, bytes, str]:
    digest = hashlib.sha256(content).hexdigest()
    sha_file = f"{digest}  WeExporter-{ver}.zip\n".encode("utf-8")
    return content, sha_file, digest


def release_json(
    ver: str = "1.2.0",
    zip_size: int = 2078,
    *,
    draft: bool = False,
    prerelease: bool = False,
    notes: str = "## 更新说明\n- 支持自动更新",
    zip_url: str | None = None,
    sha_url: str | None = None,
) -> dict:
    zurl = ZIP_URL_120 if zip_url is None else zip_url
    surl = SHA_URL_120 if sha_url is None else sha_url
    return {
        "tag_name": f"v{ver}",
        "html_url": f"https://github.com/Ray-hola/WeExporter/releases/tag/v{ver}",
        "draft": draft,
        "prerelease": prerelease,
        "body": notes,
        "published_at": "2026-12-15T08:00:00Z",
        "assets": [
            {"name": f"WeExporter-{ver}.zip", "browser_download_url": zurl, "size": zip_size},
            {"name": f"WeExporter-{ver}.zip.sha256", "browser_download_url": surl, "size": 87},
        ],
    }


class FakeRunner:
    """拦截 ditto / xattr / lipo / codesign / 内置 python3 的纯离线替身。"""

    def __init__(
        self,
        *,
        staged_ver: str = "1.2.0",
        staged_bundle_id: str = U.BUNDLE_ID,
        staged_marker: str = "v1.2.0",
        extra_top_file: bool = False,
        ditto_rc: int = 0,
        xattr_rc: int = 0,
        lipo_archs: str = f"x86_64 {MACHINE}",
        codesign_rc: int = 0,
        smoke_rc: int = 0,
        copy_err: str = "",
    ):
        self.staged_ver = staged_ver
        self.staged_bundle_id = staged_bundle_id
        self.staged_marker = staged_marker
        self.extra_top_file = extra_top_file
        self.ditto_rc = ditto_rc
        self.xattr_rc = xattr_rc
        self.lipo_archs = lipo_archs
        self.codesign_rc = codesign_rc
        self.smoke_rc = smoke_rc
        self.copy_err = copy_err
        self.calls: list[list[str]] = []
        self.envs: list[dict | None] = []

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        self.envs.append(kw.get("env"))
        if argv[:3] == ["/usr/bin/ditto", "-x", "-k"]:
            if self.ditto_rc != 0:
                return subprocess.CompletedProcess(argv, self.ditto_rc, "", "ditto: corrupt archive")
            stage_dir = Path(argv[4])
            make_installed_bundle(
                stage_dir,
                version=self.staged_ver,
                bundle_id=self.staged_bundle_id,
                marker=self.staged_marker,
            )
            if self.extra_top_file:
                (stage_dir / "unexpected.txt").write_text("bad", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "/usr/bin/ditto" and len(argv) == 3:
            if self.copy_err:
                return subprocess.CompletedProcess(argv, 1, "", self.copy_err)
            shutil.copytree(argv[1], argv[2])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["/usr/bin/xattr", "-drs", "com.apple.quarantine"]:
            return subprocess.CompletedProcess(argv, self.xattr_rc, "", "xattr error" if self.xattr_rc else "")
        if argv[:2] == ["/usr/bin/lipo", "-archs"]:
            return subprocess.CompletedProcess(argv, 0, self.lipo_archs + "\n", "")
        if argv[:4] == ["/usr/bin/codesign", "--verify", "--deep", "--strict"]:
            return subprocess.CompletedProcess(argv, self.codesign_rc, "", "code has no resources" if self.codesign_rc else "")
        if len(argv) == 5 and argv[1:5] == ["-I", "-B", "-c", U.SMOKE_CODE]:
            return subprocess.CompletedProcess(argv, self.smoke_rc, "", "ImportError: No module" if self.smoke_rc else "")
        raise AssertionError(f"未预期的子进程调用：{argv!r}")


def wait_until(pred, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


# ---------- 1. 常量与异常类型 ----------
check("常量定义精确匹配规范",
      U.RELEASES_API == "https://api.github.com/repos/Ray-hola/WeExporter/releases/latest"
      and U.RELEASES_PAGE == "https://github.com/Ray-hola/WeExporter/releases/"
      and U.DOWNLOAD_PREFIX == "https://github.com/Ray-hola/WeExporter/releases/download/"
      and U.ALLOWED_HOSTS == ("api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
      and U.BUNDLE_ID == "io.github.Ray-hola.weexporter".lower()
      and U.APP_NAME == "微信监控转发.app")
check("UpdateBusy 继承自 SetupBusy 与 ValueError（供 HTTP 409 捕获）",
      issubclass(U.UpdateBusy, S.SetupBusy) and issubclass(U.UpdateBusy, ValueError))


# ---------- 2. can_self_update 严格资格校验 ----------
apps_root = tmpdir()
good_app, good_proj = make_installed_bundle(apps_root)
check("can_self_update：正式打包 .app 通过", U.can_self_update(str(good_app), good_proj) is True)
check("can_self_update：空路径、相对路径均拒绝",
      U.can_self_update("", good_proj) is False and U.can_self_update("微信监控转发.app", good_proj) is False)

trans_dir = tmpdir() / "AppTranslocation" / "SLOT" / "d"
trans_app, trans_proj = make_installed_bundle(trans_dir)
check("can_self_update：AppTranslocation 路径拒绝", U.can_self_update(str(trans_app), trans_proj) is False)

sym_app = tmpdir() / U.APP_NAME
sym_app.symlink_to(good_app)
check("can_self_update：.app 本身是符号链接拒绝", U.can_self_update(str(sym_app), good_proj) is False)

dev_app, dev_proj = make_installed_bundle(tmpdir(), bundle_id=U.BUNDLE_ID + ".dev")
check("can_self_update：开发版外壳 CFBundleIdentifier 拒绝", U.can_self_update(str(dev_app), dev_proj) is False)
check("can_self_update：project_file 不在包内 Contents/Resources/project 下拒绝",
      U.can_self_update(str(good_app), Path(__file__)) is False)


class _FakeVfs:
    def __init__(self, flag: int):
        self.f_flag = flag


rdonly_flag = getattr(os, "ST_RDONLY", 1)
check("can_self_update：只读挂载卷（如 DMG，ST_RDONLY）拒绝",
      U.can_self_update(str(good_app), good_proj, statvfs_fn=lambda _: _FakeVfs(rdonly_flag)) is False)


# ---------- 3. info() 结构与 fallback_release 无缝兼容 ----------
cfg_fb = tmpdir()
u_fb = U.Updater(cfg_fb, app_env={}, version_fn=lambda: "1.0.0")
snap_idle = u_fb.info(cached_only=True)
check("冷态 info() 字段完整且不触发网络",
      snap_idle == {
          "version": "1.0.0",
          "latest": None,
          "url": None,
          "bundled": False,
          "can_update": False,
          "updated_from": None,
          "update": {
              "state": "idle",
              "checked_at": None,
              "size": None,
              "notes": "",
              "progress": None,
              "error": "",
              "error_action": "",
          },
      }, snap_idle)
snap_fb = u_fb.info(cached_only=True, fallback_release={"latest": "1.2.0", "url": REL_URL_120})
check("未拉取过自身缓存时，无缝透传 setup.app_update 的 fallback_release",
      snap_fb["latest"] == "1.2.0" and snap_fb["url"] == REL_URL_120 and snap_fb["update"]["state"] == "available",
      snap_fb)
snap_bad_fb = u_fb.info(cached_only=True, fallback_release={"latest": "1.2.0", "url": "https://evil.example/rel"})
check("fallback_release 非本项目 Release 链接时拒绝透传", snap_bad_fb["latest"] is None and snap_bad_fb["url"] is None)


# ---------- 4. 重定向白名单与域名钉死（ALLOWED_HOSTS） ----------
class _MockHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, routes: dict[str, tuple[int, dict, bytes]]):
        super().__init__()
        self.routes = routes

    def https_open(self, req):
        status, hdrs, body = self.routes[req.full_url]
        m = email.message.Message()
        for k, v in hdrs.items():
            m[k] = v
        resp = urllib.response.addinfourl(io.BytesIO(body), m, req.full_url, code=status)
        resp.msg = "OK"
        return resp


ok_opener = urllib.request.build_opener(
    U._GitHubRedirects,
    _MockHTTPSHandler({
        ZIP_URL_120: (302, {"Location": "https://objects.githubusercontent.com/asset/123"}, b""),
        "https://objects.githubusercontent.com/asset/123": (200, {}, b"ok-bytes"),
    }),
)
with ok_opener.open(ZIP_URL_120) as r_ok:
    check("_GitHubRedirects 允许跳转到 objects.githubusercontent.com", r_ok.read() == b"ok-bytes")

evil_opener = urllib.request.build_opener(
    U._GitHubRedirects,
    _MockHTTPSHandler({
        ZIP_URL_120: (302, {"Location": "https://attacker.example/WeExporter-1.2.0.zip"}, b""),
    }),
)
check("_GitHubRedirects 拦截跳往白名单外域名的 302 重定向",
      raises(lambda: evil_opener.open(ZIP_URL_120), urllib.error.URLError, "不受信任"))

downgrade_opener = urllib.request.build_opener(
    U._GitHubRedirects,
    _MockHTTPSHandler({
        ZIP_URL_120: (302, {"Location": "http://objects.githubusercontent.com/asset/123"}, b""),
    }),
)
check("_GitHubRedirects 拦截降级到明文 HTTP 的重定向",
      raises(lambda: downgrade_opener.open(ZIP_URL_120), urllib.error.URLError, "不受信任"))
check("_default_urlopen 拒绝非白名单初始 URL",
      raises(lambda: U._default_urlopen("https://evil.example/api"), urllib.error.URLError, "拒绝连接"))


# ---------- 5. ETag / 304 Not Modified、草稿过滤、403/断网 30 分钟退避 ----------
api_reqs: list[dict] = []
zip_bytes, sha_bytes, zip_sha = make_zip_payload()
mode = ["200"]


def etag_urlopen(req, timeout=20):
    url = req.full_url
    hdrs = {k.lower(): v for k, v in req.header_items()}
    api_reqs.append({"url": url, "inm": hdrs.get("if-none-match", "")})
    if mode[0] == "200":
        body = json.dumps(release_json("1.2.0", len(zip_bytes))).encode("utf-8")
        return FakeResp(body, status=200, headers={"ETag": 'W/"etag-120"'})
    if mode[0] == "304":
        raise urllib.error.HTTPError(url, 304, "Not Modified", {"ETag": 'W/"etag-120"'}, io.BytesIO(b""))
    if mode[0] == "403":
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"rate limit"))
    if mode[0] == "neterr":
        raise urllib.error.URLError("offline")
    if mode[0] == "draft":
        body = json.dumps(release_json("1.9.0", len(zip_bytes), draft=True)).encode("utf-8")
        return FakeResp(body, status=200, headers={})
    body = json.dumps(release_json("1.0.0", len(zip_bytes))).encode("utf-8")
    return FakeResp(body, status=200, headers={"ETag": 'W/"etag-100"'})


clk = Clock(T0)
cfg_et = tmpdir()
# 源码模式（app_env={}）只检查不自动下载，专注验证 check 状态机与 ETag/退避
u_et = U.Updater(cfg_et, urlopen=etag_urlopen, now=clk, app_env={}, version_fn=lambda: "1.0.0")
res1 = u_et.check(force=True)
check("首次 check(200)：发现 1.2.0，state=available，update-state.json 权限 0600",
      res1["latest"] == "1.2.0"
      and res1["update"]["state"] == "available"
      and res1["update"]["size"] == len(zip_bytes)
      and res1["update"]["checked_at"] == T0
      and stat.S_IMODE((cfg_et / "update-state.json").stat().st_mode) == 0o600
      and api_reqs[-1]["inm"] == "",
      res1)

clk.t += 120
mode[0] = "304"
res2 = u_et.check(force=True)
check("二次 check(force=True) 携带 If-None-Match 收到 304：保留 release 并刷新 checked_at",
      api_reqs[-1]["inm"] == 'W/"etag-120"'
      and res2["latest"] == "1.2.0"
      and res2["update"]["state"] == "available"
      and res2["update"]["checked_at"] == T0 + 120,
      (api_reqs[-1], res2))

count_before = len(api_reqs)
u_et.check(force=False)
check("6 小时 TTL 内非强制 check(force=False) 不重复请求 GitHub", len(api_reqs) == count_before)
clk.t += U.CHECK_INTERVAL + 1
u_et.check(force=False)
check("超过 6 小时 TTL 后 check(force=False) 带 ETag 发起复查",
      len(api_reqs) == count_before + 1 and api_reqs[-1]["inm"] == 'W/"etag-120"')

# 全新实例遇到 GitHub 403 / 断网：绝不把 None 缓存 24 小时，仅退避 30 分钟（1800s）
clk_err = Clock(T0)
mode[0] = "403"
api_reqs.clear()
u_err = U.Updater(tmpdir(), urlopen=etag_urlopen, now=clk_err, app_env={}, version_fn=lambda: "1.0.0")
r_403 = u_err.check(force=False)
check("GitHub 403 限流：state=failed，error_action=release_page，checked_at 保持 None（不写 24h 负缓存）",
      r_403["update"]["state"] == "failed"
      and r_403["update"]["error_action"] == "release_page"
      and r_403["update"]["checked_at"] is None
      and "403" in r_403["update"]["error"],
      r_403)

clk_err.t += 600  # 10 分钟内处于 30m 退避窗口
u_err.check(force=False)
check("30 分钟退避窗口内不重复打爆接口", len(api_reqs) == 1)

clk_err.t += 1205  # 满 30 分钟（远早于 24 小时！）立即允许重试并恢复
mode[0] = "200"
r_rec = u_err.check(force=False)
check("超过 30 分钟后（无需等 24h）自动重试成功并发现 1.2.0",
      len(api_reqs) == 2 and r_rec["latest"] == "1.2.0" and r_rec["update"]["state"] == "available", r_rec)

mode[0] = "up_to_date"
r_utd = u_err.check(force=True)
check("远端版本 <= 当前版本时进入 up_to_date，latest 与 url 为 None",
      r_utd["latest"] is None and r_utd["url"] is None and r_utd["update"]["state"] == "up_to_date", r_utd)

mode[0] = "draft"
r_draft = U.Updater(tmpdir(), urlopen=etag_urlopen, now=clk_err, app_env={}, version_fn=lambda: "1.0.0").check(force=True)
check("草稿 Release（draft=True）被拒绝，不当成可用更新",
      r_draft["latest"] is None and r_draft["update"]["state"] == "failed", r_draft)


# ---------- 6. 源码模式与 AppTranslocation 拦截下载和安装 ----------
check("源码模式（无 WEEXPORTER_APP）调用 start_download / apply 抛 ValueError（HTTP 400）",
      raises(lambda: u_et.start_download(), ValueError, "源码或开发模式")
      and raises(lambda: u_et.apply(), ValueError, "源码或开发模式"))

u_trans = U.Updater(
    tmpdir(),
    fetch=lambda url, **kw: release_json("1.2.0", len(zip_bytes)),
    app_env={"WEEXPORTER_APP": str(trans_app)},
    project_file=trans_proj,
    version_fn=lambda: "1.0.0",
)
u_trans.check(force=True)
check("AppTranslocation 模式下 can_update=False，start_download / apply 均抛 ValueError 指引拖入应用程序",
      u_trans.info()["can_update"] is False
      and raises(lambda: u_trans.start_download(), ValueError, "AppTranslocation")
      and raises(lambda: u_trans.apply(), ValueError, "AppTranslocation"))


# ---------- 7. .sha256 不匹配、字节大小不匹配、流式下载取消（cancel） ----------
def make_asset_urlopen(meta_payload: dict, sha_body: bytes, zip_body: bytes, *, gate: threading.Event | None = None):
    def _open(req, timeout=20):
        url = req.full_url
        if url == U.RELEASES_API:
            return FakeResp(json.dumps(meta_payload).encode("utf-8"), status=200, headers={"ETag": '"e1"'})
        if url == SHA_URL_120:
            return FakeResp(sha_body, status=200)
        if url == ZIP_URL_120:
            return FakeResp(zip_body, status=200, chunk_gate=gate)
        raise AssertionError(f"未知 URL：{url}")
    return _open


pkg_root = tmpdir()
inst_app, inst_proj = make_installed_bundle(pkg_root)
no_auto_settings = Settings(tmpdir() / "settings.json")
no_auto_settings.save({"auto_download_update": False})

# 7a. SHA-256 不匹配
bad_sha_text = ("0" * 64 + "  WeExporter-1.2.0.zip\n").encode("utf-8")
u_badsha = U.Updater(
    tmpdir(),
    settings=no_auto_settings,
    urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), bad_sha_text, zip_bytes),
    run=FakeRunner(),
    app_env={"WEEXPORTER_APP": str(inst_app)},
    project_file=inst_proj,
    version_fn=lambda: "1.0.0",
)
u_badsha.check(force=True)
check("关闭 auto_download_update 时 check 后停在 available 不自动下载", u_badsha.info()["update"]["state"] == "available")
u_badsha.start_download(install=False)
check("SHA-256 不一致时拒绝并清理 .part/.zip，进入 failed",
      wait_until(lambda: u_badsha.info()["update"]["state"] == "failed")
      and "SHA-256" in u_badsha.info()["update"]["error"]
      and list(u_badsha.updates_dir.glob("*.zip*")) == [],
      u_badsha.info())

# 7b. 文件大小不匹配（截断与超出声明大小）
for bad_payload, label in ((zip_bytes[:-10], "截断偏小"), (zip_bytes + b"extra", "超出声明大小")):
    u_sz = U.Updater(
        tmpdir(),
        settings=no_auto_settings,
        urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, bad_payload),
        run=FakeRunner(),
        app_env={"WEEXPORTER_APP": str(inst_app)},
        project_file=inst_proj,
        version_fn=lambda: "1.0.0",
    )
    u_sz.check(force=True)
    u_sz.start_download(install=False)
    check(f"下载字节数{label}时立即中止并删干净临时文件",
          wait_until(lambda: u_sz.info()["update"]["state"] == "failed")
          and list(u_sz.updates_dir.glob("*.zip*")) == [],
          u_sz.info())

# 7c. 下载中途并发触发 UpdateBusy(409) 与 cancel() 取消清理
big_zip, big_sha, _ = make_zip_payload(b"Z" * (U.CHUNK * 2 + 123))
dl_gate = threading.Event()
u_can = U.Updater(
    tmpdir(),
    settings=no_auto_settings,
    urlopen=make_asset_urlopen(release_json("1.2.0", len(big_zip)), big_sha, big_zip, gate=dl_gate),
    run=FakeRunner(),
    app_env={"WEEXPORTER_APP": str(inst_app)},
    project_file=inst_proj,
    version_fn=lambda: "1.0.0",
)
u_can.check(force=True)
u_can.start_download(install=False)
check("下载进行中报告 downloading 与 progress，重复调用抛 UpdateBusy（409）",
      wait_until(lambda: (u_can.info()["update"]["progress"] or {}).get("done", 0) > 0)
      and u_can.info()["update"]["state"] == "downloading"
      and raises(lambda: u_can.start_download(), U.UpdateBusy)
      and raises(lambda: u_can.check(force=True), U.UpdateBusy))
after_cancel = u_can.cancel()
dl_gate.set()
if u_can._worker_thread is not None:
    u_can._worker_thread.join(2.0)
check("cancel() 取消进行中的下载、清掉 .part 并恢复到 available",
      after_cancel["update"]["state"] == "available"
      and u_can.info()["update"]["state"] == "available"
      and list(u_can.updates_dir.glob("*.part")) == [],
      u_can.info())


# ---------- 8. 解压与五步包体校验拦截（ditto / Info.plist / lipo / codesign / python3 自检） ----------
for case_label, runner_kw in (
    ("ditto 解压失败", {"ditto_rc": 1}),
    ("顶层多出意外文件", {"extra_top_file": True}),
    ("xattr 清除隔离属性失败", {"xattr_rc": 1}),
    ("CFBundleIdentifier 不匹配", {"staged_bundle_id": "com.other.fake"}),
    ("Info.plist 版本号与 Release 不一致", {"staged_ver": "1.1.9"}),
    ("lipo 架构不含当前芯片", {"lipo_archs": "ppc"}),
    ("codesign --verify --deep --strict 失败", {"codesign_rc": 1}),
    ("内置 Python 隔离导入冒烟失败", {"smoke_rc": 1}),
):
    u_v = U.Updater(
        tmpdir(),
        settings=no_auto_settings,
        urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, zip_bytes),
        run=FakeRunner(**runner_kw),
        app_env={"WEEXPORTER_APP": str(inst_app)},
        project_file=inst_proj,
        version_fn=lambda: "1.0.0",
    )
    u_v.check(force=True)
    u_v.start_download(install=False)
    check(f"五步包体校验拦截（{case_label}）→ failed 且清理 stage-* 与损坏 zip",
          wait_until(lambda: u_v.info()["update"]["state"] == "failed")
          and list(u_v.updates_dir.glob("stage-*")) == []
          and list(u_v.updates_dir.glob("*.zip")) == [],
          u_v.info())


# ---------- 9. 后台自动下载最多停在 ready（绝不静默重启！） ----------
auto_settings = Settings(tmpdir() / "settings.json")
swaps_called, pops_called, relaunches_called = [], [], []
runner_ok = FakeRunner()
u_auto = U.Updater(
    tmpdir(),
    settings=auto_settings,
    on_before_swap=lambda: swaps_called.append(1),
    on_relaunch=lambda: relaunches_called.append(1),
    urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, zip_bytes),
    run=runner_ok,
    popen=lambda *a, **k: pops_called.append((a, k)),
    app_env={"WEEXPORTER_APP": str(inst_app), "WEEXPORTER_APP_PID": "43210"},
    project_file=inst_proj,
    version_fn=lambda: "1.0.0",
)
u_auto.start(every=0.05)
check("后台定时循环自动检查并预下载校验至 ready，updates 目录权限 0700，绝不静默替换或重启",
      wait_until(lambda: u_auto.info()["update"]["state"] == "ready")
      and stat.S_IMODE(u_auto.updates_dir.stat().st_mode) == 0o700
      and (u_auto.updates_dir / "WeExporter-1.2.0.zip").is_file()
      and list(u_auto.updates_dir.glob("stage-*")) == []
      and swaps_called == [] and pops_called == [] and relaunches_called == []
      and (inst_app / "Contents" / "marker").read_text() == "v1.0.0",
      u_auto.info())
u_auto.stop()
# 核对内置 Python 冒烟测试确实带 -I -B -c 与隔离的 HOME 环境变量
smoke_idx = next((i for i, c in enumerate(runner_ok.calls) if c[1:5] == ["-I", "-B", "-c", U.SMOKE_CODE]), -1)
check("内置 Python 冒烟自检带 -I -B -c 且 HOME 指向暂存隔离目录",
      smoke_idx >= 0 and runner_ok.envs[smoke_idx] is not None
      and str(u_auto.updates_dir) in runner_ok.envs[smoke_idx].get("HOME", ""),
      (smoke_idx, runner_ok.calls))


# ---------- 10. 用户可写目录：两步原子 rename 替换 + 第 2 步失败瞬间回滚 + 独立重启器 ----------
# 10a. 第 2 次 rename 失败时瞬间回滚并调用 on_swap_aborted
rb_dir = tmpdir() / "Applications"
rb_dir.mkdir()
rb_app, rb_proj = make_installed_bundle(rb_dir, version="1.0.0", marker="orig-1.0.0")
rb_events: list[str] = []
u_rb = U.Updater(
    tmpdir(),
    on_before_swap=lambda: rb_events.append("before"),
    on_swap_aborted=lambda: rb_events.append("aborted"),
    urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, zip_bytes),
    run=FakeRunner(),
    popen=lambda *a, **k: rb_events.append("popen"),
    app_env={"WEEXPORTER_APP": str(rb_app)},
    project_file=rb_proj,
    version_fn=lambda: "1.0.0",
)
u_rb.check(force=True)
wait_until(lambda: u_rb.info()["update"]["state"] == "ready")

real_rename = os.rename
def fail_second_swap_rename(src, dst, *a, **kw):
    if Path(dst) == rb_app and Path(src).parent.name.startswith(".WeExporter.app.") and Path(src).name == U.APP_NAME:
        raise OSError("模拟第二次 rename 写入故障")
    return real_rename(src, dst, *a, **kw)

os.rename = fail_second_swap_rename
try:
    rb_res = u_rb.apply()
finally:
    os.rename = real_rename
check("第 2 步 rename 失败：瞬间回滚原 1.0.0 应用、清理暂存目录、调用 on_swap_aborted、不起重启器",
      rb_res["update"]["state"] == "failed"
      and (rb_app / "Contents" / "marker").read_text() == "orig-1.0.0"
      and [p.name for p in rb_dir.iterdir()] == [U.APP_NAME]
      and rb_events == ["before", "aborted"],
      (rb_res, rb_events, [p.name for p in rb_dir.iterdir()]))

# 10b. 用户可写目录正常 apply()：不调 privileged，旧版进 ~/.Trash，起独立 /bin/sh 重启器并在延迟后触发 on_relaunch
ok_dir = tmpdir() / "Applications"
ok_dir.mkdir()
ok_app, ok_proj = make_installed_bundle(ok_dir, version="1.0.0", marker="old-1.0.0")
ok_events: list[str] = []
popen_calls: list[tuple] = []
relaunch_ev = threading.Event()
priv_unexpected: list[str] = []

u_ok = U.Updater(
    tmpdir(),
    on_before_swap=lambda: ok_events.append("before"),
    on_swap_aborted=lambda: ok_events.append("aborted"),
    on_relaunch=lambda: (ok_events.append("relaunch"), relaunch_ev.set()),
    privileged=lambda cmd, log, prompt: (priv_unexpected.append(cmd), 0)[1],
    urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, zip_bytes),
    run=FakeRunner(staged_ver="1.2.0", staged_marker="new-1.2.0"),
    popen=lambda argv, **kw: popen_calls.append((list(argv), kw)),
    app_env={"WEEXPORTER_APP": str(ok_app), "WEEXPORTER_APP_PID": "54321"},
    project_file=ok_proj,
    version_fn=lambda: "1.0.0",
    relaunch_delay=0.05,
)
u_ok.check(force=True)
wait_until(lambda: u_ok.info()["update"]["state"] == "ready")
apply_res = u_ok.apply()
check("用户可写目录 apply()：原子替换成 1.2.0、不弹管理员密码框、旧版进废纸篓、清掉已装 zip、返回 relaunching",
      apply_res["update"]["state"] == "relaunching"
      and priv_unexpected == []
      and (ok_app / "Contents" / "marker").read_text() == "new-1.2.0"
      and [p.name for p in ok_dir.iterdir()] == [U.APP_NAME]
      and any(p.name.startswith("微信监控转发 1.0.0 ") for p in (HOME / ".Trash").iterdir())
      and not (u_ok.updates_dir / "WeExporter-1.2.0.zip").exists(),
      (apply_res, priv_unexpected))
check("独立 PID 等待重启器：start_new_session=True，传入 WEEXPORTER_APP_PID、os.getpid() 与应用路径并调用 /usr/bin/open",
      len(popen_calls) == 1
      and popen_calls[0][0][:2] == ["/bin/sh", "-c"]
      and "exec /usr/bin/open" in popen_calls[0][0][2]
      and popen_calls[0][0][4:] == ["54321", str(os.getpid()), str(ok_app)]
      and popen_calls[0][1].get("start_new_session") is True
      and popen_calls[0][1].get("close_fds") is True
      and relaunch_ev.wait(2.0)
      and ok_events == ["before", "relaunch"],
      (popen_calls, ok_events))


# ---------- 11. EACCES 回退 privileged replace-self、密码框取消（-128）保留 ready、TCC EPERM ----------
ro_parent = tmpdir() / "Applications"
ro_parent.mkdir()
ro_app, ro_proj = make_installed_bundle(ro_parent, version="1.0.0", marker="ro-1.0.0")
priv_calls: list[tuple[list[str], str]] = []
priv_mode = ["cancel"]
priv_events: list[str] = []
priv_pops: list = []


def fake_priv(cmd: str, log_path: Path, prompt: str) -> int:
    priv_calls.append((shlex.split(cmd), prompt))
    if priv_mode[0] == "cancel":
        raise pipeline.PipelineError("已取消")
    if priv_mode[0] == "tcc":
        log_path.write_text("替换失败：[Errno 1] Operation not permitted\n", encoding="utf-8")
        return 1
    # 模拟 root 成功执行 replace-self
    staged_arg = Path(shlex.split(cmd)[4])
    ro_parent.chmod(0o755)
    try:
        shutil.rmtree(ro_app)
        shutil.copytree(staged_arg, ro_app)
    finally:
        ro_parent.chmod(0o555)
    return 0


u_priv = U.Updater(
    tmpdir(),
    on_before_swap=lambda: priv_events.append("before"),
    on_swap_aborted=lambda: priv_events.append("aborted"),
    privileged=fake_priv,
    urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, zip_bytes),
    run=FakeRunner(staged_ver="1.2.0", staged_marker="priv-1.2.0"),
    popen=lambda *a, **k: priv_pops.append(a),
    app_env={"WEEXPORTER_APP": str(ro_app), "WEEXPORTER_APP_PID": "9876"},
    project_file=ro_proj,
    version_fn=lambda: "1.0.0",
    relaunch_delay=0.05,
)
u_priv.check(force=True)
wait_until(lambda: u_priv.info()["update"]["state"] == "ready")

ro_parent.chmod(0o555)
try:
    # 11a. 用户取消密码框（-128）：保留 ready 状态与已下载的 zip，调用 on_swap_aborted 恢复监控
    res_cancel = u_priv.apply()
    check("EACCES 回退 replace-self 且用户在密码框点取消（-128）：保持 ready、保留 zip、调用 on_swap_aborted",
          len(priv_calls) == 1
          and priv_calls[0][0][:4] == [sys.executable, "-I", str(PROJ / "wechat_privileged.py"), "replace-self"]
          and priv_calls[0][0][5:] == [str(ro_app), str(HOME / ".Trash"), OWNER]
          and res_cancel["update"]["state"] == "ready"
          and (u_priv.updates_dir / "WeExporter-1.2.0.zip").is_file()
          and priv_events == ["before", "aborted"]
          and priv_pops == [],
          (priv_calls, res_cancel, priv_events))

    # 11b. 提权脚本报 Operation not permitted（TCC App 管理未授权）：error_action == "appmgmt"，调用 on_swap_aborted
    priv_mode[0] = "tcc"
    res_tcc = u_priv.apply()
    check("提权替换遇 TCC Operation not permitted：state=failed，error_action=appmgmt，调用 on_swap_aborted，仍保留缓存 zip",
          res_tcc["update"]["state"] == "failed"
          and res_tcc["update"]["error_action"] == "appmgmt"
          and (u_priv.updates_dir / "WeExporter-1.2.0.zip").is_file()
          and priv_events == ["before", "aborted", "before", "aborted"],
          (res_tcc, priv_events))

    # 11c. 用户开启权限后点重试（start_download(install=True) 命中本地 SHA-256 缓存并走 replace-self 成功）
    priv_mode[0] = "ok"
    u_priv.start_download(install=True)
    check("重试命中本地缓存 zip 并经 replace-self 提权替换成功进入 relaunching",
          wait_until(lambda: u_priv.info()["update"]["state"] == "relaunching")
          and (ro_app / "Contents" / "marker").read_text() == "priv-1.2.0"
          and len(priv_pops) == 1,
          u_priv.info())
finally:
    ro_parent.chmod(0o755)

# 11d. 用户可写路径下直接遇到内核 PermissionError(errno.EPERM)：不弹无用的密码框，直接报 error_action="appmgmt"
ep_dir = tmpdir() / "Applications"
ep_dir.mkdir()
ep_app, ep_proj = make_installed_bundle(ep_dir, version="1.0.0", marker="ep-1.0.0")
ep_events: list[str] = []
ep_priv_called: list[int] = []
u_ep = U.Updater(
    tmpdir(),
    on_before_swap=lambda: ep_events.append("before"),
    on_swap_aborted=lambda: ep_events.append("aborted"),
    privileged=lambda *a: (ep_priv_called.append(1), 0)[1],
    urlopen=make_asset_urlopen(release_json("1.2.0", len(zip_bytes)), sha_bytes, zip_bytes),
    run=FakeRunner(copy_err="ditto: Operation not permitted"),
    app_env={"WEEXPORTER_APP": str(ep_app)},
    project_file=ep_proj,
    version_fn=lambda: "1.0.0",
)
u_ep.check(force=True)
wait_until(lambda: u_ep.info()["update"]["state"] == "ready")
res_ep = u_ep.apply()
check("用户可写路径遇 TCC EPERM：不弹密码框，直接置 error_action=appmgmt 并调用 on_swap_aborted",
      res_ep["update"]["state"] == "failed"
      and res_ep["update"]["error_action"] == "appmgmt"
      and ep_priv_called == []
      and ep_events == ["before", "aborted"],
      (res_ep, ep_priv_called, ep_events))


# ---------- 12. 升级后首次启动：清理旧 zip、记录 updated_from、清除陈旧 appmgmt_ok、setup.done() 后自动消隐 ----------
upg_cfg = tmpdir()


class _FakeSetup:
    def __init__(self):
        self.is_done = False
        self.cleared = 0

    def done(self) -> bool:
        return self.is_done

    def clear_appmgmt(self) -> None:
        self.cleared += 1


fake_setup = _FakeSetup()
u_v1 = U.Updater(upg_cfg, setup=fake_setup, app_env={}, version_fn=lambda: "1.0.0")
(upg_cfg / "updates").mkdir(parents=True, exist_ok=True)
(upg_cfg / "updates" / "WeExporter-1.0.0.zip").write_bytes(b"old")
(upg_cfg / "updates" / "WeExporter-1.2.0.zip").write_bytes(b"just-installed")
(upg_cfg / "updates" / "WeExporter-1.2.0.zip.99.part").write_bytes(b"part")
(upg_cfg / "updates" / "stage-leftover").mkdir()

u_v2 = U.Updater(upg_cfg, setup=fake_setup, app_env={}, version_fn=lambda: "1.2.0")
info_v2 = u_v2.info()
check("从 1.0.0 升级到 1.2.0 首次启动：清掉 updates/ 中旧包与残留、置 updated_from=1.0.0、调用 setup.clear_appmgmt()",
      info_v2["version"] == "1.2.0"
      and info_v2["updated_from"] == "1.0.0"
      and fake_setup.cleared == 1
      and list((upg_cfg / "updates").iterdir()) == [],
      (info_v2, fake_setup.cleared, list((upg_cfg / "updates").iterdir())))

fake_setup.is_done = True
info_done = u_v2.info()
check("用户重开磁盘权限使 setup.done() 为 True 后，updated_from 自动清除并落盘",
      info_done["updated_from"] is None
      and json.loads((upg_cfg / "update-state.json").read_text(encoding="utf-8")).get("updated_from") is None,
      info_done)

check("测试全程无后台线程未捕获异常", LEAKED == [], LEAKED)
summary()
