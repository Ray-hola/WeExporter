"""以 root 跑的提取密钥脚本：用 weflow-cli 的「异或掩码 blob」扫描器取 4.2.x 的库密钥，再转成 wechat-cli 的 all_keys.json。

微信 4.1.8 之后库密钥不再以明文常驻内存（4.2.x 上 wechat-cli 0.2.4 自带扫描器必然 0 命中）。vendor/weflow-dbkey 里的
weflow 扫描器从内存里找被掩码保护的 blob、反推出密钥；本项目的 convert_keys.py 再按库首页的 salt 对上每个库、写成
wechat-cli 要的格式。设置向导（Part B）经 wechat_pipeline.run_privileged 以 root 跑这里的 extract 子命令：

    <python> -IB wechat_keys.py extract <scanner_dir> <db_dir> <owner>

明文密钥只在 STAGING_BASE（/private/var/tmp）下 0600 的临时文件里停留、用完即删，绝不进 stdout 或日志；进日志的只有
convert_keys.py 打印的「库名 + 数量、没有密钥的库」摘要。参数不对退出码 2；提到密钥（> 0）退 0，否则非 0。
只用标准库：-IB 把脚本所在目录移出 sys.path 且不写字节码（防止 root 在 .app 包内留 .pyc 破坏签名）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
SCANNER_DIR = HERE / "vendor" / "weflow-dbkey"  # weflow 扫描器 + 本项目 convert_keys.py
STATE_DIR = Path(os.path.expanduser("~/.wechat-cli"))  # 同 wechat_pipeline.STATE_DIR（非 root 时沿用）
KEYS_FILE = STATE_DIR / "all_keys.json"
CONFIG_FILE = STATE_DIR / "config.json"
STAGING_BASE = "/private/var/tmp"  # root 独占、带 sticky 位的暂存处；单测改指临时目录（同 wechat_privileged.STAGING_BASE）
SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

OWNER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")  # macOS 用户短名；不许 - 开头，免得 chown 当成选项
SWIFT_VER = re.compile(r"Apple Swift version (\d+\.\d+)")  # 照 app/build.sh：按 major.minor 对齐编译器与 SDK
HEX_SECRET = re.compile(r"[0-9a-fA-F]{32,}")  # 诊断去敏：32 位以上十六进制（salt/密钥）一律遮成 <hex>
TFP_MARKERS = ("调试/读内存被系统拒绝", "tfp failed", "task_for_pid")

XCRUN = "/usr/bin/xcrun"
XCODE_SELECT = "/usr/bin/xcode-select"
CHOWN = "/usr/sbin/chown"
CHMOD = "/bin/chmod"
SH = "/bin/sh"

USAGE = "用法：wechat_keys.py extract <scanner_dir> <db_dir> <owner>"


def say(text: str) -> None:
    try:
        print(text, flush=True)
    except BrokenPipeError:
        pass


def fail(reason: str):
    say(reason)
    raise SystemExit(1)


# ---------- 挑 SDK ----------

def pick_sdk(run=subprocess.run) -> str | None:
    """照 app/build.sh：命令行工具常带一个比编译器新的 SDK，编不了 C 探针（12-09 两次失败就是这个）；
    按 major.minor 挑和 swiftc 对得上的 macOS SDK（只信 xcode-select -p，不信外部 SDKROOT）。挑不到返回 None。"""
    want = _swift_version(run)
    if not want:
        return None
    for sdk in _candidate_sdks(run):
        if _sdk_swift_version(run, sdk) == want:
            return sdk
    return None


def _swift_version(run) -> str | None:
    m = SWIFT_VER.search(_grab(run, [XCRUN, "swiftc", "--version"]))
    return m.group(1) if m else None


def _candidate_sdks(run) -> list[str]:
    """只从 xcode-select -p 下的两处 SDK 目录按版本从高到低枚举 MacOSX*.*.sdk，不信任调用方环境里的 SDKROOT。"""
    dev = _grab(run, [XCODE_SELECT, "-p"]).strip()
    if not dev or not os.path.isabs(dev):
        return []
    # 路径经 $1 传进 sh，不拼进命令串（防路径里的特殊字符）；glob 的 * 留在引号外才会展开
    listing = _grab(run, [SH, "-c",
                          'ls -d "$1"/SDKs/MacOSX*.*.sdk '
                          '"$1"/Platforms/MacOSX.platform/Developer/SDKs/MacOSX*.*.sdk 2>/dev/null | sort -rV',
                          "sh", dev])
    out, seen = [], set()
    for sdk in listing.splitlines():
        sdk = sdk.strip()
        if sdk and os.path.isabs(sdk) and sdk not in seen:
            seen.add(sdk)
            out.append(sdk)
    return out


def _sdk_swift_version(run, sdk: str) -> str | None:
    out = _grab(run, [SH, "-c",
                      'grep -hm1 "swift-compiler-version: Apple Swift version" '
                      '"$1"/usr/lib/swift/Swift.swiftmodule/*.swiftinterface 2>/dev/null',
                      "sh", sdk])
    m = SWIFT_VER.search(out)
    return m.group(1) if m else None


def _grab(run, argv: list) -> str:
    try:
        proc = run(argv, capture_output=True, env={"PATH": SAFE_PATH, "LANG": "UTF-8"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return _text(proc.stdout) + _text(proc.stderr)


# ---------- 账号、环境与状态目录安全防护 ----------

def _ensure_real_root(geteuid=None, getuid=None, setuid=None) -> None:
    """osascript … with administrator privileges 只设 euid=0、留 getuid() 为调用者（Apple TN2065）；
    macos_dbkey_scan.py 内部跑 sudo -n 按 getuid() 认人，必须先把真实 UID 也设成 0。"""
    geteuid = geteuid or os.geteuid
    getuid = getuid or os.getuid
    setuid = setuid or os.setuid
    if geteuid() == 0 and getuid() != 0:
        try:
            setuid(0)
        except OSError as e:
            fail("切换真实 UID 到 root 失败：%s" % e)


def _owner_home(owner: str, *, euid: int | None = None, getpwnam=None) -> Path:
    """euid == 0 时从密码库查 <owner> 的真实主目录（防 sudo 下 HOME=/var/root 或未设置）；
    euid != 0（非 root 单测）保持用 STATE_DIR.parent，免得传真实用户名时碰到真实主目录。"""
    if not OWNER.fullmatch(owner):
        fail("无效的用户名：%s" % owner)
    if euid is None:
        euid = os.geteuid()
    if euid != 0:
        home = STATE_DIR.parent
        if not os.path.isabs(str(home)) or str(home).rstrip("/") == "":
            fail("无效的主目录：%s" % home)
        return home
    pwnam = getpwnam or pwd.getpwnam
    try:
        pw = pwnam(owner)
    except KeyError:
        fail("找不到用户：%s" % owner)
    pw_dir = getattr(pw, "pw_dir", None)
    if not isinstance(pw_dir, str) or not os.path.isabs(pw_dir) or pw_dir.rstrip("/") == "":
        fail("用户 %s 的主目录无效：%r" % (owner, pw_dir))
    home = Path(pw_dir)
    try:
        st = os.lstat(home)
    except OSError as e:
        fail("读取用户 %s 的主目录失败：%s" % (owner, e))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        fail("用户 %s 的主目录不是真实目录（拒绝符号链接）：%s" % (owner, home))
    return home


def _clean_env(home: Path, sdk: str | None) -> dict[str, str]:
    """给 root 子进程的最小白名单环境，隔绝调用方的 PATH / TMPDIR / SDKROOT / DEVELOPER_DIR / CPATH 等。"""
    env = {
        "PATH": SAFE_PATH,
        "HOME": str(home),
        "TMPDIR": str(STAGING_BASE),
        "LANG": "UTF-8",
    }
    if sdk:
        env["SDKROOT"] = sdk
    return env


def _validate_staging_base() -> Path:
    base = Path(STAGING_BASE)
    if not os.path.isabs(str(base)):
        fail("暂存目录必须是绝对路径：%s" % base)
    try:
        st = os.lstat(base)
    except OSError as e:
        fail("暂存目录不可用（%s）：%s" % (base, e))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        fail("暂存目录不是真实目录：%s" % base)
    if os.geteuid() == 0 and st.st_uid != 0:
        fail("暂存目录不属于 root：%s" % base)
    return base


def _lock_state_dir(home: Path, state_dir: Path, owner: str, euid: int, getpwnam):
    """核对父路径与 state_dir 不含不可信符号链接，打开 O_NOFOLLOW 目录句柄并暂时收紧到 0700（真 root 下暂归 root 防竞态）。"""
    home_ancestors = set(home.parents)
    for anc in reversed(state_dir.parents):
        try:
            st = os.lstat(anc)
        except FileNotFoundError:
            if home not in anc.parents:
                fail("状态目录父路径不存在：%s" % anc)
            try:
                os.mkdir(anc, 0o700)
                st = os.lstat(anc)
            except OSError as e:
                fail("创建状态父目录失败（%s）：%s" % (anc, e))
        except OSError as e:
            fail("检查状态父目录失败（%s）：%s" % (anc, e))
        if stat.S_ISLNK(st.st_mode):
            # 仅放行 home 之上由 root 拥有的系统级目录软链（如 macOS 的 /var -> private/var）；home 本身及以下绝不允许任何软链
            if anc in home_ancestors and st.st_uid == 0 and os.path.isdir(anc):
                continue
            fail("状态目录父路径存在符号链接，拒绝操作：%s" % anc)
        if not stat.S_ISDIR(st.st_mode):
            fail("状态目录父路径不是目录：%s" % anc)

    created = False
    try:
        lst = os.lstat(state_dir)
    except FileNotFoundError:
        try:
            os.mkdir(state_dir, 0o700)
            created = True
            lst = os.lstat(state_dir)
        except OSError as e:
            fail("创建状态目录失败（%s）：%s" % (state_dir, e))
    except OSError as e:
        fail("检查状态目录失败（%s）：%s" % (state_dir, e))

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        fail("状态目录不是真实目录（拒绝符号链接）：%s" % state_dir)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(state_dir, flags)
    except OSError as e:
        fail("打开状态目录失败（%s）：%s" % (state_dir, e))

    try:
        fst = os.fstat(dir_fd)
        if not stat.S_ISDIR(fst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            fail("状态目录句柄校验未通过：%s" % state_dir)
        orig_owner: tuple[int, int] | None = (fst.st_uid, fst.st_gid)
        if created and euid == 0:
            try:
                pw = getpwnam(owner)
                if hasattr(pw, "pw_uid") and hasattr(pw, "pw_gid"):
                    orig_owner = (pw.pw_uid, pw.pw_gid)
            except KeyError:
                pass
        os.fchmod(dir_fd, 0o700)
        locked_root = False
        if os.geteuid() == 0:
            os.fchown(dir_fd, 0, -1)
            locked_root = True
    except BaseException:
        os.close(dir_fd)
        raise

    return dir_fd, (fst.st_dev, fst.st_ino), orig_owner, locked_root


def _verify_same_dir(state_dir: Path, state_id: tuple[int, int]) -> None:
    try:
        st = os.lstat(state_dir)
    except OSError as e:
        fail("状态目录不可访问（%s）：%s" % (state_dir, e))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != state_id:
        fail("状态目录在运行期间被替换或变成符号链接，拒绝继续：%s" % state_dir)


def _scandir_names(dir_fd: int, path_for_err: Path) -> list[str]:
    dup_fd = -1
    try:
        dup_fd = os.dup(dir_fd)
        with os.scandir(dup_fd) as it:
            dup_fd = -1  # os.scandir 接管了 dup_fd，退出 with 时自动关闭
            return sorted(e.name for e in it)
    except OSError as e:
        if dup_fd >= 0:
            os.close(dup_fd)
        fail("读取状态目录失败（%s）：%s" % (path_for_err, e))


def _validate_tree(dir_fd: int, state_dir: Path, state_id: tuple[int, int],
                   allowed_uids: set[int] | None = None) -> list[tuple[Path, bool]]:
    """基于 dir_fd 描述符相对遍历 state_dir：拒绝符号链接、硬链接（非目录 st_nlink > 1）、特殊文件及非预期所有者。"""
    _verify_same_dir(state_dir, state_id)
    entries: list[tuple[Path, bool]] = []
    dir_flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0))
    stack: list[tuple[int, Path, bool]] = [(dir_fd, state_dir, False)]
    try:
        while stack:
            cur_fd, cur_path, should_close = stack.pop()
            try:
                names = _scandir_names(cur_fd, cur_path)
                for name in names:
                    p = cur_path / name
                    try:
                        st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                    except OSError as e:
                        fail("检查状态目录条目失败（%s）：%s" % (p, e))
                    if stat.S_ISLNK(st.st_mode):
                        fail("状态目录中存在符号链接，拒绝操作：%s" % p)
                    if stat.S_ISDIR(st.st_mode):
                        if allowed_uids is not None and st.st_uid not in allowed_uids:
                            fail("状态目录中存在非预期所有者的子目录（uid=%d），拒绝操作：%s" % (st.st_uid, p))
                        try:
                            sub_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                        except OSError as e:
                            fail("打开状态子目录失败（%s）：%s" % (p, e))
                        try:
                            fst = os.fstat(sub_fd)
                        except OSError as e:
                            os.close(sub_fd)
                            fail("核对状态子目录失败（%s）：%s" % (p, e))
                        if (not stat.S_ISDIR(fst.st_mode)
                                or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino)
                                or (allowed_uids is not None and fst.st_uid not in allowed_uids)):
                            os.close(sub_fd)
                            fail("状态子目录句柄校验未通过：%s" % p)
                        entries.append((p, True))
                        stack.append((sub_fd, p, True))
                    elif stat.S_ISREG(st.st_mode):
                        if st.st_nlink > 1:
                            fail("状态目录中存在硬链接文件（nlink=%d），拒绝操作：%s" % (st.st_nlink, p))
                        if allowed_uids is not None and st.st_uid not in allowed_uids:
                            fail("状态目录中存在非预期所有者的文件（uid=%d），拒绝操作：%s" % (st.st_uid, p))
                        entries.append((p, False))
                    else:
                        fail("状态目录中存在非常规特殊文件，拒绝操作：%s" % p)
            finally:
                if should_close:
                    os.close(cur_fd)
    finally:
        while stack:
            rem_fd, _, rem_close = stack.pop()
            if rem_close:
                os.close(rem_fd)
    return sorted(entries, key=lambda item: item[0])


def _atomic_write(dir_fd: int, state_dir: Path, filename: str, data: bytes, state_id: tuple[int, int]) -> None:
    """全程通过 dir_fd（不经路径重解析 state_dir）原子写入 filename：O_CREAT|O_EXCL|O_NOFOLLOW + fchmod(0600) + replace(dir_fd)。"""
    _verify_same_dir(state_dir, state_id)
    target = state_dir / filename
    try:
        st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        st = None
    except OSError as e:
        fail("检查目标文件失败（%s）：%s" % (target, e))
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1):
        fail("目标文件不安全（符号链接、硬链接或非普通文件）：%s" % target)

    create_flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = -1
    tmp_name = ""
    for _ in range(16):
        candidate = ".%s.%s.tmp" % (filename, secrets.token_hex(8))
        try:
            fd = os.open(candidate, create_flags, 0o600, dir_fd=dir_fd)
            tmp_name = candidate
            break
        except FileExistsError:
            continue
        except OSError as e:
            fail("创建临时文件失败（%s）：%s" % (target, e))
    if fd < 0:
        fail("创建临时文件失败（%s）：临时名重试耗尽" % target)

    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(data)
        _verify_same_dir(state_dir, state_id)
        try:
            st2 = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            st2 = None
        if st2 is not None and (stat.S_ISLNK(st2.st_mode) or not stat.S_ISREG(st2.st_mode) or st2.st_nlink > 1):
            fail("目标文件在写入期间变得不安全：%s" % target)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException as e:
        if fd >= 0:
            os.close(fd)
        if tmp_name:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        if isinstance(e, SystemExit):
            raise
        fail("写入 %s 失败：%s" % (target, e))


def _backup_and_clear_keys(dir_fd: int, state_dir: Path, keys_name: str, state_id: tuple[int, int]) -> None:
    """若已有 all_keys.json：基于 dir_fd 以 O_RDONLY|O_NOFOLLOW 读出并校验 S_ISREG 且 st_nlink==1，原子写入 .bak(0600) 后删掉旧文件。
    这样扫描或转换失败时不会误计陈旧密钥，连续失败重试也不会覆盖第一次保留下来的 .bak。"""
    _verify_same_dir(state_dir, state_id)
    keys_file = state_dir / keys_name
    try:
        lst = os.stat(keys_name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as e:
        fail("检查旧密钥文件失败：%s" % e)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
        fail("旧密钥文件不安全（符号链接、硬链接或非普通文件）：%s" % keys_file)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(keys_name, flags, dir_fd=dir_fd)
    except OSError as e:
        fail("打开旧密钥文件失败：%s" % e)
    try:
        fst = os.fstat(fd)
        if (not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1
                or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino)):
            fail("旧密钥文件句柄校验未通过：%s" % keys_file)
        chunks = []
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            chunks.append(buf)
        raw = b"".join(chunks)
    except OSError as e:
        fail("读取旧密钥文件失败：%s" % e)
    finally:
        os.close(fd)

    backup_name = keys_name + ".bak"
    _atomic_write(dir_fd, state_dir, backup_name, raw, state_id)
    _verify_same_dir(state_dir, state_id)
    try:
        cur = os.stat(keys_name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError as e:
        fail("复查旧密钥文件失败：%s" % e)
    if (cur.st_dev, cur.st_ino) != (lst.st_dev, lst.st_ino):
        fail("旧密钥文件在备份期间发生变化：%s" % keys_file)
    try:
        os.unlink(keys_name, dir_fd=dir_fd)
    except OSError as e:
        fail("清理旧密钥文件失败：%s" % e)
    say("旧的 %s 备份到 %s" % (keys_name, backup_name))


def _key_count_fd(dir_fd: int, keys_name: str = "all_keys.json") -> int:
    """经 dir_fd 安全读取 all_keys.json 的条目数；不经路径重解析 state_dir。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(keys_name, flags, dir_fd=dir_fd)
    except OSError:
        return 0
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            return 0
        chunks = []
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            chunks.append(buf)
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError):
        return 0
    finally:
        os.close(fd)
    return len(data) if isinstance(data, dict) else 0


def _handback_tree_fd(dir_fd: int, state_dir: Path, state_id: tuple[int, int], pw_uid: int) -> None:
    """真 root（geteuid==0）下：全程经描述符相对 os.open(..., O_RDONLY|O_NOFOLLOW, dir_fd=parent_fd) + fstat + fchmod/fchown
    收紧权限并交还给 pw_uid，绝不调基于路径字符串的 chmod/chown 子进程（彻底阻断父目录改名/预开子目录 fd 的 TOCTOU 竞态）。"""
    _verify_same_dir(state_dir, state_id)
    allowed = {0, pw_uid}
    base_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dir_flag = getattr(os, "O_DIRECTORY", 0)

    def _walk(parent_fd: int, parent_path: Path, is_top: bool) -> None:
        for name in _scandir_names(parent_fd, parent_path):
            p = parent_path / name
            try:
                lst = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as e:
                fail("检查状态目录条目失败（%s）：%s" % (p, e))
            if stat.S_ISLNK(lst.st_mode):
                fail("状态目录中存在符号链接，拒绝操作：%s" % p)
            if not (stat.S_ISDIR(lst.st_mode) or stat.S_ISREG(lst.st_mode)):
                fail("状态目录中存在非常规特殊文件，拒绝操作：%s" % p)
            if stat.S_ISREG(lst.st_mode) and lst.st_nlink != 1:
                fail("状态目录中存在硬链接文件（nlink=%d），拒绝操作：%s" % (lst.st_nlink, p))
            if lst.st_uid not in allowed:
                fail("状态目录中存在非预期所有者的条目（uid=%d），拒绝操作：%s" % (lst.st_uid, p))

            open_flags = base_flags | (dir_flag if stat.S_ISDIR(lst.st_mode) else 0)
            try:
                fd = os.open(name, open_flags, dir_fd=parent_fd)
            except OSError as e:
                fail("打开状态目录条目失败（%s）：%s" % (p, e))
            try:
                fst = os.fstat(fd)
                if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino) or fst.st_uid not in allowed:
                    fail("状态目录条目句柄校验未通过：%s" % p)
                if stat.S_ISDIR(fst.st_mode):
                    os.fchmod(fd, 0o700)
                    os.fchown(fd, 0, -1)
                    _walk(fd, p, False)
                    os.fchown(fd, pw_uid, -1)
                elif stat.S_ISREG(fst.st_mode):
                    if fst.st_nlink != 1:
                        fail("状态目录中存在硬链接文件（nlink=%d），拒绝操作：%s" % (fst.st_nlink, p))
                    if is_top and (name.endswith(".json") or name.endswith(".json.bak")):
                        os.fchmod(fd, 0o600)
                    os.fchown(fd, pw_uid, -1)
                else:
                    fail("状态目录中存在非常规特殊文件，拒绝操作：%s" % p)
            except OSError as e:
                fail("交还状态目录条目失败（%s）：%s" % (p, e))
            finally:
                os.close(fd)

    try:
        os.fchmod(dir_fd, 0o700)
    except OSError as e:
        fail("收紧 ~/.wechat-cli 目录权限失败：%s" % e)
    _walk(dir_fd, state_dir, True)
    try:
        os.fchmod(dir_fd, 0o700)
        os.fchown(dir_fd, pw_uid, -1)
    except OSError as e:
        fail("交还 ~/.wechat-cli 所有权失败：%s" % e)


def _restore_on_abort(dir_fd: int, orig_uid: int, orig_gid: int) -> None:
    """提前退出或收到终止信号时：经 dir_fd 把存在的顶层普通密钥/配置文件（nlink==1）恢复为 0600 并交还 orig_uid，最后交还 dir_fd。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    allowed = {0, orig_uid}
    for name in ("all_keys.json", "all_keys.json.bak", "config.json"):
        try:
            lst = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1 or lst.st_uid not in allowed:
            continue
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except OSError:
            continue
        try:
            fst = os.fstat(fd)
            if (stat.S_ISREG(fst.st_mode) and fst.st_nlink == 1
                    and (fst.st_dev, fst.st_ino) == (lst.st_dev, lst.st_ino)
                    and fst.st_uid in allowed):
                os.fchmod(fd, 0o600)
                os.fchown(fd, orig_uid, -1)
        except OSError:
            pass
        finally:
            os.close(fd)
    try:
        os.fchown(dir_fd, orig_uid, orig_gid)
    except OSError:
        pass


def _scan_failure_detail(scan_file: Path, stderr_data) -> str:
    """扫描失败时只取 JSON 里的非敏感 error 字符串（绝不碰 keys）与 stderr 诊断，遮掉 32+ 位 hex，
    并在读内存被拒（调试/读内存被系统拒绝 / tfp failed / task_for_pid）时补上 task_for_pid 供 wechat_diagnose 识别。"""
    json_err = ""
    try:
        data = json.loads(scan_file.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            json_err = " ".join(data["error"].split())
    except (OSError, ValueError):
        pass

    err_full = _text(stderr_data).strip()
    err_lines = [ln.strip() for ln in err_full.splitlines() if ln.strip()]
    is_tfp = any(m in json_err or m in err_full for m in TFP_MARKERS)
    tfp_lines = [ln for ln in err_lines if any(m in ln for m in TFP_MARKERS)]
    picked_err = tfp_lines[-1] if tfp_lines else (err_lines[-1] if err_lines else "")

    if json_err and picked_err and picked_err not in json_err:
        raw = "%s；%s" % (json_err, picked_err)
    else:
        raw = json_err or picked_err

    detail = HEX_SECRET.sub("<hex>", raw)[:200]
    if is_tfp and "task_for_pid" not in detail:
        detail = ("%s (task_for_pid)" % detail) if detail else "task_for_pid"
    return detail


# ---------- 提取密钥 ----------

def extract(scanner_dir: Path, db_dir: Path, owner: str, run=subprocess.run, *,
            euid: int | None = None, getpwnam=None) -> int:
    """扫描内存取密钥 → 转成 all_keys.json → 写 config.json → 交还 ~/.wechat-cli 给用户。返回退出码（密钥数 > 0 → 0）。"""
    prev_handlers: list[tuple[int, object]] = []

    def _on_term(signum, _frame):
        for s, _ in prev_handlers:
            try:
                signal.signal(s, signal.SIG_IGN)
            except (OSError, ValueError):
                pass
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            prev_handlers.append((sig, signal.signal(sig, _on_term)))
        except (OSError, ValueError):
            pass

    try:
        _ensure_real_root()
        real_root = os.geteuid() == 0
        effective_euid = 0 if real_root else (os.geteuid() if euid is None else euid)
        pwnam = getpwnam or pwd.getpwnam

        scan_script = scanner_dir / "macos_dbkey_scan.py"
        convert_script = scanner_dir / "convert_keys.py"
        if not scan_script.is_file() or not convert_script.is_file():
            fail("密钥扫描器不完整（缺 macos_dbkey_scan.py 或 convert_keys.py）：%s" % scanner_dir)

        home = _owner_home(owner, euid=effective_euid, getpwnam=pwnam)
        pw_uid: int | None = None
        if real_root:
            try:
                pw = pwnam(owner)
                pw_uid = getattr(pw, "pw_uid", None)
            except KeyError:
                pw_uid = None
            if not isinstance(pw_uid, int):
                fail("用户 %s 的 UID 无效" % owner)
        allowed_uids = {0, pw_uid} if (real_root and pw_uid is not None) else None

        state_dir = (home / ".wechat-cli") if effective_euid == 0 else STATE_DIR
        keys_name = "all_keys.json"
        config_name = "config.json"

        staging_base = _validate_staging_base()
        dir_fd, state_id, orig_owner, locked_root = _lock_state_dir(home, state_dir, owner, effective_euid, pwnam)
        handed_back = False
        try:
            _validate_tree(dir_fd, state_dir, state_id, allowed_uids)
            # 先把已有的旧 all_keys.json 安全移成 .bak，避免后续失败时把陈旧密钥算作本次结果
            _backup_and_clear_keys(dir_fd, state_dir, keys_name, state_id)

            sdk = pick_sdk(run)
            if sdk:
                say("用 SDK：%s" % sdk)
            env = _clean_env(home, sdk)

            # 1) 扫描：明文密钥只落进 STAGING_BASE 下 0600 的临时文件，绝不进 stdout/日志
            #    -EsB：保留脚本目录以 import _cli，但忽略 PYTHON* 环境、禁用用户 site-packages（防 .pth 提权）、不写 .pyc
            fd = -1
            scan_tmp: Path | None = None
            work_dir: Path | None = None
            conv_tmp: Path | None = None
            conv_ok = False
            try:
                try:
                    fd, tmp_name = tempfile.mkstemp(prefix=".weflow-scan.", suffix=".json", dir=str(staging_base))
                    scan_tmp = Path(tmp_name)
                    work_dir = Path(tempfile.mkdtemp(prefix=".weflow-conv.", dir=str(staging_base)))
                    conv_tmp = work_dir / "all_keys.json"
                except OSError as e:
                    fail("创建密钥暂存文件失败：%s" % e)
                try:
                    os.fchmod(fd, 0o600)
                    scan = run([sys.executable, "-EsB", str(scan_script), "--json"], capture_output=True, env=env)
                    os.write(fd, _as_bytes(scan.stdout))
                except (OSError, subprocess.SubprocessError) as e:
                    fail("运行密钥扫描器失败：%s" % e)
                finally:
                    os.close(fd)
                    fd = -1

                if scan.returncode != 0:
                    detail = _scan_failure_detail(scan_tmp, scan.stderr)
                    say("扫描未取到密钥%s" % ("：" + detail if detail else ""))
                else:
                    # 2) 转换：先写到 STAGING_BASE 暂存再原子落入 state_dir；只有 scan 与 convert 都成功才写 config.json
                    try:
                        conv = run([sys.executable, "-IB", str(convert_script), "--in", str(scan_tmp),
                                    "--db-dir", str(db_dir), "--out", str(conv_tmp), "--force"],
                                   capture_output=True, env=env)
                    except (OSError, subprocess.SubprocessError) as e:
                        fail("运行密钥转换脚本失败：%s" % e)
                    summary_text = HEX_SECRET.sub("<hex>", _text(conv.stdout).strip())
                    if summary_text:
                        say(summary_text)
                    elif conv.returncode != 0:
                        tail = [ln.strip() for ln in _text(conv.stderr).splitlines() if ln.strip()]
                        msg = HEX_SECRET.sub("<hex>", tail[-1])[:200] if tail else "无输出"
                        say("转换未产出：%s" % msg)

                    if conv.returncode == 0 and conv_tmp.is_file():
                        try:
                            raw_keys = conv_tmp.read_bytes()
                            parsed_keys = json.loads(raw_keys.decode("utf-8"))
                        except (OSError, ValueError):
                            raw_keys, parsed_keys = b"", None
                        if isinstance(parsed_keys, dict) and len(parsed_keys) > 0:
                            _validate_tree(dir_fd, state_dir, state_id, allowed_uids)
                            _atomic_write(dir_fd, state_dir, keys_name, raw_keys, state_id)
                            cfg_bytes = (json.dumps({"db_dir": str(db_dir)}, ensure_ascii=False) + "\n").encode("utf-8")
                            _atomic_write(dir_fd, state_dir, config_name, cfg_bytes, state_id)
                            conv_ok = True
            finally:
                if fd >= 0:
                    os.close(fd)
                if scan_tmp is not None:
                    scan_tmp.unlink(missing_ok=True)
                if conv_tmp is not None:
                    conv_tmp.unlink(missing_ok=True)
                if work_dir is not None:
                    shutil.rmtree(work_dir, ignore_errors=True)

            count = _key_count_fd(dir_fd, keys_name) if (scan.returncode == 0 and conv_ok) else 0
            say("提取到 %d 个数据库密钥" % count)

            # 3) 交还所有权：真 root 下全程走 dir_fd 相对的 os.open + fstat + fchmod/fchown（不经路径子进程）；
            #    非 root 单测保留注入的 run 跑 chmod -h / chown -h。
            if real_root and pw_uid is not None:
                _handback_tree_fd(dir_fd, state_dir, state_id, pw_uid)
            else:
                entries = _validate_tree(dir_fd, state_dir, state_id, allowed_uids)
                call(run, [CHMOD, "-h", "700", str(state_dir)], "收紧 ~/.wechat-cli 目录权限")
                for p, is_dir in entries:
                    if (not is_dir) and p.parent == state_dir and (p.suffix == ".json" or p.name.endswith(".json.bak")):
                        call(run, [CHMOD, "-h", "600", str(p)], "收紧密钥文件权限")
                for p, _ in sorted(entries, key=lambda item: (-len(item[0].parts), str(item[0]))):
                    call(run, [CHOWN, "-h", owner, str(p)], "交还 ~/.wechat-cli 文件所有权")
                call(run, [CHOWN, "-h", owner, str(state_dir)], "交还 ~/.wechat-cli 所有权")
            handed_back = True
            return 0 if count > 0 else 1
        finally:
            if locked_root and not handed_back and orig_owner is not None:
                _restore_on_abort(dir_fd, orig_owner[0], orig_owner[1])
            os.close(dir_fd)
    finally:
        for sig, prev in prev_handlers:
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass


def key_count(keys_file=None) -> int:
    """all_keys.json 的条目数（即有密钥的库数）；读不到、不是对象算 0。"""
    target = KEYS_FILE if keys_file is None else keys_file
    try:
        data = json.loads(Path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return len(data) if isinstance(data, dict) else 0


def extract_command(owner: str, db_dir: str, python: str) -> str:
    """拼 <python> -IB <wechat_keys.py> extract <SCANNER_DIR> <db_dir> <owner>（每个参数都 shlex 引用），供
    wechat_setup 经 pipeline.run_privileged 以 root 跑。"""
    return shlex.join([python, "-IB", str(HERE / "wechat_keys.py"), "extract", str(SCANNER_DIR), db_dir, owner])


def call(run, argv: list, what: str) -> subprocess.CompletedProcess:
    """跑一条管理命令（chown/chmod）；起不来或退出码非 0 就打印原因并退出 1。"""
    try:
        proc = run(argv, capture_output=True, env={"PATH": SAFE_PATH, "LANG": "UTF-8"})
    except (OSError, subprocess.SubprocessError) as e:
        fail("%s失败：%s" % (what, e))
    if proc.returncode != 0:
        out = (_text(proc.stdout) + _text(proc.stderr)).strip()
        fail("%s失败（退出码 %d）：%s" % (what, proc.returncode, out))
    return proc


def main(argv: list) -> int:
    if (len(argv) == 4 and argv[0] == "extract"
            and os.path.isabs(argv[1]) and os.path.isabs(argv[2]) and OWNER.fullmatch(argv[3])):
        return extract(Path(argv[1]), Path(argv[2]), argv[3])
    print(USAGE, file=sys.stderr)
    return 2


def _as_bytes(data) -> bytes:
    if data is None:
        return b""
    return data if isinstance(data, bytes) else str(data).encode("utf-8")


def _text(data) -> str:
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
