"""以 root 跑的管理员脚本：对微信重新签名、用新的 WeChat.app 替换旧的、或自更新替换微信监控转发.app。

控制台经系统密码框（wechat_pipeline.run_privileged：osascript … with administrator privileges）以 root 运行它，
只接受这三种子命令和固定位置的参数（路径一律是绝对路径，owner 是本机用户名），不经 shell 拼命令：

    <python> -I wechat_privileged.py resign <app>
    <python> -I wechat_privileged.py replace <new_app> <dest> <trash> <owner>
    <python> -I wechat_privileged.py replace-self <new_app> <dest> <trash> <owner>

输出逐行写 stdout（run_privileged 把它连同退出码写进这一次运行的日志）；失败退出码非 0，参数不对退出码 2。
只用标准库：-I 把脚本所在目录移出了 sys.path，导入不了项目里的模块。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import plistlib
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from xml.parsers.expat import ExpatError

TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")  # 同 wechat_records.TAIPEI（这里导入不了项目模块）
TASK_ALLOW = "com.apple.security.get-task-allow"
STAGING_PREFIX = ".WeChat.app."  # 暂存目录名的前缀，后面是 mkdtemp 的随机字符
SELF_STAGING_PREFIX = ".WeExporter.app."
SELF_APP_NAME = "微信监控转发.app"
SELF_BUNDLE_ID = "io.github.Ray-hola.weexporter".lower()
STAGING_BASE = "/private/var/tmp"  # root 独占、带 sticky 位的暂存处，通常和「应用程序」同卷；测试指到临时目录
CODESIGN = "/usr/bin/codesign"
XATTR = "/usr/bin/xattr"
OWNER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")  # macOS 的用户短名；不许 - 开头，免得 chown 当成选项
USAGE = ("用法：wechat_privileged.py resign <app>\n"
         "      wechat_privileged.py replace <new_app> <dest> <trash> <owner>\n"
         "      wechat_privileged.py replace-self <new_app> <dest> <trash> <owner>")


def say(text: str) -> None:
    try:
        print(text, flush=True)
    except BrokenPipeError:
        pass  # 日志那头的读端断了，也别让正在跑的 replace 半途崩掉（回滚要先于任何 say）


def fail(reason: str):
    say(reason)
    raise SystemExit(1)


def call(run, argv: list, what: str, echo: bool = False) -> subprocess.CompletedProcess:
    """跑一条命令；起不来或退出码非 0 就打印原因（带命令自己的输出）并退出 1。echo 时成功也把输出写进日志。"""
    try:
        proc = run(argv, capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        fail(f"{what}失败：{e}")
    output = _text(proc.stdout) + _text(proc.stderr)
    if proc.returncode != 0:
        fail(f"{what}失败（退出码 {proc.returncode}）：{output.strip()}")
    if echo and output.strip():
        say(output.strip())
    return proc


def app_version(app: Path) -> str:
    """Info.plist 里的 CFBundleShortVersionString；读不到、或带了不该进文件名的字符，就是「未知」。"""
    try:
        with open(app / "Contents" / "Info.plist", "rb") as f:
            version = plistlib.load(f).get("CFBundleShortVersionString")
    except (OSError, ValueError, ExpatError, AttributeError):
        return "未知"
    return version if isinstance(version, str) and re.fullmatch(r"[\w.]+", version) else "未知"


def signer(app: Path, run) -> str:
    """签名是谁的：Team ID（腾讯是 5A4RE8SF68）、ad-hoc；读不到是「未知」。只为记日志，不挡重签。"""
    try:
        proc = run([CODESIGN, "-dv", str(app)], capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return "未知"
    info = _text(proc.stdout) + _text(proc.stderr)
    if "Signature=adhoc" in info:
        return "ad-hoc"
    team = re.search(r"^TeamIdentifier=([A-Z0-9]{10})$", info, re.M)
    return team.group(1) if team else "未知"


def entitlements(app: Path, run) -> dict:
    """微信现有的 entitlements（XML plist）；没有就是空的。读不懂就退出：照空的签会丢掉微信原来的权限（比如沙盒）。"""
    data = call(run, [CODESIGN, "-d", "--entitlements", "-", "--xml", str(app)], "读取微信的 entitlements").stdout
    if not (data or b"").strip():
        return {}
    try:
        ents = plistlib.loads(data)
    except (ValueError, ExpatError) as e:
        fail(f"读不懂微信的 entitlements：{e}")
    if not isinstance(ents, dict):
        fail("读不懂微信的 entitlements：不是字典")
    return ents


def resign(app: Path, run=subprocess.run) -> None:
    """在微信原有 entitlements 上加 get-task-allow，ad-hoc 重签最外层（不加 --deep），再复查完整 entitlements。"""
    say(f"重签前：版本 {app_version(app)}，签名 {signer(app, run)}")
    ents = dict(entitlements(app, run))
    ents[TASK_ALLOW] = True
    try:
        st = os.lstat(STAGING_BASE)
    except OSError as e:
        fail(f"重签失败：暂存目录不可用（{STAGING_BASE}）：{e}")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        fail(f"重签失败：暂存目录不是真实目录：{STAGING_BASE}")
    if os.geteuid() == 0 and st.st_uid != 0:
        fail(f"重签失败：暂存目录不属于 root：{STAGING_BASE}")
    try:
        fd, path = tempfile.mkstemp(prefix=".entitlements.", suffix=".plist", dir=STAGING_BASE)
    except OSError as e:
        fail(f"重签失败：建不了临时 entitlements 文件：{e}")
    try:
        with os.fdopen(fd, "wb") as f:
            fd = -1
            plistlib.dump(ents, f, fmt=plistlib.FMT_XML)
        call(run, [CODESIGN, "--force", "--sign", "-", "--entitlements", path, str(app)], "重新签名", echo=True)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
    after = entitlements(app, run)
    if after != ents:
        if after.get(TASK_ALLOW) is not True:
            fail(f"重签后的微信里没有 {TASK_ALLOW}")
        fail("重签后的 entitlements 与预期不一致")
    call(run, [CODESIGN, "--verify", str(app)], "校验重签后的签名", echo=True)
    say(f"重签完成：已加上 {TASK_ALLOW}，codesign --verify 通过")


def _staging_dir(dest_parent: Path) -> Path:
    """建这次替换用的暂存目录（root 所有、0700、随机名）。优先放在 STAGING_BASE：它 root 独占、带 sticky 位，
    admin 组用户动不了里面 root 建的条目（固定名字的暂存路径否则会被事先换成符号链接）；要和 dest 同卷，最后一步
    os.rename 才换得过去。不同卷、或在 STAGING_BASE 里建不了，就退回 dest 同目录（随机名仍不可预测）。"""
    try:
        same_volume = os.stat(STAGING_BASE).st_dev == os.stat(dest_parent).st_dev
    except OSError:
        same_volume = False
    if same_volume:
        try:
            return Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=STAGING_BASE))
        except OSError:
            pass
    return Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=str(dest_parent)))


def _owner_uid(owner: str) -> int | None:
    try:
        return pwd.getpwnam(owner).pw_uid
    except KeyError:
        if os.geteuid() == 0:
            fail(f"替换微信失败：找不到用户 {owner}")
        return None


def check_bundle_tree(dest: Path, owner_uid: int | None, label: str = "旧微信", verb: str = "替换微信") -> bool:
    """用 os.lstat 遍历旧 dest（绝不跟随符号链接）：拒绝 dest 本身是符号链接，或里面含非 owner 所有的硬链接文件。
    不合法时抛 ValueError（供进程内调用方接住）；命令行入口见 _check_old_dest。"""
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        return False
    except OSError as e:
        raise ValueError(f"检查{label}失败（{dest}）：{e}") from e
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"{verb}失败：{label}路径是符号链接，拒绝操作：{dest}")
    if not stat.S_ISDIR(st.st_mode):
        if st.st_nlink > 1 and st.st_uid != owner_uid:
            raise ValueError(f"{verb}失败：{label}路径存在非本用户的硬链接，拒绝操作：{dest}")
        return True
    stack = [dest]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError as e:
            raise ValueError(f"检查{label}目录失败（{cur}）：{e}") from e
        for entry in entries:
            try:
                est = os.lstat(entry.path)
            except OSError as e:
                raise ValueError(f"检查{label}文件失败（{entry.path}）：{e}") from e
            if stat.S_ISDIR(est.st_mode):  # lstat 下符号链接的 S_ISDIR 为 False，不会递归进入
                stack.append(Path(entry.path))
            elif est.st_nlink > 1 and est.st_uid != owner_uid:
                raise ValueError(f"{verb}失败：{label}中存在非本用户的硬链接文件，拒绝操作：{entry.path}")
    return True


def _check_old_dest(dest: Path, owner_uid: int | None, label: str = "旧微信", verb: str = "替换微信") -> bool:
    try:
        return check_bundle_tree(dest, owner_uid, label=label, verb=verb)
    except ValueError as e:
        fail(str(e))


def replace(new_app: Path, dest: Path, trash: Path, owner: str, run=subprocess.run) -> None:
    """把 new_app 复制进这次新建的暂存目录（见 _staging_dir），旧的（在的话）移进废纸篓，再一次 os.rename 换成 dest。

    暂存放在和 dest 同卷、root 独占的地方，固定路径里不留半成品，也不怕被换成符号链接。中途失败：先把旧的从废纸篓
    放回原处（在任何 say 之前——stdout 断了也不能让「应用程序」里没有微信），再删掉这次的暂存目录。挪动都用 rename，
    不会只挪一半。
    """
    owner_uid = _owner_uid(owner)
    _check_old_dest(dest, owner_uid)
    try:
        holder = _staging_dir(dest.parent)
    except OSError as e:
        fail(f"替换微信失败：建不了暂存目录：{e}")
    staging = holder / "WeChat.app"
    trashed = None
    try:
        call(run, ["/usr/bin/ditto", str(new_app), str(staging)], "复制新微信")
        call(run, ["/usr/sbin/chown", "-RP", f"{owner}:admin", str(staging)], "设置新微信的所有者")
        if _check_old_dest(dest, owner_uid):
            stamp = datetime.now(TAIPEI).strftime("%Y-%m-%d %H%M%S")
            target = trash / f"WeChat {app_version(dest)} {stamp}.app"
            call(run, ["/usr/sbin/chown", "-RP", owner, str(dest)], "设置旧微信的所有者")
            os.rename(dest, target)
            trashed = target
        os.rename(staging, dest)
    except BaseException as e:
        restored = False
        if trashed is not None and not os.path.lexists(dest):  # 先回滚，后说话
            try:
                os.rename(trashed, dest)
                restored = True
            except OSError:
                pass
        shutil.rmtree(holder, ignore_errors=True)
        if isinstance(e, OSError):
            say(f"替换微信失败：{e}")
        if trashed is not None:
            say("旧微信已放回原处" if restored else f"旧微信没能放回原处，在废纸篓里：{trashed.name}")
        if isinstance(e, (OSError, SystemExit)):
            raise SystemExit(1)
        raise
    shutil.rmtree(holder, ignore_errors=True)  # 成功时里面已经空了
    if trashed is not None:
        say(f"旧微信移进了废纸篓：{trashed.name}")
    say(f"新微信装好了：{dest}（版本 {app_version(dest)}）")


def _verify_self_plist(app: Path) -> str:
    """核对微信监控转发.app 的 Info.plist：不能是符号链接，CFBundleIdentifier 精确匹配，版本号合法。"""
    try:
        ast = os.lstat(app)
    except OSError as e:
        fail(f"替换失败：读不到安装包（{app}）：{e}")
    if stat.S_ISLNK(ast.st_mode) or not stat.S_ISDIR(ast.st_mode):
        fail(f"替换失败：安装包不是真实目录：{app}")
    plist_path = app / "Contents" / "Info.plist"
    try:
        pst = os.lstat(plist_path)
    except OSError as e:
        fail(f"替换失败：缺少 Info.plist（{plist_path}）：{e}")
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISREG(pst.st_mode):
        fail(f"替换失败：Info.plist 不是普通文件：{plist_path}")
    try:
        with open(plist_path, "rb") as f:
            info = plistlib.load(f)
    except (OSError, ValueError, ExpatError) as e:
        fail(f"替换失败：读不懂 Info.plist：{e}")
    if not isinstance(info, dict):
        fail("替换失败：Info.plist 不是字典")
    bid = info.get("CFBundleIdentifier")
    if bid != SELF_BUNDLE_ID:
        fail(f"替换失败：CFBundleIdentifier 不匹配（{bid!r} != {SELF_BUNDLE_ID!r}）")
    ver = info.get("CFBundleShortVersionString")
    if not isinstance(ver, str) or not re.fullmatch(r"[\w.]+", ver):
        fail(f"替换失败：版本号不合法：{ver!r}")
    return ver


def _unique_trash_target(trash: Path, stem: str) -> Path:
    target = trash / f"{stem}.app"
    n = 2
    while os.path.lexists(target):
        target = trash / f"{stem}-{n}.app"
        n += 1
    return target


def replace_self(new_app: Path, dest: Path, trash: Path, owner: str, run=subprocess.run) -> None:
    """提权自更新：把 new_app 拷进 dest.parent 下的 0700 暂存目录，清 quarantine、复查 Info.plist 与 codesign --deep --strict，
    在 dest.parent 内做两次原子 rename 互换（第 2 次失败当场回滚），最后把旧版移进废纸篓。"""
    if dest.name != SELF_APP_NAME:
        fail(f"替换失败：目标文件名必须是 {SELF_APP_NAME}：{dest}")
    try:
        pst = os.lstat(dest.parent)
    except OSError as e:
        fail(f"替换失败：目标父目录不可用（{dest.parent}）：{e}")
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
        fail(f"替换失败：目标父目录不是真实目录：{dest.parent}")
    _verify_self_plist(new_app)
    owner_uid = _owner_uid(owner)
    _check_old_dest(dest, owner_uid, label="旧应用", verb="替换")
    try:
        holder = Path(tempfile.mkdtemp(prefix=SELF_STAGING_PREFIX, dir=str(dest.parent)))
    except OSError as e:
        fail(f"替换失败：建不了暂存目录：{e}")
    staging = holder / SELF_APP_NAME
    backup = holder / "old.app"
    had_old = False
    moved_old = False
    try:
        call(run, ["/usr/bin/ditto", str(new_app), str(staging)], "复制新版本")
        call(run, [XATTR, "-drs", "com.apple.quarantine", str(staging)], "清除隔离属性")
        _verify_self_plist(staging)
        call(run, [CODESIGN, "--verify", "--deep", "--strict", str(staging)], "校验新版本签名")
        call(run, ["/usr/sbin/chown", "-RP", f"{owner}:admin", str(staging)], "设置新版本的所有者")
        had_old = _check_old_dest(dest, owner_uid, label="旧应用", verb="替换")
        old_ver = app_version(dest) if had_old else "未知"
        if had_old:
            os.rename(dest, backup)
            moved_old = True
        os.rename(staging, dest)
    except BaseException as e:
        restored = False
        if moved_old and not os.path.lexists(dest) and os.path.lexists(backup):  # 先回滚，后说话
            try:
                os.rename(backup, dest)
                restored = True
            except OSError:
                pass
        shutil.rmtree(holder, ignore_errors=True)
        if isinstance(e, OSError):
            say(f"替换失败：{e}")
        if moved_old:
            say("旧应用已放回原处" if restored else f"旧应用没能放回原处：{dest}")
        if isinstance(e, (OSError, SystemExit)):
            raise SystemExit(1)
        raise

    trashed = None
    if had_old and os.path.lexists(backup):
        try:
            tst = os.lstat(trash)
            if stat.S_ISLNK(tst.st_mode) or not stat.S_ISDIR(tst.st_mode):
                raise OSError(f"废纸篓不是真实目录：{trash}")
            proc = run(["/usr/sbin/chown", "-RP", owner, str(backup)], capture_output=True)
            if proc.returncode != 0:
                raise OSError((_text(proc.stderr) or _text(proc.stdout)).strip() or f"chown 退出码 {proc.returncode}")
            stamp = datetime.now(TAIPEI).strftime("%Y-%m-%d %H%M%S")
            target = _unique_trash_target(trash, f"微信监控转发 {old_ver} {stamp}")
            os.rename(backup, target)
            trashed = target
        except (OSError, subprocess.SubprocessError):
            shutil.rmtree(backup, ignore_errors=True)
    shutil.rmtree(holder, ignore_errors=True)
    if trashed is not None:
        say(f"旧应用移进了废纸篓：{trashed.name}")
    say(f"新版本装好了：{dest}（版本 {app_version(dest)}）")


def main(argv: list) -> int:
    if len(argv) == 2 and argv[0] == "resign" and os.path.isabs(argv[1]):
        resign(Path(argv[1]))
        return 0
    if (len(argv) == 5 and argv[0] == "replace" and all(os.path.isabs(a) for a in argv[1:4])
            and OWNER.fullmatch(argv[4])):
        replace(Path(argv[1]), Path(argv[2]), Path(argv[3]), argv[4])
        return 0
    if (len(argv) == 5 and argv[0] == "replace-self" and all(os.path.isabs(a) for a in argv[1:4])
            and OWNER.fullmatch(argv[4])):
        replace_self(Path(argv[1]), Path(argv[2]), Path(argv[3]), argv[4])
        return 0
    print(USAGE, file=sys.stderr)
    return 2


def _text(data) -> str:
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
