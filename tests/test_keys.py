"""4.2.x 提取密钥（wechat_keys）单测：pick_sdk 挑 SDK、extract 跑扫描器+转换、root 隔离与符号链接/硬链接防护、诊断对接。

全用桩：macos_dbkey_scan.py 换成只打印已知 --json 的桩脚本（不读真内存、不 sudo）；convert_keys.py 用 vendor 里真的那个端到端跑；
chown/chmod/pick_sdk 的外部命令一律走注入的假 run（记下调用，不真改所有权）；HOME 与 STAGING_BASE 全指临时目录，不碰真路径。

用法：.venv/bin/python tests/test_keys.py
"""
import contextlib, io, json, os, re, shlex, shutil, signal, stat, subprocess, sys
from pathlib import Path
from types import SimpleNamespace

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()  # 家目录指到临时目录：STATE_DIR / KEYS_FILE / CONFIG_FILE 在导入时按 HOME 定位，别碰真的 ~/.wechat-cli
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})
os.environ.pop("WEEXPORTER_APP", None)
os.environ.pop("SDKROOT", None)

import wechat_diagnose as diagnose
import wechat_keys as keys

check("STATE_DIR 在临时 HOME 下", str(keys.STATE_DIR).startswith(str(HOME)), keys.STATE_DIR)
check("STAGING_BASE 默认是 /private/var/tmp（root 粘滞目录）",
      getattr(keys, "STAGING_BASE", None) == "/private/var/tmp", getattr(keys, "STAGING_BASE", None))
STAGING = tmpdir()
keys.STAGING_BASE = str(STAGING)  # 单测改指临时目录，别碰真的 /private/var/tmp


def done(argv, code=0, out=b"", err=b""):
    return subprocess.CompletedProcess(argv, code, out, err)


def run_capturing(fn):
    """跑 fn，收起 stdout/stderr；返回 (返回值或退出码, 输出文本)。"""
    buf = io.StringIO()
    rc = None
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            rc = fn()
        except SystemExit as e:
            rc = e.code
    return rc, buf.getvalue()


def reset_state_dir(state_dir: Path | None = None):
    d = state_dir or keys.STATE_DIR
    if d.is_symlink() or d.is_file():
        d.unlink()
    elif d.exists():
        shutil.rmtree(d)


# ---------- 接线核对：SCANNER_DIR 指向 vendor，4+1 个文件都在 ----------
check("SCANNER_DIR 默认指向 vendor/weflow-dbkey（相对本模块）",
      keys.SCANNER_DIR == PROJ / "vendor" / "weflow-dbkey", keys.SCANNER_DIR)
check("vendor/weflow-dbkey 四个扫描器 + convert_keys + LICENSE 都在",
      all((keys.SCANNER_DIR / n).is_file() for n in
          ("macos_dbkey_scan.py", "_cli.py", "macos_find_blob.c", "macos_find_blob_multi.c", "convert_keys.py", "LICENSE")),
      sorted(p.name for p in keys.SCANNER_DIR.iterdir()))


# ---------- pick_sdk（按 major.minor 匹配，不信任外部 SDKROOT） ----------
DEV = "/Dev"
SDKS = ["/Dev/SDKs/MacOSX27.0.sdk", "/Dev/SDKs/MacOSX26.5.sdk"]
SWIFTC_60 = b"Apple Swift version 6.0.3 (swiftlang-6.0.3.1.10 clang-1600.0.30.1)\nTarget: arm64-apple-macosx15.0\n"
SWIFTC_633 = b"Apple Swift version 6.3.3 (swiftlang-6.3.3.1.2 clang-1700.0.13.3)\nTarget: arm64-apple-macosx15.0\n"


def sdk_stub(marker_by_sdk, swiftc=SWIFTC_60, dev=DEV, sdks=SDKS):
    """假 run：swiftc --version / xcode-select -p / ls SDK 列表 / 逐个 SDK grep 编译器版本，都可配。"""
    seen = []

    def run(argv, **kw):
        seen.append(list(argv))
        if argv[0] == keys.XCRUN and argv[1:] == ["swiftc", "--version"]:
            return done(argv, out=swiftc)
        if argv[0] == keys.XCODE_SELECT:
            return done(argv, out=(dev + "\n").encode())
        if argv[0] == keys.SH:  # [SH, "-c", cmd, "sh", <$1>]
            cmd, arg = argv[2], argv[4]
            if "ls -d" in cmd:
                return done(argv, out=("\n".join(sdks) + "\n").encode())
            if "grep" in cmd:
                return done(argv, out=marker_by_sdk.get(arg, "").encode())
        raise AssertionError("pick_sdk 没想到的命令：%r" % argv)
    return run, seen


M = "// swift-compiler-version: Apple Swift version %s (swiftlang-x clang-y)\n"
run, seen = sdk_stub({SDKS[0]: M % "6.1", SDKS[1]: M % "6.0.3"}, swiftc=SWIFTC_60)
check("pick_sdk 挑和编译器同版本的 SDK（跳过更新的那个）", keys.pick_sdk(run) == SDKS[1], (keys.pick_sdk(run), seen))

# 本机实况回归：编译器 6.3.3，默认 MacOSX27.0.sdk 是 6.4，MacOSX26.5.sdk 是 6.3.2（major.minor 对上 6.3）
run_63, _ = sdk_stub({SDKS[0]: M % "6.4", SDKS[1]: M % "6.3.2"}, swiftc=SWIFTC_633)
check("pick_sdk 按 major.minor 匹配：swiftc 6.3.3 挑中 6.3.2 的 MacOSX26.5.sdk（跳过 6.4）",
      keys.pick_sdk(run_63) == SDKS[1], keys.pick_sdk(run_63))

# 贪婪匹配防误中：6.3 不能把 6.30 当成同版本
run_630, _ = sdk_stub({SDKS[0]: M % "6.30.1", SDKS[1]: M % "6.4.0"}, swiftc=SWIFTC_633)
check("pick_sdk 6.3 不误配 6.30", keys.pick_sdk(run_630) is None, keys.pick_sdk(run_630))

# 调用方环境里的恶意 SDKROOT 不能被采信
os.environ["SDKROOT"] = "/tmp/evil.sdk"
try:
    run_evil, _ = sdk_stub({"/tmp/evil.sdk": M % "6.3.3", SDKS[0]: M % "6.4", SDKS[1]: M % "6.4"}, swiftc=SWIFTC_633)
    picked_evil = keys.pick_sdk(run_evil)
finally:
    os.environ.pop("SDKROOT", None)
check("pick_sdk 忽略调用方环境里的未授信 SDKROOT（只从 xcode-select -p 挑）", picked_evil is None, picked_evil)

run2, _ = sdk_stub({s: M % "6.1" for s in SDKS}, swiftc=SWIFTC_60)
check("pick_sdk 没有版本对得上 → None（让 clang 用默认）", keys.pick_sdk(run2) is None, None)

run3, seen3 = sdk_stub({}, swiftc=b"")  # swiftc --version 认不出版本
check("pick_sdk 认不出编译器版本 → None，不去枚举 SDK",
      keys.pick_sdk(run3) is None and seen3 == [[keys.XCRUN, "swiftc", "--version"]], seen3)


# ---------- extract 正常提取 + 环境净化 + Python 隔离参数 ----------
SALT = {"message/message_0.db": "01" * 16, "message/message_1.db": "02" * 16, "contact/contact.db": "03" * 16}
KEY = {"message/message_0.db": "a" * 64, "message/message_1.db": "b" * 64}  # contact 没有密钥
STUB_KEYS = {SALT["message/message_0.db"]: KEY["message/message_0.db"],
             SALT["message/message_1.db"]: KEY["message/message_1.db"],
             "ff" * 16: "c" * 64}
STUB_SCAN = "import json\nprint(json.dumps({'ok': True, 'count': %d, 'keys': %r}))\n" % (len(STUB_KEYS), STUB_KEYS)
ALL_KEYS = {rel: {"enc_key": KEY[rel]} for rel in KEY}


def make_scanner_dir(scan_code: str = STUB_SCAN):
    """假 scanner 目录：桩 macos_dbkey_scan.py + vendor 里真的 convert_keys.py。"""
    d = tmpdir()
    (d / "macos_dbkey_scan.py").write_text(scan_code, encoding="utf-8")
    shutil.copyfile(keys.SCANNER_DIR / "convert_keys.py", d / "convert_keys.py")
    return d


def make_db_dir():
    """假 db_storage：每个 .db 前 16 字节是已知 salt（<4096 字节，convert 不做 HMAC）。"""
    d = tmpdir() / "db_storage"
    for rel, salt in SALT.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(bytes.fromhex(salt) + b"\x00" * 84)
    return d


def extract_stub(sdk_version=None, on_scan=None):
    """假 run：chown/chmod 只记下不真跑；记下每次子进程的 argv 和 env；扫描器/转换脚本真跑。"""
    calls, envs, staging_seen = [], [], []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[0] in (keys.CHOWN, keys.CHMOD):
            return done(argv)
        if argv[0] == keys.XCRUN:
            return done(argv, out=SWIFTC_633 if sdk_version else b"")
        if argv[0] == keys.XCODE_SELECT:
            return done(argv, out=(DEV + "\n").encode())
        if argv[0] == keys.SH:
            cmd = argv[2]
            if "ls -d" in cmd:
                return done(argv, out=(SDKS[1] + "\n").encode())
            if "grep" in cmd:
                return done(argv, out=(M % sdk_version).encode() if sdk_version else b"")
        envs.append((list(argv), dict(kw.get("env") or {})))
        if any("macos_dbkey_scan.py" in str(a) for a in argv):
            staging_seen.extend(list(Path(keys.STAGING_BASE).iterdir()))
            if on_scan:
                on_scan()
        return subprocess.run(argv, capture_output=True, env=kw.get("env"))
    return run, calls, envs, staging_seen


SCANNER, DB = make_scanner_dir(), make_db_dir()
reset_state_dir()
keys.STATE_DIR.mkdir(parents=True, exist_ok=True)
OLD = {"old/old.db": {"enc_key": "f" * 64}}  # 旧 all_keys.json：跑完应被移成 .bak
keys.KEYS_FILE.write_text(json.dumps(OLD), encoding="utf-8")

# 故意污染调用方环境：验证 root 子进程只拿到最小白名单 env
poison = {
    "TMPDIR": "/evil/tmp",
    "CPATH": "/evil/include",
    "C_INCLUDE_PATH": "/evil/c_inc",
    "LIBRARY_PATH": "/evil/lib",
    "DEVELOPER_DIR": "/evil/dev",
    "SDKROOT": "/evil/sdk",
    "PYTHONPATH": "/evil/py",
}
saved_env = {k: os.environ.get(k) for k in poison}
os.environ.update(poison)
try:
    run, calls, envs, staging_seen = extract_stub()
    rc, out = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run))
finally:
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

leftover = list(Path(keys.STAGING_BASE).iterdir())
written = json.loads(keys.KEYS_FILE.read_text(encoding="utf-8"))
backup = keys.KEYS_FILE.with_name("all_keys.json.bak")
cfg = json.loads(keys.CONFIG_FILE.read_text(encoding="utf-8"))

check("extract 退出码 0（密钥数 > 0）", rc == 0, (rc, out))
check("extract 写出 wechat-cli 要的 all_keys.json（salt 匹配到的两个库，relpath→enc_key）", written == ALL_KEYS, written)
check("extract all_keys.json 权限 0600", oct(keys.KEYS_FILE.stat().st_mode & 0o777) == "0o600", oct(keys.KEYS_FILE.stat().st_mode))
check("extract 旧 all_keys.json 备份成 all_keys.json.bak（内容是旧的）", backup.is_file() and json.loads(backup.read_text()) == OLD, backup)
check("extract 备份也是 0600", backup.is_file() and oct(backup.stat().st_mode & 0o777) == "0o600",
      oct(backup.stat().st_mode) if backup.is_file() else None)
check("extract config.json 写了 db_dir 且权限 0600",
      cfg == {"db_dir": str(DB)} and oct(keys.CONFIG_FILE.stat().st_mode & 0o777) == "0o600", cfg)
check("extract stdout 有库名、数量和「提取到 2 个数据库密钥」",
      "message/message_0.db" in out and "message/message_1.db" in out
      and "没有密钥的库" in out and "contact/contact.db" in out
      and "提取到 2 个数据库密钥" in out, out)
check("extract stdout 没有任何 32+ 位 hex（明文密钥/salt 不进 stdout/日志）",
      re.search(r"[0-9a-fA-F]{32,}", out) is None, out)
check("extract 扫描时临时文件落在 STAGING_BASE 下，跑完清理干净",
      len(staging_seen) >= 1 and leftover == [], (staging_seen, leftover))

scan_calls = [(a, e) for a, e in envs if any("macos_dbkey_scan.py" in x for x in a)]
conv_calls = [(a, e) for a, e in envs if any("convert_keys.py" in x for x in a)]
check("extract 跑 macos_dbkey_scan.py 用 -EsB（禁用户 site-packages、不写 __pycache__）",
      len(scan_calls) == 1 and scan_calls[0][0][:3] == [sys.executable, "-EsB", str(SCANNER / "macos_dbkey_scan.py")],
      scan_calls)
check("extract 跑 convert_keys.py 用 -IB（隔离模式、不写 __pycache__）",
      len(conv_calls) == 1 and conv_calls[0][0][:3] == [sys.executable, "-IB", str(SCANNER / "convert_keys.py")],
      conv_calls)
check("extract 没在 scanner 目录里写出 __pycache__",
      not (SCANNER / "__pycache__").exists(), list(SCANNER.iterdir()))
expected_env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(HOME), "TMPDIR": str(STAGING), "LANG": "UTF-8"}
check("extract 子进程只拿最小白名单 env（CPATH/DEVELOPER_DIR/未授信 SDKROOT/TMPDIR 全被拦在门外）",
      len(scan_calls) == 1 and scan_calls[0][1] == expected_env
      and len(conv_calls) == 1 and conv_calls[0][1] == expected_env,
      (scan_calls, conv_calls))

# pick_sdk 挑中 SDK 时才把 SDKROOT 放进白名单 env
run_sdk, _, envs_sdk, _ = extract_stub(sdk_version="6.3.2")
rc_sdk, out_sdk = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_sdk))
check("extract pick_sdk 挑中 SDK 时才往子进程 env 放 SDKROOT",
      rc_sdk == 0 and envs_sdk[0][1].get("SDKROOT") == SDKS[1] and f"用 SDK：{SDKS[1]}" in out_sdk,
      (rc_sdk, envs_sdk))

check("extract 不用盲目递归的 chown -R，改用 chown -h 逐项交还验证过的条目与目录",
      not any("-R" in c for c in calls if c[0] == keys.CHOWN)
      and [keys.CHOWN, "-h", "ray", str(keys.STATE_DIR)] in calls
      and [keys.CHOWN, "-h", "ray", str(keys.KEYS_FILE)] in calls
      and [keys.CHOWN, "-h", "ray", str(backup)] in calls
      and [keys.CHOWN, "-h", "ray", str(keys.CONFIG_FILE)] in calls, calls)
check("extract chmod 一律带 -h（不跟随符号链接）：700 目录、600 密钥与配置文件",
      [keys.CHMOD, "-h", "700", str(keys.STATE_DIR)] in calls
      and [keys.CHMOD, "-h", "600", str(keys.KEYS_FILE)] in calls
      and [keys.CHMOD, "-h", "600", str(backup)] in calls
      and [keys.CHMOD, "-h", "600", str(keys.CONFIG_FILE)] in calls, calls)


# ---------- 关键回归（Finding 1 & 7）：已有旧 all_keys.json 时扫描失败或 0 匹配绝不误判成功 ----------
OLD18 = {("msg/m_%02d.db" % i): {"enc_key": ("%02x" % (i + 1)) * 32} for i in range(18)}
OLD_CFG = {"db_dir": "/old/account/db_storage"}

# (a) 已有 18 个旧密钥 + 旧 config.json，扫描器失败（returncode != 0）：
#     不跑 convert_keys.py、不改 config.json、清掉陈旧 all_keys.json（保留到 .bak）、报 0 个数据库密钥、退 1
FAIL_SCANNER = make_scanner_dir(
    "import json, sys\nprint(json.dumps({'ok': False, 'error': '没有找到运行中的微信（先启动并登录）'}))\nsys.exit(1)\n"
)
reset_state_dir()
keys.STATE_DIR.mkdir(parents=True, exist_ok=True)
keys.KEYS_FILE.write_text(json.dumps(OLD18), encoding="utf-8")
keys.CONFIG_FILE.write_text(json.dumps(OLD_CFG), encoding="utf-8")
run_f1, calls_f1, envs_f1, _ = extract_stub()
rc_f1, out_f1 = run_capturing(lambda: keys.extract(FAIL_SCANNER, DB, "ray", run=run_f1))
bak_f1 = keys.KEYS_FILE.with_name("all_keys.json.bak")
check("已有旧 all_keys.json 时扫描失败 → 退出码 1（不误报旧的 18 个密钥成功）",
      rc_f1 == 1 and "提取到 0 个数据库密钥" in out_f1 and "18" not in out_f1, (rc_f1, out_f1))
check("已有旧 all_keys.json 时扫描失败 → 跳过 convert_keys.py、不覆盖旧 config.json",
      not any("convert_keys.py" in str(a) for a, _ in envs_f1)
      and json.loads(keys.CONFIG_FILE.read_text(encoding="utf-8")) == OLD_CFG,
      (envs_f1, keys.CONFIG_FILE.read_text(encoding="utf-8")))
check("已有旧 all_keys.json 时扫描失败 → 陈旧 all_keys.json 已移至 .bak(0600)，key_count() 为 0，仍执行 chown/chmod",
      not keys.KEYS_FILE.exists() and keys.key_count() == 0
      and bak_f1.is_file() and json.loads(bak_f1.read_text(encoding="utf-8")) == OLD18
      and oct(bak_f1.stat().st_mode & 0o777) == "0o600"
      and [keys.CHOWN, "-h", "ray", str(keys.STATE_DIR)] in calls_f1,
      (keys.KEYS_FILE.exists(), bak_f1.exists(), calls_f1))

# (a2) 紧接着连续第二次失败重试：all_keys.json 已不在，但 .bak 里的 18 个旧密钥仍完好保留
rc_f1b, _ = run_capturing(lambda: keys.extract(FAIL_SCANNER, DB, "ray", run=extract_stub()[0]))
check("连续失败重试不会冲掉第一次备份的 all_keys.json.bak",
      rc_f1b == 1 and not keys.KEYS_FILE.exists()
      and bak_f1.is_file() and json.loads(bak_f1.read_text(encoding="utf-8")) == OLD18,
      bak_f1.exists())

# (b) 已有 18 个旧密钥 + 旧 config.json，扫描成功但 convert_keys 0 库匹配（换了新账号）：
#     不覆盖 config.json、不留陈旧 all_keys.json（保留到 .bak）、报 0 个数据库密钥、退 1
EMPTY_DB = tmpdir() / "db_storage"
EMPTY_DB.mkdir(parents=True)
reset_state_dir()
keys.STATE_DIR.mkdir(parents=True, exist_ok=True)
keys.KEYS_FILE.write_text(json.dumps(OLD18), encoding="utf-8")
keys.CONFIG_FILE.write_text(json.dumps(OLD_CFG), encoding="utf-8")
run_f2, calls_f2, _, _ = extract_stub()
rc_f2, out_f2 = run_capturing(lambda: keys.extract(SCANNER, EMPTY_DB, "ray", run=run_f2))
bak_f2 = keys.KEYS_FILE.with_name("all_keys.json.bak")
check("已有旧 all_keys.json 时转换 0 库匹配 → 退出码 1、报 0 个数据库密钥（不误报 18）",
      rc_f2 == 1 and "提取到 0 个数据库密钥" in out_f2 and "提取到 18" not in out_f2, (rc_f2, out_f2))
check("已有旧 all_keys.json 时转换 0 库匹配 → 陈旧 all_keys.json 移至 .bak，不覆盖旧 config.json，key_count() 为 0",
      not keys.KEYS_FILE.exists() and keys.key_count() == 0
      and bak_f2.is_file() and json.loads(bak_f2.read_text(encoding="utf-8")) == OLD18
      and json.loads(keys.CONFIG_FILE.read_text(encoding="utf-8")) == OLD_CFG
      and [keys.CHOWN, "-h", "ray", str(keys.STATE_DIR)] in calls_f2,
      (keys.KEYS_FILE.exists(), json.loads(keys.CONFIG_FILE.read_text(encoding="utf-8"))))


# ---------- Finding 4：输出措辞与 wechat_diagnose.recognize('keys', ...) 完整对接 & 零密钥泄露 ----------
# 1) 0 密钥（convert 0 匹配）：recognize('keys', out) 命中 NO_KEYS
rec_zero = diagnose.recognize("keys", out_f2)
check("0 密钥输出被 wechat_diagnose.recognize('keys', ...) 认成「没找到密钥」（NO_KEYS）",
      rec_zero["known"] and "没找到密钥" in rec_zero["cause"], rec_zero)

# 2) --json 扫描失败（stdout 写 {'ok': False, 'error': ...}，stderr 为空）：取出 error 原因，不丢诊断
NO_BLOB_SCANNER = make_scanner_dir(
    "import json, sys\n"
    "print(json.dumps({'ok': False, 'error': '没有在内存里找到密钥 blob（确认微信已登录并有聊天记录）'}))\n"
    "sys.exit(1)\n"
)
reset_state_dir()
rc_nb, out_nb = run_capturing(lambda: keys.extract(NO_BLOB_SCANNER, DB, "ray", run=extract_stub()[0]))
rec_nb = diagnose.recognize("keys", out_nb)
check("扫描器 --json 写 error 且 stderr 为空时：stdout 带出 error 原因，且 recognize 命中 NO_KEYS",
      rc_nb == 1 and "没有在内存里找到密钥 blob" in out_nb
      and rec_nb["known"] and "没找到密钥" in rec_nb["cause"], (out_nb, rec_nb))

# 3) 读内存被拒（macos_dbkey_scan.py 原话「调试/读内存被系统拒绝…」，不含 task_for_pid 字样）：
#    补上 task_for_pid 标记，使 recognize('keys', ...) 优先认成「微信没重签」而非误劝用户等半小时
DENIED_STDERR_SCANNER = make_scanner_dir(
    "import sys\n"
    "raise SystemExit('调试/读内存被系统拒绝：macOS 上需要关闭 SIP，或把微信 ad-hoc 重签。')\n"
)
reset_state_dir()
rc_den1, out_den1 = run_capturing(lambda: keys.extract(DENIED_STDERR_SCANNER, DB, "ray", run=extract_stub()[0]))
rec_den1 = diagnose.recognize("keys", out_den1)
check("读内存被拒（SystemExit 中文诊断）→ 输出含 task_for_pid，recognize 认成「读不了微信的内存」而非 NO_KEYS",
      rc_den1 == 1 and "task_for_pid" in out_den1 and "调试/读内存被系统拒绝" in out_den1
      and rec_den1["known"] and "读不了微信的内存" in rec_den1["cause"], (out_den1, rec_den1))

# 4) C 探针多行 stderr 含 'tfp failed'（末行是 hits=0），且 --json 里同时夹带假 keys 与 64 位 hex：
#    既要认出 tfp failed → task_for_pid，又绝不能泄露 keys 字段或 error 里的 32+ 位 hex！
LEAKY_TFP_SCANNER = make_scanner_dir(
    "import json, sys\n"
    "sys.stderr.write('pid 4321: tfp failed\\nhits=0\\n')\n"
    "print(json.dumps({'ok': False, 'error': 'seed salt ' + 'd'*64, 'keys': {'01'*16: 'e'*64}}))\n"
    "sys.exit(1)\n"
)
reset_state_dir()
rc_den2, out_den2 = run_capturing(lambda: keys.extract(LEAKY_TFP_SCANNER, DB, "ray", run=extract_stub()[0]))
rec_den2 = diagnose.recognize("keys", out_den2)
check("多行 stderr 含 tfp failed + JSON 含 keys/64hex → recognize 认成「读不了微信的内存」，且 32+hex 全遮成 <hex>、零密钥泄露",
      rc_den2 == 1 and "task_for_pid" in out_den2 and "<hex>" in out_den2
      and re.search(r"[0-9a-fA-F]{32,}", out_den2) is None
      and ("e" * 32) not in out_den2 and ("01" * 16) not in out_den2
      and rec_den2["known"] and "读不了微信的内存" in rec_den2["cause"],
      (out_den2, rec_den2))


# ---------- Finding 2：root 执行解析 <owner> 主目录（不写 /var/root）+ os.setuid(0) ----------
setuid_calls = []
keys._ensure_real_root(geteuid=lambda: 0, getuid=lambda: 501, setuid=setuid_calls.append)
check("euid=0 且真实 uid!=0（osascript 提权场景）→ 调 os.setuid(0) 让子进程 sudo -n 放行",
      setuid_calls == [0], setuid_calls)
setuid_calls.clear()
keys._ensure_real_root(geteuid=lambda: 0, getuid=lambda: 0, setuid=setuid_calls.append)
keys._ensure_real_root(geteuid=lambda: 501, getuid=lambda: 501, setuid=setuid_calls.append)
check("真实 uid 已是 0 或非 root 单测 → 不调 os.setuid", setuid_calls == [], setuid_calls)

check("_owner_home：euid=0 查不到用户（KeyError）→ 干净退出 1",
      run_capturing(lambda: keys._owner_home("ghost", euid=0, getpwnam=lambda u: (_ for _ in ()).throw(KeyError(u))))[0] == 1,
      None)
check("_owner_home：euid=0 返回非绝对路径或根目录 → 干净退出 1",
      run_capturing(lambda: keys._owner_home("ray", euid=0, getpwnam=lambda u: SimpleNamespace(pw_dir="relative/home")))[0] == 1
      and run_capturing(lambda: keys._owner_home("ray", euid=0, getpwnam=lambda u: SimpleNamespace(pw_dir="/")))[0] == 1,
      None)

# 模拟 root 运行时 HOME=/var/root，stub getpwnam('ray') 指到独立临时主目录 owner_home：
# 扫描器通过 os.path.expanduser('~') 应看到 owner_home（不是 /var/root），文件也写进 owner_home/.wechat-cli
fake_var_root = tmpdir() / "var_root"
fake_var_root.mkdir()
owner_home = tmpdir() / "Users_ray"
owner_home.mkdir()
HOME_CHECK_SCANNER = make_scanner_dir(
    "import json, os, sys\n"
    "h = os.path.expanduser('~')\n"
    "if h != %r:\n"
    "    print(json.dumps({'ok': False, 'error': 'wrong HOME: ' + h}))\n"
    "    sys.exit(1)\n"
    "print(json.dumps({'ok': True, 'count': %d, 'keys': %r}))\n" % (str(owner_home), len(STUB_KEYS), STUB_KEYS)
)
reset_state_dir()
saved_home_env = os.environ.get("HOME")
os.environ["HOME"] = str(fake_var_root)
try:
    run_root, calls_root, envs_root, _ = extract_stub()
    rc_root, out_root = run_capturing(
        lambda: keys.extract(
            HOME_CHECK_SCANNER, DB, "ray", run=run_root,
            euid=0, getpwnam=lambda name: SimpleNamespace(pw_dir=str(owner_home)) if name == "ray" else (_ for _ in ()).throw(KeyError(name)),
        )
    )
finally:
    os.environ["HOME"] = saved_home_env

owner_state = owner_home / ".wechat-cli"
check("模拟 root（euid=0, HOME=/var/root）：写进 <owner> 的 ~/.wechat-cli、给扫描器传 HOME=<owner_home>、不碰 /var/root",
      rc_root == 0
      and (owner_state / "all_keys.json").is_file()
      and json.loads((owner_state / "all_keys.json").read_text(encoding="utf-8")) == ALL_KEYS
      and json.loads((owner_state / "config.json").read_text(encoding="utf-8")) == {"db_dir": str(DB)}
      and not (fake_var_root / ".wechat-cli").exists()
      and not keys.KEYS_FILE.exists()
      and envs_root[0][1]["HOME"] == str(owner_home)
      and [keys.CHOWN, "-h", "ray", str(owner_state)] in calls_root,
      (rc_root, out_root, envs_root))


# ---------- Finding 6：~/.wechat-cli 符号链接 / 硬链接 / 特殊文件 / TOCTOU 竞态提权防护 ----------
elsewhere = tmpdir()
secret_file = elsewhere / "root_secret"
secret_file.write_text("TOP_SECRET", encoding="utf-8")
secret_file.chmod(0o640)

# 1) STATE_DIR 本身是符号链接 → 拒绝，目标目录不写任何东西，不调 chown/chmod
reset_state_dir()
target_dir = tmpdir()
keys.STATE_DIR.symlink_to(target_dir)
run_s1, calls_s1, _, _ = extract_stub()
rc_s1, out_s1 = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_s1))
check("防护：~/.wechat-cli 是符号链接 → 非 0 拒绝，目标目录未写入、未调 chown/chmod",
      rc_s1 == 1 and list(target_dir.iterdir()) == []
      and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_s1), (rc_s1, out_s1, calls_s1))
reset_state_dir()

# 2) owner 主目录（父目录）本身是符号链接 → 拒绝
sym_home = tmpdir() / "sym_home"
sym_home.symlink_to(target_dir)
rc_s2, _ = run_capturing(
    lambda: keys.extract(SCANNER, DB, "ray", run=extract_stub()[0],
                         euid=0, getpwnam=lambda u: SimpleNamespace(pw_dir=str(sym_home)))
)
check("防护：owner 主目录是符号链接 → 非 0 拒绝，目标目录未写入",
      rc_s2 == 1 and list(target_dir.iterdir()) == [], rc_s2)

# 3) all_keys.json 是指向外部敏感文件的符号链接 → 拒绝，不读进 .bak、不 chown/chmod
reset_state_dir()
keys.STATE_DIR.mkdir(parents=True)
keys.KEYS_FILE.symlink_to(secret_file)
run_s3, calls_s3, _, _ = extract_stub()
rc_s3, _ = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_s3))
check("防护：all_keys.json 是符号链接 → 非 0 拒绝，未复制成 .bak 泄密，原文件未改权限",
      rc_s3 == 1 and not (keys.STATE_DIR / "all_keys.json.bak").exists()
      and secret_file.read_text(encoding="utf-8") == "TOP_SECRET"
      and (secret_file.stat().st_mode & 0o777) == 0o640
      and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_s3), (rc_s3, calls_s3))

# 4) all_keys.json.bak 或 config.json 是符号链接 → 拒绝，不覆盖目标文件
for bad_name in ("all_keys.json.bak", "config.json"):
    reset_state_dir()
    keys.STATE_DIR.mkdir(parents=True)
    if bad_name == "all_keys.json.bak":
        keys.KEYS_FILE.write_text(json.dumps(OLD), encoding="utf-8")
    (keys.STATE_DIR / bad_name).symlink_to(secret_file)
    run_s4, calls_s4, _, _ = extract_stub()
    rc_s4, _ = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_s4))
    check(f"防护：{bad_name} 是符号链接 → 非 0 拒绝，目标文件未覆盖、未改权限",
          rc_s4 == 1 and secret_file.read_text(encoding="utf-8") == "TOP_SECRET"
          and (secret_file.stat().st_mode & 0o777) == 0o640
          and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_s4), (bad_name, rc_s4, calls_s4))

# 5) 目录内被种入硬链接（模拟 APFS 下 link 进来的系统文件，st_nlink > 1）→ 拒绝，绝不 chown 给用户
for hard_name in ("planted.json", "all_keys.json"):
    reset_state_dir()
    keys.STATE_DIR.mkdir(parents=True)
    os.link(secret_file, keys.STATE_DIR / hard_name)
    run_s5, calls_s5, _, _ = extract_stub()
    rc_s5, _ = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_s5))
    check(f"防护：目录内存在硬链接（{hard_name}, nlink>1）→ 非 0 拒绝，未调 chown/chmod",
          rc_s5 == 1 and secret_file.read_text(encoding="utf-8") == "TOP_SECRET"
          and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_s5), (hard_name, rc_s5, calls_s5))

# 6) 目录内存在非常规特殊文件（FIFO 命名管道）→ 拒绝
reset_state_dir()
keys.STATE_DIR.mkdir(parents=True)
os.mkfifo(keys.STATE_DIR / "evil.fifo")
run_s6, calls_s6, _, _ = extract_stub()
rc_s6, _ = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_s6))
check("防护：目录内存在特殊文件（FIFO）→ 非 0 拒绝，未调 chown/chmod",
      rc_s6 == 1 and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_s6), (rc_s6, calls_s6))

# 7) TOCTOU 竞态：扫描进行中攻击者把 ~/.wechat-cli 整个移走并换成含硬链接的新目录 → 检出 inode 变化并拒绝
reset_state_dir()
keys.STATE_DIR.mkdir(parents=True)
moved_aside = tmpdir() / "aside"


def swap_state_dir_during_scan():
    os.rename(keys.STATE_DIR, moved_aside)
    keys.STATE_DIR.mkdir()
    os.link(secret_file, keys.STATE_DIR / "pam_sudo.json")


run_race, calls_race, _, _ = extract_stub(on_scan=swap_state_dir_during_scan)
rc_race, out_race = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_race))
check("防护：扫描期间 ~/.wechat-cli 被偷梁换柱（TOCTOU）→ 检出目录替换并拒绝，不写入、不 chown 硬链接",
      rc_race == 1 and not keys.KEYS_FILE.exists()
      and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_race)
      and list(Path(keys.STAGING_BASE).iterdir()) == [],
      (rc_race, out_race, calls_race))
reset_state_dir()

# scanner 目录缺文件 → 非 0 退出，什么都没跑坏
bad_dir = tmpdir()
rc_bad, out_bad = run_capturing(lambda: keys.extract(bad_dir, DB, "ray", run=extract_stub()[0]))
check("extract scanner 目录不完整 → 非 0 退出，说明原因", rc_bad not in (None, 0) and "扫描器" in out_bad, (rc_bad, out_bad))


# ---------- Finding 7 & 8：dir_fd 描述符相对交还（geteuid==0 无 chmod/chown 子进程）+ SIGTERM/SIGHUP/提前失败清理与解锁 ----------
# 1) 真 root 模式（模拟 os.geteuid()==0）：全程经 dir_fd + os.fchmod/os.fchown 交还，零 chmod/chown 子进程；
#    且若扫描完成后（_verify_same_dir 通过的条件下）攻击者在子目录里放入其他 UID 的文件则拒绝。
sim_home = tmpdir() / "sim_root_home"
sim_home.mkdir()
sim_state = sim_home / ".wechat-cli"
sim_state.mkdir(mode=0o755)
(sim_state / "all_keys.json").write_text(json.dumps(OLD), encoding="utf-8")
(sim_state / "sub").mkdir(mode=0o755)
(sim_state / "sub" / "note.txt").write_text("ok", encoding="utf-8")

@contextlib.contextmanager
def simulated_real_root(fchown_record: list):
    """在非 root 单测进程里模拟 os.geteuid()==0：拦截 setuid(0)、fchown，并让临时 STAGING_BASE 通过 root 属主检查。"""
    real_geteuid, real_setuid, real_fchown, real_lstat = os.geteuid, os.setuid, os.fchown, os.lstat
    staging_resolved = str(STAGING)

    def fake_fchown(fd, uid, gid):
        st = os.fstat(fd)
        fchown_record.append(((st.st_dev, st.st_ino), uid, gid))

    def fake_lstat(p, *a, **kw):
        st = real_lstat(p, *a, **kw)
        if str(p) == staging_resolved:
            return SimpleNamespace(st_mode=st.st_mode, st_uid=0, st_gid=st.st_gid,
                                   st_dev=st.st_dev, st_ino=st.st_ino, st_nlink=st.st_nlink)
        return st

    os.geteuid = lambda: 0
    os.setuid = lambda _u: None
    os.fchown = fake_fchown
    os.lstat = fake_lstat
    try:
        yield
    finally:
        os.geteuid, os.setuid, os.fchown, os.lstat = real_geteuid, real_setuid, real_fchown, real_lstat


fchown_log = []
my_uid, my_gid = os.getuid(), os.getgid()
pwnam_sim = lambda u: SimpleNamespace(pw_dir=str(sim_home), pw_uid=my_uid, pw_gid=my_gid)
run_rr, calls_rr, _, _ = extract_stub()
with simulated_real_root(fchown_log):
    rc_rr, out_rr = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_rr, getpwnam=pwnam_sim))

state_ino = (sim_state.stat().st_dev, sim_state.stat().st_ino)
keys_ino = ((sim_state / "all_keys.json").stat().st_dev, (sim_state / "all_keys.json").stat().st_ino)
bak_ino = ((sim_state / "all_keys.json.bak").stat().st_dev, (sim_state / "all_keys.json.bak").stat().st_ino)
cfg_ino = ((sim_state / "config.json").stat().st_dev, (sim_state / "config.json").stat().st_ino)
sub_ino = ((sim_state / "sub").stat().st_dev, (sim_state / "sub").stat().st_ino)
check("真 root（geteuid==0）：不调任何 chmod/chown 子进程，全经 dir_fd 描述符 fchmod/fchown 交还所有条目与目录",
      rc_rr == 0
      and not any(c[0] in (keys.CHOWN, keys.CHMOD) for c in calls_rr)
      and (sim_state.stat().st_mode & 0o777) == 0o700
      and ((sim_state / "all_keys.json").stat().st_mode & 0o777) == 0o600
      and ((sim_state / "all_keys.json.bak").stat().st_mode & 0o777) == 0o600
      and ((sim_state / "config.json").stat().st_mode & 0o777) == 0o600
      and (keys_ino, my_uid, -1) in fchown_log
      and (bak_ino, my_uid, -1) in fchown_log
      and (cfg_ino, my_uid, -1) in fchown_log
      and (sub_ino, my_uid, -1) in fchown_log
      and fchown_log[-1] == (state_ino, my_uid, -1),
      (rc_rr, out_rr, calls_rr, fchown_log))

# 真 root 下目录内存在非 (0, pw_uid) 所有者的文件（如其他用户 uid=99999）→ 拒绝交还
fchown_foreign = []
pwnam_other = lambda u: SimpleNamespace(pw_dir=str(sim_home), pw_uid=88888, pw_gid=88888)
with simulated_real_root(fchown_foreign):
    rc_for, out_for = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=extract_stub()[0], getpwnam=pwnam_other))
check("真 root（geteuid==0）：目录内含非 (0, pw_uid) 所有者的文件 → 非 0 拒绝，不把异主文件 fchown 给 88888",
      rc_for == 1 and not any(u == 88888 for _, u, _ in fchown_foreign), (rc_for, out_for, fchown_foreign))

# 2) SIGTERM / SIGHUP 终止信号：扫描中途收到信号 → 转成 SystemExit(128+sig)，触发 finally 删光 STAGING_BASE 明文暂存，
#    并在 locked_root 提前中断时把已写出的 all_keys.json.bak / config.json 经 dir_fd 恢复 0600 + fchown 给原用户，最后还原信号处理器
for sig in (signal.SIGTERM, signal.SIGHUP):
    sig_home = tmpdir() / f"sig_home_{int(sig)}"
    sig_home.mkdir()
    sig_state = sig_home / ".wechat-cli"
    sig_state.mkdir(mode=0o700)
    (sig_state / "all_keys.json").write_text(json.dumps(OLD), encoding="utf-8")
    (sig_state / "config.json").write_text(json.dumps(OLD_CFG), encoding="utf-8")
    (sig_state / "config.json").chmod(0o644)

    abort_fchown = []
    prev_handler = signal.getsignal(sig)
    pwnam_sig = lambda u: SimpleNamespace(pw_dir=str(sig_home), pw_uid=my_uid, pw_gid=my_gid)
    run_sig, _, _, seen_sig = extract_stub(on_scan=lambda s=sig: signal.raise_signal(s))
    with simulated_real_root(abort_fchown):
        rc_sig, _ = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_sig, getpwnam=pwnam_sig))

    bak_p = sig_state / "all_keys.json.bak"
    cfg_p = sig_state / "config.json"
    bak_id = (bak_p.stat().st_dev, bak_p.stat().st_ino)
    cfg_id = (cfg_p.stat().st_dev, cfg_p.stat().st_ino)
    dir_st = sig_state.stat()
    dir_id = (dir_st.st_dev, dir_st.st_ino)
    # 交还给「原主」的 gid 是目录本来的 st_gid（_lock 记下的 orig_owner[1]）；macOS 新目录组继承父目录而非 os.getgid()，故不能拿 my_gid 当原主 gid
    dir_gid = dir_st.st_gid
    check(f"信号清理（{sig.name}）：退出码 {128 + int(sig)}，STAGING_BASE 明文暂存清零，.bak/config 恢复 0600+原主且先于 dir_fd 解锁，处理器已还原",
          rc_sig == 128 + int(sig)
          and len(seen_sig) >= 1 and list(Path(keys.STAGING_BASE).iterdir()) == []
          and signal.getsignal(sig) == prev_handler
          and (bak_p.stat().st_mode & 0o777) == 0o600
          and (cfg_p.stat().st_mode & 0o777) == 0o600
          and (bak_id, my_uid, -1) in abort_fchown
          and (cfg_id, my_uid, -1) in abort_fchown
          and abort_fchown[-1] == (dir_id, my_uid, dir_gid),
          (sig, rc_sig, list(Path(keys.STAGING_BASE).iterdir()), abort_fchown))

# 3) 备份完成后扫描子进程抛 OSError 提前 fail()：all_keys.json.bak 同样在 finally 中交还原主，不留在 root:0600 锁死
err_home = tmpdir() / "err_home"
err_home.mkdir()
err_state = err_home / ".wechat-cli"
err_state.mkdir(mode=0o700)
(err_state / "all_keys.json").write_text(json.dumps(OLD), encoding="utf-8")
err_fchown = []
pwnam_err = lambda u: SimpleNamespace(pw_dir=str(err_home), pw_uid=my_uid, pw_gid=my_gid)
def boom():
    raise OSError("扫描器启动失败")
run_err, _, _, _ = extract_stub(on_scan=boom)
with simulated_real_root(err_fchown):
    rc_err, out_err = run_capturing(lambda: keys.extract(SCANNER, DB, "ray", run=run_err, getpwnam=pwnam_err))
err_bak = err_state / "all_keys.json.bak"
err_bak_id = (err_bak.stat().st_dev, err_bak.stat().st_ino)
err_dir_st = err_state.stat()
err_dir_id = (err_dir_st.st_dev, err_dir_st.st_ino)  # 同上：原主 gid 取目录自身 st_gid，别用 os.getgid()
check("扫描阶段提前 fail()：STAGING_BASE 清零，且已生成的 all_keys.json.bak 经 dir_fd 交还原主后解锁目录",
      rc_err == 1 and list(Path(keys.STAGING_BASE).iterdir()) == []
      and err_bak.is_file() and (err_bak_id, my_uid, -1) in err_fchown
      and err_fchown[-1] == (err_dir_id, my_uid, err_dir_st.st_gid),
      (rc_err, out_err, err_fchown))


# ---------- key_count ----------
many = tmpdir() / "all_keys.json"
many.write_text(json.dumps({("%02d" % i) + "x" * 30: {"enc_key": "0" * 64} for i in range(18)}), encoding="utf-8")
check("key_count 18 条 → 18", keys.key_count(many) == 18, keys.key_count(many))
check("key_count 文件不在 → 0", keys.key_count(tmpdir() / "没有.json") == 0, None)
bad = tmpdir() / "坏.json"
bad.write_text("{ 不是 json", encoding="utf-8")
check("key_count 读不懂 → 0", keys.key_count(bad) == 0, None)


# ---------- extract_command ----------
cmd = keys.extract_command("ray", "/db dir/带 空格", "/py thon/bin/python")
parts = shlex.split(cmd)
check("extract_command 拼 <python> -IB <wechat_keys.py> extract <SCANNER_DIR> <db_dir> <owner>，带空格也拆得回来",
      parts == ["/py thon/bin/python", "-IB", str(keys.HERE / "wechat_keys.py"), "extract", str(keys.SCANNER_DIR), "/db dir/带 空格", "ray"],
      parts)
evil = keys.extract_command("ray", "/x; rm -rf ~ `whoami`", "/py")
check("extract_command 不漏 shell 注入（db_dir 里的 ; ` 被引号裹住，整体仍是一个参数）",
      shlex.split(evil)[-2] == "/x; rm -rf ~ `whoami`", shlex.split(evil))


# ---------- main ----------
for argv in ([], ["extract"], ["extract", "/a", "/b"], ["extract", "/a", "/b", "ray", "x"],
             ["bogus", "/a", "/b", "ray"], ["extract", "rel", "/b", "ray"], ["extract", "/a", "rel", "ray"],
             ["extract", "/a", "/b", "-bad"]):
    got, _ = run_capturing(lambda argv=argv: keys.main(argv))
    check("main 参数不对退出码 2：%r" % argv, got == 2, got)

r = subprocess.run([sys.executable, "-IB", str(PROJ / "wechat_keys.py")], capture_output=True, text=True, timeout=30)
check("python -IB 直接跑得起来（只用标准库、不写字节码），不带参数退出码 2",
      r.returncode == 2 and "Traceback" not in r.stderr, (r.returncode, r.stderr))

r_scan_help = subprocess.run([sys.executable, "-EsB", str(keys.SCANNER_DIR / "macos_dbkey_scan.py"), "--help"],
                             capture_output=True, text=True, timeout=30)
check("vendor 扫描器在 -EsB 下能正常 import _cli 且不生成 __pycache__",
      r_scan_help.returncode == 0 and not (keys.SCANNER_DIR / "__pycache__").exists(),
      (r_scan_help.returncode, r_scan_help.stderr, (keys.SCANNER_DIR / "__pycache__").exists()))

summary()
