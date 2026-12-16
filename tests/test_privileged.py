"""管理员脚本（wechat_privileged）和要密码的命令（wechat_pipeline.run_privileged 等）单测。

不跑真的 osascript、sudo、codesign --force：wechat_privileged 的命令一律注入假的 run；osascript 换成临时目录里的
假脚本（照 AppleScript 规则取出 do shell script 的 shell，用 /bin/sh -c 跑，不提权）；假的 WeChat.app 都在临时目录里。

用法：.venv/bin/python tests/test_privileged.py
"""
import contextlib, importlib.util, io, os, plistlib, re, shlex, shutil, subprocess, sys, tempfile
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
from checks import check, raises, tmpdir, write_json, summary

HOME = tmpdir()  # 家目录、配置目录指到临时目录：KEYS_FILE 等在导入时按 HOME 定位，别碰真的 ~/.wechat-cli
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})
os.environ.pop("WEEXPORTER_APP", None)

import wechat_pipeline as pipeline
import wechat_privileged as priv

# 假的 sudo（导入后马上换，别跑到真的）：把参数记进同目录的 argv（\0 分隔），核对 -u '#<当前 uid>'，
# 去掉这两个参数直接跑后面的命令——测试里本来就是当前用户，不提权、不换用户。
SUDO_DIR = tmpdir()
pipeline.SUDO = str(SUDO_DIR / "sudo")
Path(pipeline.SUDO).write_text('#!/bin/sh\nprintf \'%s\\0\' "$@" > "$(dirname "$0")/argv"\n'
                               '[ "$1" = "-u" ] && [ "$2" = "#$(id -u)" ] || exit 99\nshift 2\nexec "$@"\n')
Path(pipeline.SUDO).chmod(0o755)

check("KEYS_FILE 在临时 HOME 下", str(pipeline.KEYS_FILE).startswith(str(HOME)), pipeline.KEYS_FILE)


def fake_app(folder: Path, version: str, marker: str) -> Path:
    """临时目录里的假 WeChat.app：Info.plist 带版本，Contents/marker 记是哪一个。"""
    app = folder / "WeChat.app"
    (app / "Contents").mkdir(parents=True)
    with open(app / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleIdentifier": "com.tencent.xinWeChat", "CFBundleShortVersionString": version}, f)
    (app / "Contents" / "marker").write_text(marker)
    return app


def done(argv, code=0, out=b"", err=b""):
    return subprocess.CompletedProcess(argv, code, out, err)


def quiet(fn):
    """跑 fn，收起它的 stdout / stderr；返回 (退出码或 None, 输出)。"""
    buf = io.StringIO()
    code = None
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            fn()
        except SystemExit as e:
            code = e.code
    return code, buf.getvalue()


# ---------- resign ----------
check("priv.STAGING_BASE 默认是 /private/var/tmp", priv.STAGING_BASE == "/private/var/tmp", priv.STAGING_BASE)
priv.STAGING_BASE = str(tmpdir())  # 单测改指临时目录（与假「应用程序」同卷），别写真的 /private/var/tmp
CODESIGN = "/usr/bin/codesign"
ALLOW = "com.apple.security.get-task-allow"
ORIGINAL = {"com.apple.security.app-sandbox": False}


class FakeCodesign:
    """假的 codesign：只认 resign 会跑的四种绝对路径调用，别的一律当错（防止漏网跑了真命令或裸 codesign）。"""

    def __init__(self, keep_allow=True, sign_code=0, adhoc=False, after_ents=None):
        self.calls, self.signed, self.ent_file, self.ent_parent = [], None, None, None
        self.keep_allow, self.sign_code, self.adhoc, self.after_ents = keep_allow, sign_code, adhoc, after_ents

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:2] == [CODESIGN, "-dv"]:
            info = b"Signature=adhoc\nTeamIdentifier=not set\n" if self.adhoc else b"TeamIdentifier=5A4RE8SF68\n"
            return done(argv, err=b"Executable=/x/WeChat\nIdentifier=com.tencent.xinWeChat\n" + info)
        if argv[:5] == [CODESIGN, "-d", "--entitlements", "-", "--xml"]:
            if self.signed is None:  # 重签前：微信原来的
                ents = ORIGINAL
            elif self.after_ents is not None:  # 模拟签完后 entitlements 被篡改（如保留 allow 但丢了别的键）
                ents = self.after_ents
            else:  # 重签后复查
                ents = self.signed if self.keep_allow else {k: v for k, v in self.signed.items() if k != ALLOW}
            return done(argv, out=plistlib.dumps(ents, fmt=plistlib.FMT_XML), err=b"Executable=/x/WeChat\n")
        if argv[:2] == [CODESIGN, "--force"]:
            self.ent_file = Path(argv[argv.index("--entitlements") + 1])
            self.ent_parent = self.ent_file.parent
            self.signed = plistlib.loads(self.ent_file.read_bytes())
            if self.sign_code:
                return done(argv, self.sign_code, err=b"/x/WeChat.app: Operation not permitted\n")
            return done(argv, err=b"/x/WeChat.app: replacing existing signature\n")
        if argv[:2] == [CODESIGN, "--verify"]:
            return done(argv)
        raise AssertionError("没想到的命令：%r" % argv)


app = fake_app(tmpdir(), "4.2.1", "old")
cs = FakeCodesign()
saved_tmpdir = os.environ.get("TMPDIR")
os.environ["TMPDIR"] = str(tmpdir() / "untrusted-tmpdir")  # 即使 TMPDIR 指向不可信/不存在处，resign 也必须落进 STAGING_BASE
try:
    code, out = quiet(lambda: priv.resign(app, run=cs))
finally:
    if saved_tmpdir is None:
        os.environ.pop("TMPDIR", None)
    else:
        os.environ["TMPDIR"] = saved_tmpdir
sign = [c for c in cs.calls if c[:2] == [CODESIGN, "--force"]]
check("resign 成功：不退出", code is None, out)
check("resign 全程使用 /usr/bin/codesign 绝对路径，签名只签最外层（不含 --deep）",
      sign == [[CODESIGN, "--force", "--sign", "-", "--entitlements", str(cs.ent_file), str(app)]]
      and all(c[0] == CODESIGN for c in cs.calls)
      and not any("--deep" in c for c in cs.calls), cs.calls)
check("resign 临时 entitlements 落在 STAGING_BASE（不受调用方 TMPDIR 影响）",
      cs.ent_parent == Path(priv.STAGING_BASE), cs.ent_parent)
check("resign 写进 --entitlements 的 plist：原来的键 + get-task-allow: True",
      cs.signed == {"com.apple.security.app-sandbox": False, ALLOW: True}, cs.signed)
check("resign 签完删掉临时 entitlements 文件", cs.ent_file is not None and not cs.ent_file.exists(), cs.ent_file)
check("resign 签完复查 entitlements、codesign --verify",
      cs.calls.index(sign[0]) < cs.calls.index([CODESIGN, "-d", "--entitlements", "-", "--xml", str(app)], cs.calls.index(sign[0]))
      and [CODESIGN, "--verify", str(app)] in cs.calls, cs.calls)
check("resign 开头记下重签前的版本和腾讯 Team ID", out.startswith("重签前：版本 4.2.1，签名 5A4RE8SF68\n"), out)
check("resign 把 codesign 的输出写进日志", "replacing existing signature" in out, out)

code, out = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=FakeCodesign(adhoc=True)))
check("resign ad-hoc 签名的记成 ad-hoc", code is None and out.startswith("重签前：版本 4.2.1，签名 ad-hoc\n"), out)

cs = FakeCodesign(keep_allow=False)
code, out = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=cs))
check("resign 签完复查没有 get-task-allow → 非 0 退出，说明原因", code not in (None, 0) and "get-task-allow" in out, (code, out))

cs_tampered = FakeCodesign(after_ents={ALLOW: True})  # get-task-allow 虽为 True，但原有键被剥掉或注入了新键
code, out = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=cs_tampered))
check("resign 签完复查完整字典相等：原有权限丢失或被注入额外键 → 非 0 退出，不再 verify",
      code not in (None, 0) and not any(c[:2] == [CODESIGN, "--verify"] for c in cs_tampered.calls), (code, out, cs_tampered.calls))

saved_sb = priv.STAGING_BASE
sym_sb = tmpdir() / "sym-staging"
sym_sb.symlink_to(tmpdir())
try:
    priv.STAGING_BASE = str(sym_sb)
    cs_sym = FakeCodesign()
    code_sym, out_sym = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=cs_sym))
    priv.STAGING_BASE = str(tmpdir() / "missing-staging")
    cs_miss = FakeCodesign()
    code_miss, out_miss = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=cs_miss))
finally:
    priv.STAGING_BASE = saved_sb
check("resign STAGING_BASE 是符号链接或不存在 → 非 0 退出，不调 codesign --force",
      code_sym not in (None, 0) and code_miss not in (None, 0)
      and not any(c[:2] == [CODESIGN, "--force"] for c in cs_sym.calls + cs_miss.calls),
      (code_sym, out_sym, code_miss, out_miss))

cs = FakeCodesign(sign_code=1)
code, out = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=cs))
check("resign codesign 失败 → 非 0 退出，原话（Operation not permitted）进日志、不再复查",
      code not in (None, 0) and "/x/WeChat.app: Operation not permitted" in out
      and not any(c[:2] == [CODESIGN, "--verify"] for c in cs.calls) and not cs.ent_file.exists(), (code, out))


def broken_ents(argv, **kw):
    if argv[:2] == [CODESIGN, "-dv"]:
        return done(argv, err=b"TeamIdentifier=5A4RE8SF68\n")
    if argv[:2] == [CODESIGN, "-d"]:
        return done(argv, out=b"<?xml not a plist")
    raise AssertionError("读不懂 entitlements 时不该再签：%r" % argv)

code, out = quiet(lambda: priv.resign(fake_app(tmpdir(), "4.2.1", "x"), run=broken_ents))
check("resign entitlements 读不懂 → 非 0 退出，不签（免得丢了微信原来的权限）", code not in (None, 0) and out.strip(), (code, out))


# ---------- replace ----------


def fake_ditto(fail=False):
    """假的 ditto 用 copytree、chown 只记下；顺手记下 ditto 时暂存目录的权限。"""
    calls, modes = [], []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[0] == "/usr/bin/ditto":
            modes.append(Path(argv[2]).parent.stat().st_mode & 0o777)
            shutil.copytree(argv[1], argv[2])
            if fail:
                raise OSError("磁盘满了")
        elif argv[0] != "/usr/sbin/chown":
            raise AssertionError("没想到的命令：%r" % argv)
        return done(argv)
    return run, calls, modes


def setup_replace(with_old=True):
    """假的「应用程序」「废纸篓」；应用程序里事先放一个旧的固定暂存名 .WeChat.app.new，是指向别处的符号链接。"""
    base = tmpdir()
    apps, trash, elsewhere = base / "Applications", base / ".Trash", base / "别处"
    for d in (apps, trash, elsewhere):
        d.mkdir()
    (apps / ".WeChat.app.new").symlink_to(elsewhere)
    if with_old:
        fake_app(apps, "4.1.11", "old")
    return fake_app(base / "mnt", "4.2.1", "new"), apps / "WeChat.app", trash, elsewhere


def untouched(dest: Path, elsewhere: Path) -> bool:
    """事先放的符号链接原样还在、链到的目录里什么都没写进去，应用程序里也没留下别的暂存目录。"""
    planted = dest.parent / ".WeChat.app.new"
    rest = sorted(p.name for p in dest.parent.iterdir() if p != planted)
    return (planted.is_symlink() and planted.readlink() == elsewhere and list(elsewhere.iterdir()) == []
            and rest == (["WeChat.app"] if dest.exists() else []))


new, dest, trash, elsewhere = setup_replace()
run, calls, modes = fake_ditto()
code, out = quiet(lambda: priv.replace(new, dest, trash, "ray", run=run))
trashed = list(trash.iterdir())
staging = Path(calls[0][2]) if calls and len(calls[0]) == 3 else Path("/")
check("replace 成功：dest 换成新的", code is None and (dest / "Contents" / "marker").read_text() == "new", (code, out))
check("replace 旧的进废纸篓，名字「WeChat <旧版本> <台北时间>.app」",
      len(trashed) == 1 and re.fullmatch(r"WeChat 4\.1\.11 \d{4}-\d{2}-\d{2} \d{6}\.app", trashed[0].name)
      and (trashed[0] / "Contents" / "marker").read_text() == "old", trashed)
check("replace 复制进 STAGING_BASE 下这次新建的暂存目录（.WeChat.app.<随机>，0700）里的 WeChat.app，不在「应用程序」里",
      calls[0] == ["/usr/bin/ditto", str(new), str(staging)] and staging.name == "WeChat.app"
      and staging.parent.parent == Path(priv.STAGING_BASE) and staging.parent.name.startswith(".WeChat.app.")
      and modes == [0o700], (calls, modes))
check("replace 用完删掉暂存目录；一次 os.rename 换上，事先放的 .WeChat.app.new 符号链接不动、链到的地方没被写进东西",
      not staging.parent.exists() and untouched(dest, elsewhere), sorted(p.name for p in dest.parent.iterdir()))
check("replace 新的 chown -RP <owner>:admin，旧的 chown -RP <owner>（都用绝对路径、不解引用软链）",
      ["/usr/sbin/chown", "-RP", "ray:admin", str(staging)] in calls
      and ["/usr/sbin/chown", "-RP", "ray", str(dest)] in calls, calls)
check("台北时区是 +08:00", priv.TAIPEI.utcoffset(None).total_seconds() == 8 * 3600, priv.TAIPEI)

new, dest, trash, elsewhere = setup_replace()
run, calls, modes = fake_ditto(fail=True)
code, out = quiet(lambda: priv.replace(new, dest, trash, "ray", run=run))
check("replace ditto 出错 → 非 0 退出，说明原因", code not in (None, 0) and "磁盘满了" in out, (code, out))
check("replace ditto 出错 → 旧的原样不动、暂存目录删掉、废纸篓是空的、符号链接不动",
      (dest / "Contents" / "marker").read_text() == "old" and untouched(dest, elsewhere) and list(trash.iterdir()) == [],
      sorted(p.name for p in dest.parent.iterdir()))

new, dest, trash, elsewhere = setup_replace(with_old=False)
run, calls, modes = fake_ditto()
code, out = quiet(lambda: priv.replace(new, dest, trash, "ray", run=run))
check("replace 没装过微信：直接装上，废纸篓不动",
      code is None and (dest / "Contents" / "marker").read_text() == "new" and list(trash.iterdir()) == []
      and untouched(dest, elsewhere) and not any(c == ["/usr/sbin/chown", "-RP", "ray", str(dest)] for c in calls), (code, out, calls))

new, dest, trash, elsewhere = setup_replace()
gone = trash / "不在"
run, calls, modes = fake_ditto()
code, out = quiet(lambda: priv.replace(new, dest, gone, "ray", run=run))
check("replace 旧的挪不走（废纸篓不在）→ 非 0 退出，旧的原样不动、暂存目录删掉",
      code not in (None, 0) and (dest / "Contents" / "marker").read_text() == "old"
      and untouched(dest, elsewhere) and not gone.exists(), (code, out))

# stdout 的读端关掉（管道断了）：ditto 只记下、不真建 staging → 最后 os.rename(staging, dest) 失败；
# 回滚必须在任何 say 之前发生，且 say 不能被 BrokenPipeError 带崩，否则「应用程序」里就没有微信了。
new, dest, trash, elsewhere = setup_replace()
def no_staging(argv, **kw):  # noqa: E306  ditto 不真建，chown 只记下
    if argv[0] in ("/usr/bin/ditto", "/usr/sbin/chown"):
        return done(argv)
    raise AssertionError("没想到的命令：%r" % argv)
rfd, wfd = os.pipe()
os.close(rfd)  # 读端先关：之后往 wfd 写就 BrokenPipeError
wf, saved, code = os.fdopen(wfd, "w"), sys.stdout, None
try:
    sys.stdout = wf
    try:
        priv.replace(new, dest, trash, "ray", run=no_staging)
    except SystemExit as e:
        code = e.code
finally:
    sys.stdout = saved
    try:
        wf.close()
    except OSError:
        pass
check("replace stdout 读端关掉：say 不被 BrokenPipeError 带崩，旧微信已回到「应用程序」，废纸篓空",
      code not in (None, 0) and (dest / "Contents" / "marker").read_text() == "old"
      and list(trash.iterdir()) == [] and untouched(dest, elsewhere), (code, list(trash.iterdir())))

# STAGING_BASE 不可用（这里用不存在的路径）→ 退回 dest 同目录建暂存，功能照旧
new, dest, trash, elsewhere = setup_replace()
saved_base = priv.STAGING_BASE
priv.STAGING_BASE = str(dest.parent / "根本没有这个目录")
try:
    run, calls, modes = fake_ditto()
    code, out = quiet(lambda: priv.replace(new, dest, trash, "ray", run=run))
    fb_staging = Path(calls[0][2]) if calls else Path("/")
finally:
    priv.STAGING_BASE = saved_base
check("replace STAGING_BASE 不可用 → 退回 dest 同目录建暂存，仍然成功、用完删掉",
      code is None and (dest / "Contents" / "marker").read_text() == "new"
      and fb_staging.parent.parent == dest.parent and fb_staging.parent.name.startswith(".WeChat.app.")
      and not fb_staging.parent.exists(), (code, calls))

# STAGING_BASE 和 dest 同目录都建不了 → 非 0 退出，什么命令都没跑，旧的原样不动
new, dest, trash, elsewhere = setup_replace()
saved_base = priv.STAGING_BASE
priv.STAGING_BASE = str(dest.parent / "也没有")
dest.parent.chmod(0o555)
try:
    run, calls, modes = fake_ditto()
    code, out = quiet(lambda: priv.replace(new, dest, trash, "ray", run=run))
finally:
    dest.parent.chmod(0o755)
    priv.STAGING_BASE = saved_base
check("replace 建不了暂存目录 → 非 0 退出，什么命令都没跑，旧的原样不动",
      code not in (None, 0) and calls == [] and (dest / "Contents" / "marker").read_text() == "old" and untouched(dest, elsewhere),
      (code, out, calls))

# 防护 1：旧 dest 本身是符号链接（指向真实目录或悬空软链）→ 拒绝、不跑 chown
for dangling in (False, True):
    new, dest, trash, elsewhere = setup_replace(with_old=False)
    target_sym = (elsewhere / "missing") if dangling else elsewhere
    dest.symlink_to(target_sym)
    run, calls, _ = fake_ditto()
    code, out = quiet(lambda: priv.replace(new, dest, trash, "ray", run=run))
    check(f"replace 旧 dest 是{'悬空' if dangling else ''}符号链接 → 非 0 拒绝，未调 chown",
          code not in (None, 0) and not any(c[0] == "/usr/sbin/chown" for c in calls)
          and dest.is_symlink() and list(elsewhere.iterdir()) == [], (code, out, calls))

# 防护 2：旧 dest 内被种入非 owner 所有的硬链接（st_nlink > 1 且 st_uid != owner_uid）→ 拒绝、不跑 chown
new, dest, trash, elsewhere = setup_replace()
root_like = elsewhere / "pam_sudo"
root_like.write_text("auth sufficient pam_tid.so\n")
os.link(root_like, dest / "Contents" / "planted_hardlink")
run, calls, _ = fake_ditto()
code, out = quiet(lambda: priv.replace(new, dest, trash, "nobody", run=run))
check("replace 旧 dest 含非 owner 的硬链接（nlink>1, uid!=owner_uid）→ 非 0 拒绝，未调 chown",
      code not in (None, 0) and not any(c[0] == "/usr/sbin/chown" for c in calls), (code, out, calls))

# 防护 3：旧 dest 内含正常的包内符号链接（不跟随到外部硬链接）及 owner 自己的文件 → 放行，且 chown 用 -RP
new, dest, trash, elsewhere = setup_replace()
ext_hard = elsewhere / "ext_hard"
ext_hard.write_text("external")
os.link(ext_hard, elsewhere / "ext_hard2")  # 外部目录里有 nlink=2 的文件；若错误跟随软链就会误拒或越界
(dest / "Contents" / "Frameworks_link").symlink_to(elsewhere)
me = os.environ.get("USER") or Path.home().name
# 确认当前有效用户名能查到本机当前 uid，从而顺便测 owner 自己的硬链接也放行
import pwd as _pwd
my_name = _pwd.getpwuid(os.getuid()).pw_name
own_a = dest / "Contents" / "own_a"
own_a.write_text("mine")
os.link(own_a, dest / "Contents" / "own_b")
run, calls, _ = fake_ditto()
code, out = quiet(lambda: priv.replace(new, dest, trash, my_name, run=run))
check("replace 包内正常符号链接不跟随、owner 自身硬链接不误杀，且 chown 带 -RP",
      code is None and ["/usr/sbin/chown", "-RP", my_name, str(dest)] in calls, (code, out, calls))

# 防护 4：BaseException（如 KeyboardInterrupt）在旧微信已移入废纸篓、新微信尚未就位时抛出 → 仍回滚废纸篓并清理暂存目录
new, dest, trash, elsewhere = setup_replace()
real_rename = os.rename
holder_seen = []
def interrupt_second_rename(src, dst, *a, **kw):
    if Path(src).name == "WeChat.app" and Path(src).parent.name.startswith(".WeChat.app."):
        holder_seen.append(Path(src).parent)
        raise KeyboardInterrupt("模拟中断")
    return real_rename(src, dst, *a, **kw)
run, calls, _ = fake_ditto()
os.rename = interrupt_second_rename
caught_kb = False
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        priv.replace(new, dest, trash, "ray", run=run)
except KeyboardInterrupt:
    caught_kb = True
finally:
    os.rename = real_rename
check("replace 遇 BaseException（KeyboardInterrupt）→ 废纸篓回滚恢复旧微信，且暂存目录清理干净",
      caught_kb and (dest / "Contents" / "marker").read_text() == "old"
      and list(trash.iterdir()) == [] and len(holder_seen) == 1 and not holder_seen[0].exists(),
      (caught_kb, holder_seen, list(trash.iterdir())))


# ---------- replace_self (微信监控转发.app 自更新) ----------
SELF_ID = "io.github.Ray-hola.weexporter".lower()


def fake_self_app(folder: Path, version: str, marker: str, bundle_id: str = SELF_ID, name: str = "微信监控转发.app") -> Path:
    app_p = folder / name
    (app_p / "Contents").mkdir(parents=True)
    with open(app_p / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version}, f)
    (app_p / "Contents" / "marker").write_text(marker)
    return app_p


def fake_self_runner(codesign_rc=0, ditto_fail=False):
    calls, modes = [], []

    def run_fn(argv, **kw):
        calls.append(list(argv))
        if argv[0] == "/usr/bin/ditto":
            modes.append(Path(argv[2]).parent.stat().st_mode & 0o777)
            shutil.copytree(argv[1], argv[2])
            if ditto_fail:
                raise OSError("磁盘空间不足")
            return done(argv)
        if argv[:3] == ["/usr/bin/xattr", "-drs", "com.apple.quarantine"]:
            return done(argv)
        if argv[:4] == ["/usr/bin/codesign", "--verify", "--deep", "--strict"]:
            return done(argv, codesign_rc, err=b"invalid signature\n" if codesign_rc else b"")
        if argv[0] == "/usr/sbin/chown":
            return done(argv)
        raise AssertionError("replace_self 未预期的命令：%r" % (argv,))

    return run_fn, calls, modes


def setup_self_replace(with_old=True, new_bundle_id=SELF_ID, dest_name="微信监控转发.app"):
    base = tmpdir()
    apps, trash, mnt = base / "Applications", base / ".Trash", base / "stage"
    for d in (apps, trash, mnt):
        d.mkdir()
    if with_old:
        fake_self_app(apps, "1.0.0", "old-self", name=dest_name)
    new_self = fake_self_app(mnt, "1.2.0", "new-self", bundle_id=new_bundle_id)
    return new_self, apps / dest_name, trash


new_s, dest_s, trash_s = setup_self_replace()
run_s, calls_s, modes_s = fake_self_runner()
code_s, out_s = quiet(lambda: priv.replace_self(new_s, dest_s, trash_s, my_name, run=run_s))
trashed_s = list(trash_s.iterdir())
staged_s = Path(calls_s[0][2])
check("replace_self 成功：dest 换成 1.2.0，暂存建在 dest.parent 下（0700）并已清理",
      code_s is None and (dest_s / "Contents" / "marker").read_text() == "new-self"
      and staged_s.parent.parent == dest_s.parent and staged_s.parent.name.startswith(".WeExporter.app.")
      and not staged_s.parent.exists() and modes_s == [0o700]
      and [p.name for p in dest_s.parent.iterdir()] == ["微信监控转发.app"],
      (code_s, out_s, calls_s, modes_s))
check("replace_self 依次执行 ditto、xattr 清 quarantine、codesign --deep --strict、chown，旧版移入废纸篓",
      ["/usr/bin/xattr", "-drs", "com.apple.quarantine", str(staged_s)] in calls_s
      and ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_s)] in calls_s
      and ["/usr/sbin/chown", "-RP", f"{my_name}:admin", str(staged_s)] in calls_s
      and len(trashed_s) == 1
      and re.fullmatch(r"微信监控转发 1\.0\.0 \d{4}-\d{2}-\d{2} \d{6}\.app", trashed_s[0].name)
      and (trashed_s[0] / "Contents" / "marker").read_text() == "old-self",
      (calls_s, trashed_s))

# dest.name 不是 微信监控转发.app → 拒绝
new_w, dest_w, trash_w = setup_self_replace(dest_name="WeChat.app")
run_w, calls_w, _ = fake_self_runner()
code_w, out_w = quiet(lambda: priv.replace_self(new_w, dest_w, trash_w, my_name, run=run_w))
check("replace_self 目标名不是 微信监控转发.app → 非 0 拒绝，不调任何命令、不改旧文件",
      code_w not in (None, 0) and calls_w == [] and (dest_w / "Contents" / "marker").read_text() == "old-self",
      (code_w, out_w, calls_w))

# Info.plist CFBundleIdentifier 不对 → 拒绝
new_b, dest_b, trash_b = setup_self_replace(new_bundle_id="com.example.other")
run_b, calls_b, _ = fake_self_runner()
code_b, out_b = quiet(lambda: priv.replace_self(new_b, dest_b, trash_b, my_name, run=run_b))
check("replace_self CFBundleIdentifier 不匹配 → 非 0 拒绝，旧应用完好",
      code_b not in (None, 0) and calls_b == [] and (dest_b / "Contents" / "marker").read_text() == "old-self",
      (code_b, out_b))

# codesign --verify --deep --strict 失败 → 拒绝，不碰旧 dest，清理暂存
new_c, dest_c, trash_c = setup_self_replace()
run_c, calls_c, _ = fake_self_runner(codesign_rc=1)
code_c, out_c = quiet(lambda: priv.replace_self(new_c, dest_c, trash_c, my_name, run=run_c))
check("replace_self codesign 校验失败 → 非 0 退出，旧应用原封不动、暂存已清",
      code_c not in (None, 0) and (dest_c / "Contents" / "marker").read_text() == "old-self"
      and [p.name for p in dest_c.parent.iterdir()] == ["微信监控转发.app"] and list(trash_c.iterdir()) == [],
      (code_c, out_c))

# 旧 dest 是符号链接或含非 owner 硬链接 → 拒绝
new_sl, dest_sl, trash_sl = setup_self_replace(with_old=False)
other_dir = tmpdir()
dest_sl.symlink_to(other_dir)
run_sl, calls_sl, _ = fake_self_runner()
code_sl, out_sl = quiet(lambda: priv.replace_self(new_sl, dest_sl, trash_sl, my_name, run=run_sl))
check("replace_self 旧 dest 是符号链接 → 非 0 拒绝，不调 ditto/chown",
      code_sl not in (None, 0) and calls_sl == [] and dest_sl.is_symlink(), (code_sl, out_sl))

new_hl, dest_hl, trash_hl = setup_self_replace()
hl_src = tmpdir() / "ext"
hl_src.write_text("x")
os.link(hl_src, dest_hl / "Contents" / "hardlinked")
run_hl, calls_hl, _ = fake_self_runner()
code_hl, out_hl = quiet(lambda: priv.replace_self(new_hl, dest_hl, trash_hl, "nobody", run=run_hl))
check("replace_self 旧 dest 含非 owner 硬链接 → 非 0 拒绝，不调 ditto/chown",
      code_hl not in (None, 0) and calls_hl == [], (code_hl, out_hl))

# 第 2 次 rename 失败（OSError）→ 立刻从 holder/old.app 回滚恢复旧 dest 并清理暂存目录
new_r, dest_r, trash_r = setup_self_replace()
run_r, _, _ = fake_self_runner()
orig_rename = os.rename
def fail_second_self_rename(src, dst, *a, **kw):
    if Path(src).name == "微信监控转发.app" and Path(src).parent.name.startswith(".WeExporter.app."):
        raise OSError("模拟第二次 rename 失败")
    return orig_rename(src, dst, *a, **kw)

os.rename = fail_second_self_rename
try:
    code_r, out_r = quiet(lambda: priv.replace_self(new_r, dest_r, trash_r, my_name, run=run_r))
finally:
    os.rename = orig_rename
check("replace_self 第二次 rename 失败 → 瞬间回滚恢复旧应用、暂存已清、废纸篓为空",
      code_r == 1 and (dest_r / "Contents" / "marker").read_text() == "old-self"
      and [p.name for p in dest_r.parent.iterdir()] == ["微信监控转发.app"]
      and list(trash_r.iterdir()) == [],
      (code_r, out_r, [p.name for p in dest_r.parent.iterdir()]))


# ---------- main ----------
for argv in ([], ["resign"], ["resign", "/a", "/b"], ["replace", "/a", "/b", "/c"], ["replace", "/a", "/b", "/c", "ray", "x"],
             ["replace-self", "/a", "/b", "/c"], ["replace-self", "/a", "b", "/c", my_name], ["replace-self", "/a", "/b", "/c", "-bad"],
             ["bogus", "/a"], ["resign", "WeChat.app"], ["replace", "/a", "b", "/c", "ray"], ["replace", "/a", "/b", "/c", "-x"]):
    got = []
    quiet(lambda argv=argv: got.append(priv.main(argv)))
    check("main 参数不对退出码 2：%r" % argv, got == [2], got)
r = subprocess.run([sys.executable, "-I", str(PROJ / "wechat_privileged.py")], capture_output=True, text=True, timeout=30)
check("python -I 直接跑得起来（只用标准库），不带参数退出码 2", r.returncode == 2 and "Traceback" not in r.stderr, r)
dispatched_self = []
orig_replace_self = priv.replace_self
priv.replace_self = lambda *a: dispatched_self.append(a)
try:
    rc_main_self = priv.main(["replace-self", "/a/new.app", "/Applications/微信监控转发.app", "/c/.Trash", my_name])
finally:
    priv.replace_self = orig_replace_self
check("main replace-self 合法参数分发到 replace_self 并返回 0",
      rc_main_self == 0 and dispatched_self == [(Path("/a/new.app"), Path("/Applications/微信监控转发.app"), Path("/c/.Trash"), my_name)],
      (rc_main_self, dispatched_self))


# ---------- privileged_script / run_privileged ----------
def fake_osascript(body: str) -> str:
    path = tmpdir() / "osascript"
    path.write_text(body)
    path.chmod(0o755)
    return str(path)


# 照 AppleScript 规则：取出 do shell script "…" 里的字符串，\\ \" \n \t \r 反转义，用 /bin/sh -c 跑（不提权）；
# shell 退出码非 0 时和真的一样报 execution error、osascript 退出 1，否则把 shell 的 stdout 当结果打印。
REAL_LIKE = "#!" + sys.executable + " -I\n" + r'''
import subprocess, sys
src = sys.argv[sys.argv.index("-e") + 1]
head = 'do shell script "'
assert src.startswith(head) and " with administrator privileges with prompt " in src, src
i, out = len(head), []
while src[i] != '"':
    if src[i] == "\\":
        i += 1
        out.append({"n": "\n", "t": "\t", "r": "\r"}.get(src[i], src[i]))
    else:
        out.append(src[i])
    i += 1
proc = subprocess.run(["/bin/sh", "-c", "".join(out)], capture_output=True, text=True)
if proc.returncode:
    sys.stderr.write("execution error: %s (%d)\n" % (proc.stderr.strip(), proc.returncode))
    sys.exit(1)
print(proc.stdout.rstrip("\n"))
'''
real_like = fake_osascript(REAL_LIKE)
pipeline.OSASCRIPT = real_like

odd = tmpdir() / "Users" / "张 三'x" / "Library" / "Application Support" / "WeExporter" / "setup-log"
odd.mkdir(parents=True)
log = odd / "1.log"
check("PRIV_TMP_DIR 默认是 /private/var/tmp", pipeline.PRIV_TMP_DIR == "/private/var/tmp", pipeline.PRIV_TMP_DIR)
script = pipeline.privileged_script("printf '%s' ok", log, "测试")
check("privileged_script：do shell script … prompt「测试」；含 euid==0→os.setuid(0) 提权跳板与 /private/var/tmp/weexporter.XXXXXXXXXX 模板；日志经当前 uid 的 tee 打开，无 >> / chown / 管道",
      script.startswith('do shell script "') and script.endswith(' with administrator privileges with prompt "测试"')
      and "os.geteuid() == 0 and os.setuid(0)" in script
      and "/usr/bin/mktemp" in script and "/private/var/tmp/weexporter.XXXXXXXXXX" in script
      and "/usr/bin/tee -a " in script and ("#%d" % os.getuid()) in script
      and ">>" not in script and "chown" not in script and " | " not in script, script)

pipeline.PRIV_TMP_DIR = str(tmpdir())  # 单测运行 run_privileged 时改指临时目录，不碰真实 /private/var/tmp
saved_tmpdir = os.environ.get("TMPDIR")
os.environ["TMPDIR"] = str(tmpdir() / "nonexistent-user-tmpdir")  # 验证 mktemp 不受调用方 TMPDIR 劫持
try:
    rc_ok = pipeline.run_privileged("printf '%s' ok", log, "测试")
finally:
    if saved_tmpdir is None:
        os.environ.pop("TMPDIR", None)
    else:
        os.environ["TMPDIR"] = saved_tmpdir
check("run_privileged 主目录带空格、中文、单引号且 TMPDIR 不可信：返回 0", rc_ok == 0, rc_ok)
check("run_privileged 输出写进日志，且 PRIV_TMP_DIR 下临时文件已删干净",
      log.read_text() == "ok" and list(Path(pipeline.PRIV_TMP_DIR).iterdir()) == [], log.read_text())
check("run_privileged 日志由以当前 uid 跑的 tee -a 打开，路径一字不差",
      (SUDO_DIR / "argv").read_bytes().decode().split("\0")[:-1] == ["-u", "#%d" % os.getuid(), "/usr/bin/tee", "-a", str(log)],
      (SUDO_DIR / "argv").read_bytes())

src = odd / "源 \"文件\" $(echo 坏) `x` \\n.txt"
src.write_text("内容")
log2 = odd / "2.log"
check("run_privileged 命令里也带这个路径（_shell_quote 过）照样拼对",
      pipeline.run_privileged("cat " + pipeline._shell_quote(str(src)), log2, "测试") == 0 and log2.read_text() == "内容",
      log2.read_text() if log2.exists() else None)
log3 = odd / "3.log"
check("run_privileged 命令的退出码原样返回，stderr 也进日志",
      pipeline.run_privileged("echo 坏了 >&2; exit 7", log3, "测试") == 7 and log3.read_text() == "坏了\n", log3.read_text())
log4 = odd / "4.log"
check("run_privileged 用 && 连起来的整串命令的输出都进日志",
      pipeline.run_privileged("echo a && echo b", log4, "测试") == 0 and log4.read_text() == "a\nb\n", log4.read_text())
log6 = odd / "6.log"
check("run_privileged 命令输出里的 exit= 冒充不了退出码，只进日志",
      pipeline.run_privileged("echo exit=0; exit 5", log6, "测试") == 5 and log6.read_text() == "exit=0\n", log6.read_text())
log7 = odd / "7.log"
check("run_privileged 命令拿不到写 exit= 的 fd 3",
      pipeline.run_privileged("echo exit=0 >&3; exit 6", log7, "测试") == 6 and "exit=0" not in log7.read_text(), log7.read_text())
log5 = odd / "5.log"
log5.write_text("开始 2026-12-15 10:00:00\n")
check("run_privileged 接在日志已有内容后面写，不清掉调用方先写的开头",
      pipeline.run_privileged("printf '%s' ok", log5, "测试") == 0 and log5.read_text() == "开始 2026-12-15 10:00:00\nok",
      log5.read_text())

# tee/sudo 失败：命令一律不许先跑（预检在前），exit 码照样回来 —— 用哨兵文件证明命令没跑
sentinel = odd / "ran"
sentinel_cmd = "printf x > " + pipeline._shell_quote(str(sentinel))
nodir = odd / "缺的目录" / "x.log"  # 父目录不存在：tee -a 开不了 → 预检失败
check("run_privileged 日志目录不在 → 返回 1（预检失败），命令没跑",
      not sentinel.exists() and pipeline.run_privileged(sentinel_cmd, nodir, "测试") == 1 and not sentinel.exists(),
      sentinel.exists())
noperm = odd / "只读目录"
noperm.mkdir()
slink = odd / "软链.log"
slink.symlink_to(noperm / "target.log")  # 软链指向当前用户写不进去的目录
noperm.chmod(0o555)
try:
    rc = pipeline.run_privileged(sentinel_cmd, slink, "测试")
finally:
    noperm.chmod(0o755)
check("run_privileged 日志是指向写不进去处的软链 → 返回 1（预检失败），命令没跑、软链目标没被建出来",
      rc == 1 and not sentinel.exists() and not (noperm / "target.log").exists(), (rc, sentinel.exists()))

# 预检过了之后 tee 才失败（竞态）：命令已经跑了，它的真实退出码仍要原样回来（不被 tee/sudo 的状态盖掉）
flaky = SUDO_DIR / "sudo-flaky"
flaky.write_text('#!/bin/sh\nd=$(dirname "$0"); n=$(cat "$d/n" 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > "$d/n"\n'
                 '[ "$1" = "-u" ] && [ "$2" = "#$(id -u)" ] || exit 99\nshift 2\n'
                 '[ "$n" -ge 2 ] && exit 1\nexec "$@"\n')  # 第 1 次（预检）放过，第 2 次（真写日志）失败
flaky.chmod(0o755)
saved_sudo = pipeline.SUDO
pipeline.SUDO = str(flaky)
log8 = odd / "8.log"
try:
    rc = pipeline.run_privileged(sentinel_cmd + "; exit 5", log8, "测试")
finally:
    pipeline.SUDO = saved_sudo
    (SUDO_DIR / "n").unlink(missing_ok=True)
check("run_privileged 预检过后 tee 再失败：命令跑了、它的退出码 5 照样回来",
      rc == 5 and sentinel.exists(), (rc, sentinel.exists()))
sentinel.unlink(missing_ok=True)

pipeline.OSASCRIPT = fake_osascript("#!/bin/sh\necho exit=3\n")
check("run_privileged 取 stdout 里的 exit=N", pipeline.run_privileged("true", log, "测试") == 3, None)
pipeline.OSASCRIPT = fake_osascript("#!/bin/sh\necho 'execution error: User canceled. (-128)' >&2\nexit 1\n")
check("run_privileged 点了取消 → PipelineError「已取消」",
      raises(lambda: pipeline.run_privileged("true", log, "测试"), pipeline.PipelineError, "已取消"), None)
for false_cancel in ("error: path /tmp/build-128/x failed", "bad flag --128", "code -1280"):
    pipeline.OSASCRIPT = fake_osascript(f"#!/bin/sh\necho '{false_cancel}' >&2\nexit 1\n")
    check(f"run_privileged stderr 含非取消码（{false_cancel}）→ 不误判为「已取消」",
          raises(lambda: pipeline.run_privileged("true", log, "测试"), pipeline.PipelineError, "没能弹出系统密码框"), false_cancel)
saved_priv_tmp = pipeline.PRIV_TMP_DIR
pipeline.OSASCRIPT = real_like
pipeline.PRIV_TMP_DIR = str(tmpdir() / "missing-priv-tmp")
try:
    mktemp_fail_sentinel = odd / "mktemp_fail_ran"
    rc_mk = pipeline.run_privileged("printf x > " + pipeline._shell_quote(str(mktemp_fail_sentinel)), log, "测试")
finally:
    pipeline.PRIV_TMP_DIR = saved_priv_tmp
check("run_privileged mktemp 失败 → 返回 1，且命令不跑", rc_mk == 1 and not mktemp_fail_sentinel.exists(), rc_mk)
pipeline.OSASCRIPT = fake_osascript("#!/bin/sh\necho exit=0\necho exit=5\n")
check("run_privileged stdout 不止一行 exit= → 不认（PipelineError）",
      raises(lambda: pipeline.run_privileged("true", log, "测试"), pipeline.PipelineError, "没能弹出系统密码框"), None)
pipeline.OSASCRIPT = fake_osascript("#!/bin/sh\nexit 0\n")
check("run_privileged stdout 什么都没有 → PipelineError「没能弹出系统密码框」",
      raises(lambda: pipeline.run_privileged("true", log, "测试"), pipeline.PipelineError, "没能弹出系统密码框"), None)
pipeline.OSASCRIPT = fake_osascript("#!/bin/sh\necho 第一行 >&2\necho 'syntax error: 最后一行' >&2\nexit 1\n")
check("run_privileged 没有 exit= 时带上 stderr 最后一行",
      raises(lambda: pipeline.run_privileged("true", log, "测试"), pipeline.PipelineError, "没能弹出系统密码框：syntax error: 最后一行"), None)
pipeline.OSASCRIPT = fake_osascript("#!/bin/sh\nexec sleep 5\n")
check("run_privileged 超时 → PipelineError「超时」",
      raises(lambda: pipeline.run_privileged("true", log, "测试", timeout=0.3), pipeline.PipelineError, "超时"), None)
pipeline.OSASCRIPT = str(tmpdir() / "没有这个程序")
check("run_privileged osascript 起不来 → PipelineError「没能弹出系统密码框」",
      raises(lambda: pipeline.run_privileged("true", log, "测试"), pipeline.PipelineError, "没能弹出系统密码框"), None)


# ---------- run_init_privileged ----------
pipeline.OSASCRIPT = real_like
pipeline.wechat_running = lambda: True
cli_dir = tmpdir() / "装 在'这"
cli_dir.mkdir()
cli = cli_dir / "wechat-cli"


def fake_cli(body: str) -> str:
    cli.write_text("#!/bin/sh\n" + body)
    cli.chmod(0o755)
    return str(cli)


state = pipeline.STATE_DIR
WRITE_KEYS = ('[ "$1 $2" = "init --force" ] || exit 9\nmkdir -p "$HOME/.wechat-cli"\n'
              'printf \'%s\' \'{"a.db": {"enc_key": "1", "salt": "2"}, "b.db": {"enc_key": "3", "salt": "4"}}\' > "$HOME/.wechat-cli/all_keys.json"\n'
              'echo "{}" > "$HOME/.wechat-cli/config.json"\necho "提取到 2 个数据库密钥"\n')
init_log = tmpdir() / "init.log"
check("run_init_privileged 返回 KEYS_FILE 的条目数，输出进日志",
      pipeline.run_init_privileged(fake_cli(WRITE_KEYS), init_log) == 2 and "提取到 2 个数据库密钥" in init_log.read_text(),
      init_log.read_text())
check("run_init_privileged 跑完 ~/.wechat-cli 交还当前用户、700，密钥与配置 600",
      oct(state.stat().st_mode & 0o777) == "0o700"
      and oct((state / "all_keys.json").stat().st_mode & 0o777) == "0o600", oct(state.stat().st_mode))

# 防护：init 期间若 ~/.wechat-cli 被换成符号链接 → init_command 拒绝执行 chown/chmod 并返回非 0
shutil.rmtree(state)
sym_target = tmpdir()
(sym_target / "secret.json").write_text("{}")
(sym_target / "secret.json").chmod(0o644)
SYMLINK_CLI = f'ln -s {pipeline._shell_quote(str(sym_target))} "$HOME/.wechat-cli"\n'
check("run_init_privileged ~/.wechat-cli 是符号链接 → PipelineError 拒绝，不改外部文件权限",
      raises(lambda: pipeline.run_init_privileged(fake_cli(SYMLINK_CLI), init_log), pipeline.PipelineError, "提取密钥失败")
      and (sym_target / "secret.json").stat().st_mode & 0o777 == 0o644,
      oct((sym_target / "secret.json").stat().st_mode & 0o777))
state.unlink(missing_ok=True)

scratch = tmpdir()
tempfile.tempdir = str(scratch)  # log 为 None 时的临时日志落在这里，看跑完删没删
try:
    got = pipeline.run_init_privileged(fake_cli(WRITE_KEYS))
    left = list(scratch.iterdir())
    fake_cli('echo "{" > "$HOME/.wechat-cli/all_keys.json"\n')
    bad = pipeline.run_init_privileged(str(cli))
    fake_cli('echo "task_for_pid failed: 5" >&2\nexit 1\n')
    failed = raises(lambda: pipeline.run_init_privileged(str(cli)), pipeline.PipelineError, "task_for_pid failed: 5")
    left_after_fail = list(scratch.iterdir())
finally:
    tempfile.tempdir = None
check("run_init_privileged 不给 log：写临时文件、跑完删掉", got == 2 and left == [], left)
check("run_init_privileged KEYS_FILE 读不懂算 0", bad == 0, bad)
check("run_init_privileged 退出码非 0 → PipelineError 带日志最后一行；临时日志照样删", failed and left_after_fail == [], left_after_fail)

pipeline.wechat_running = lambda: False
check("run_init_privileged 微信没在跑 → PipelineError",
      raises(lambda: pipeline.run_init_privileged(str(cli), init_log), pipeline.PipelineError, "请先打开并登录微信"), None)
pipeline.wechat_running = lambda: True
check("run_init_privileged 没装 wechat-cli → PipelineError",
      raises(lambda: pipeline.run_init_privileged(str(cli_dir / "没有"), init_log), pipeline.PipelineError, "还没有安装"), None)
check("_init_hint 删掉了（认错误归 wechat_diagnose）", not hasattr(pipeline, "_init_hint"), None)


# ---------- 发行版（内置 Python） ----------
check("开发版：bundled() 为 False", not pipeline.bundled(), None)
os.environ["WEEXPORTER_APP"] = ""
check("WEEXPORTER_APP 为空也不算发行版", not pipeline.bundled(), None)
os.environ["WEEXPORTER_APP"] = "/Applications/微信监控转发.app"
check("发行版：bundled() 为 True", pipeline.bundled(), None)
check("发行版 wechat_cli_bin 是包内 Python（配置了别的也一样）",
      pipeline.wechat_cli_bin() == sys.executable and pipeline.wechat_cli_bin("~/x/wechat-cli") == sys.executable, None)
check("发行版 cli_argv 走 wechat_cli_plus", pipeline.cli_argv(sys.executable) == [sys.executable, str(pipeline.PLUS)],
      pipeline.cli_argv(sys.executable))
check("发行版 init_argv 用 -I -m wechat_cli.main（R18）",
      pipeline.init_argv(sys.executable) == [sys.executable, "-I", "-m", "wechat_cli.main", "init", "--force"],
      pipeline.init_argv(sys.executable))
check("发行版 init_command 用 init_argv", pipeline.init_command(sys.executable).startswith(sys.executable + " -I -m wechat_cli.main init --force && "),
      pipeline.init_command(sys.executable))
check("发行版 voice_ready 看包内 Python 能不能 import pysilk", pipeline.voice_ready("/没有/wechat-cli") == (importlib.util.find_spec("pysilk") is not None), None)
find_spec = importlib.util.find_spec
importlib.util.find_spec = lambda name, *a: None if name == "pysilk" else find_spec(name, *a)
getattr(pipeline, "_voice_cache", {}).clear()
try:
    no_silk = pipeline.voice_ready(sys.executable)
finally:
    importlib.util.find_spec = find_spec
    getattr(pipeline, "_voice_cache", {}).clear()
check("发行版 没有 pysilk → 语音未就绪", no_silk is False, no_silk)
del os.environ["WEEXPORTER_APP"]

check("开发版 init_argv 照旧", pipeline.init_argv("/x/wechat-cli") == ["/x/wechat-cli", "init", "--force"], pipeline.init_argv("/x/wechat-cli"))
check("开发版 cli_argv 照旧（不是虚拟环境就直接调用）", pipeline.cli_argv("/x/wechat-cli") == ["/x/wechat-cli"], None)
check("开发版 wechat_cli_bin 配置优先、展开 ~", pipeline.wechat_cli_bin("~/x/wechat-cli") == str(HOME / "x" / "wechat-cli"), None)
odd_cli = "/x y/it's/wechat-cli"
init_cmd = pipeline.init_command(odd_cli)
check("开发版 init_command：wechat-cli 路径带空格、引号也拼对，后面接绝对路径 /usr/sbin/chown -RP 与 /bin/chmod -h",
      shlex.split(init_cmd.split(" && ")[0]) == [odd_cli, "init", "--force"]
      and " && /usr/sbin/chown -RP " in init_cmd
      and " && /bin/chmod -h 700 " in init_cmd
      and " && /bin/chmod -h 600 " in init_cmd, init_cmd)

summary()
