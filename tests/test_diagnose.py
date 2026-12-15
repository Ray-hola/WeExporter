"""诊断单测（wechat_diagnose）：认错误（七种 + 先后顺序 + 第 2、6 种不串）、去敏、safe 整行删除兜底、诊断报告。
纯函数，不碰真实的微信、主目录、钥匙串。HOME、LOGNAME 指到临时值，默认的主目录和用户名也是假的。

用法：.venv/bin/python tests/test_diagnose.py
"""
import os, sys, unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config"), "LOGNAME": "tester9x"})  # getpass.getuser 先看 LOGNAME

import wechat_diagnose as D

R = D.recognize
CANCEL = "你在密码框点了取消"
APPMGMT = "「App 管理」权限没开，macOS 不让改微信"
MEMORY = "读不了微信的内存：微信没重签，或重签后没有完全退出再打开"
COMPILER = "编译密钥扫描探针失败：本机没装 macOS 命令行工具（Command Line Tools），或编译环境异常"
NOWECHAT = "没有找到运行中的微信：提取密钥时微信必须开着"
NODBDIR = "找不到微信的数据库目录：「完全磁盘访问权限」没开，或微信还没登录生成数据库"
NOKEY = "扫描读到了微信的内存，但没找到密钥：刚登录时密钥可能还没进内存"
NOMATCH = "密钥对不上这个账号（可能换了账号登录）"
DISK = "读不到微信的数据：「完全磁盘访问权限」没开"
UNKNOWN = "没认出来的错误"
SCAN0 = "Scan complete: 2521MB scanned, 746 regions, 0 unique keys\nMatched 0/0 keys to known DBs"
DATA_ERR = "PermissionError: [Errno 1] Operation not permitted: '/Users/x/Library/Containers/com.tencent.xinWeChat/Data'"

# —— 认错误：表里每一行各一条 ——
check("固定值", D.VERIFIED_WECHAT == ("4.2.0",) and D.STATE_LABELS == {"ok": "通过", "running": "进行中", "todo": "需要你操作",
      "failed": "失败", "unknown": "未确认", "skip": "不需要"}, (D.VERIFIED_WECHAT, D.STATE_LABELS))
r = R("sign", "osascript: execution error: User canceled. (-128)")
check("1 密码框取消", (r["cause"], r["known"]) == (CANCEL, True) and r["next"] == "要继续就再点一次，输入本机登录密码", r)
check("1 只有 -128 也算", R("sign", "error -128")["cause"] == CANCEL)
check("1 AES-128 这种不是 -128", (R("sign", "using AES-128-CBC")["cause"], R("sign", "using AES-128-CBC")["known"]) == (UNKNOWN, False))
r = R("sign", "codesign: /Applications/WeChat.app: Operation not permitted")
check("2 App 管理", (r["cause"], r["known"]) == (APPMGMT, True)
      and r["next"] == "打开「App 管理」，把「微信监控转发」的开关打开；弹出「想要修改其他 App」时点允许", r)
r = R("sign", "task_for_pid failed: 5")
check("3 读不了内存", (r["cause"], r["known"]) == (MEMORY, True) and r["next"] == "回到第 4 步重签，再完全退出微信、重新打开登录", r)
WEFLOW_DENIED = ("调试/读内存被系统拒绝：macOS 上需要关闭 SIP，或把微信 ad-hoc 重签"
                 "（sudo codesign --force --deep --sign - /Applications/WeChat.app）。本工具不替你改系统安全设置。")
r = R("keys", WEFLOW_DENIED)
check("3 读不了内存：weflow 中文诊断（不含 task_for_pid、含 WeChat.app 也不串到 App 管理）",
      (r["cause"], r["known"]) == (MEMORY, True) and r["next"] == "回到第 4 步重签，再完全退出微信、重新打开登录", r)

# 3b/3c/3d：编译探针失败（缺命令行工具）与扫描前失败（微信没开、找不到库目录），即使后面跟了「提取到 0 个数据库密钥」也不能误判成 NOKEY
for label, out in (
    ("CalledProcessError", "扫描未取到密钥：subprocess.CalledProcessError: Command '['/usr/bin/cc']' returned non-zero exit status 1.\n提取到 0 个数据库密钥"),
    ("xcrun: error:", "xcrun: error: invalid active developer path (/Library/Developer/CommandLineTools)\n提取到 0 个数据库密钥"),
    ("clang: error:", "clang: error: unsupported tapi file type '!tapi-tbd'\n提取到 0 个数据库密钥"),
    ("xcode-select:", "xcode-select: note: No developer tools were found, requesting install.\n提取到 0 个数据库密钥"),
):
    r = R("keys", out)
    check("3b 编译器 / 命令行工具报错：" + label,
          (r["cause"], r["known"]) == (COMPILER, True) and r["cause"] != NOKEY
          and "Command Line Tools" in r["cause"] and "xcode-select --install" in r["next"], r)

r = R("keys", "扫描未取到密钥：没有找到运行中的微信（先启动并登录）\n提取到 0 个数据库密钥")
check("3c 扫描前微信未运行",
      (r["cause"], r["known"]) == (NOWECHAT, True) and r["cause"] != NOKEY
      and "打开" in r["next"] and "微信" in r["next"], r)

for label, out in (
    ("找不到微信库目录", "扫描未取到密钥：找不到微信库目录（~/Library/Containers/com.tencent.xinWeChat/...）\n提取到 0 个数据库密钥"),
    ("db-dir 不存在", "输入里有效的 salt->key 条目: 3\ndb-dir 不存在: /tmp/x/db_storage\n提取到 0 个数据库密钥"),
):
    r = R("keys", out)
    check("3d 找不到数据库目录：" + label,
          (r["cause"], r["known"]) == (NODBDIR, True) and r["cause"] != NOKEY
          and "完全磁盘访问权限" in r["next"], r)

# 4：各种写法各自命中；10 个密钥不能被「0 unique keys」或「0 个…密钥」误伤
for label, out in (("0 unique keys", "Scan complete: 5MB scanned, 3 regions, 0 unique keys"), ("Matched 0/", "Matched 0/12 keys to known DBs"),
                   ("提取到 0 个数据库密钥", "错误: 提取到 0 个数据库密钥"), ("提取到 0 个库密钥", "提取到 0 个库密钥"),
                   ("没有在内存里找到密钥 blob", "扫描未取到密钥：没有在内存里找到密钥 blob（确认微信已登录并有聊天记录）"),
                   ("没有可用密钥", "没有可用密钥，未写入任何文件"), ("两行一起", SCAN0)):
    check("4 没找到密钥：" + label, (R("keys", out)["cause"], R("keys", out)["known"]) == (NOKEY, True), R("keys", out))
check("4 找到 10 个密钥不是没找到", R("keys", "Scan complete: 9MB scanned, 8 regions, 10 unique keys\nMatched 10/12 keys to known DBs")["known"] is False)
check("4 提取到 18 个密钥不是没找到", R("keys", "提取到 18 个数据库密钥\n提取到 10 个库密钥")["known"] is False)
r = R("keys", SCAN0)
check("4 第一次：正常用半小时再试", "半小时" in r["next"] and "再点「再试一次」" in r["next"] and "诊断报告" not in r["next"] and "还没验证过" not in r["next"], r["next"])
check("4 第一次不管版本都不提没验证过", "还没验证过" not in R("keys", SCAN0, wechat_version="4.2.1")["next"])
r = R("keys", SCAN0, repeat=True, wechat_version="4.2.1")
check("4 再试还是 0 个、版本没验证过：先说没验证过，再请发诊断报告",
      "4.2.1 还没验证过" in r["next"] and r["next"].startswith("微信 4.2.1 还没验证过能提取密钥。") and "「复制诊断报告」发给 Ray" in r["next"]
      and "可能还不支持" in r["next"], r["next"])
r = R("keys", SCAN0, repeat=True, wechat_version="4.2.0")
check("4 再试、已验证版本：请发诊断报告，不提没验证过", "还没验证过" not in r["next"] and "「复制诊断报告」发给 Ray" in r["next"], r["next"])
check("4 再试、版本不知道：不提没验证过", "还没验证过" not in R("keys", SCAN0, repeat=True)["next"])

r = R("keys", "错误: 无法解密 session.db")
check("5 密钥对不上", (r["cause"], r["known"]) == (NOMATCH, True) and r["next"] == "重新提取密钥", r)
r = R("keys", DATA_ERR)
check("6 PermissionError：完全磁盘访问", (r["cause"], r["known"]) == (DISK, True)
      and r["next"] == "打开「完全磁盘访问权限」，把「微信监控转发」加进去并打开开关", r)
check("6 ls 报 Operation not permitted + 数据路径也算",
      R("keys", "ls: /Users/x/Library/Containers/com.tencent.xinWeChat/Data: Operation not permitted")["cause"] == DISK)
r = R("keys", "随便什么")
check("7 没认出来", (r["cause"], r["known"]) == (UNKNOWN, False) and r["next"] == "展开详情看完整输出，或复制诊断报告发给 Ray", r)
check("7 空输出", (R("keys", "")["known"], R("keys", "")["tail"]) == (False, ""))

# 第 2 和第 6 种不串；只说 Operation not permitted 没路径也不算
check("2 / 6 不串：WeChat.app 的是 App 管理，数据路径的是完全磁盘访问",
      R("sign", "PermissionError: [Errno 1] Operation not permitted: '/Applications/WeChat.app/Contents/MacOS/WeChat'")["cause"] == APPMGMT
      and R("keys", DATA_ERR)["cause"] == DISK and "App 管理" not in R("keys", DATA_ERR)["next"])
check("2 要在同一行：分在两行的不算", R("sign", "Operation not permitted\nWeChat.app")["cause"] != APPMGMT)
check("光有 Operation not permitted 认不出", R("sign", "cp: foo: Operation not permitted")["known"] is False)

# 顺序：先命中先用
check("顺序：-128 先于 task_for_pid", R("sign", "task_for_pid failed: 5\nUser canceled. (-128)")["cause"] == CANCEL)
check("顺序：App 管理先于 task_for_pid", R("sign", "task_for_pid failed\ncodesign: WeChat.app: Operation not permitted")["cause"] == APPMGMT)
check("顺序：task_for_pid 先于 0 个密钥", R("keys", "task_for_pid failed: 5\n" + SCAN0)["cause"] == MEMORY)
check("顺序：调试/读内存被系统拒绝 先于 0 个密钥", R("keys", WEFLOW_DENIED + "\n提取到 0 个数据库密钥")["cause"] == MEMORY)
check("顺序：-128 先于编译器报错", R("keys", "xcrun: error: missing\nUser canceled. (-128)")["cause"] == CANCEL)
check("顺序：task_for_pid 先于编译器报错", R("keys", "task_for_pid failed: 5\nclang: error: fail")["cause"] == MEMORY)
check("顺序：没有找到运行中的微信 / 找不到库目录 / 无法解密 / 完全磁盘访问 先于 CalledProcessError",
      R("keys", "CalledProcessError\n没有找到运行中的微信")["cause"] == NOWECHAT
      and R("keys", "CalledProcessError\n找不到微信库目录")["cause"] == NODBDIR
      and R("keys", "CalledProcessError\ndb-dir 不存在: /a/b")["cause"] == NODBDIR
      and R("keys", "CalledProcessError\n无法解密 a.db")["cause"] == NOMATCH
      and R("keys", "CalledProcessError\n" + DATA_ERR)["cause"] == DISK)
check("顺序：编译器报错先于 0 个密钥", R("keys", "xcode-select: error: no tools\n" + SCAN0)["cause"] == COMPILER
      and R("keys", "CalledProcessError: cc failed\n提取到 0 个数据库密钥")["cause"] == COMPILER)
check("顺序：没有找到运行中的微信 先于 0 个密钥", R("keys", "没有找到运行中的微信\n" + SCAN0)["cause"] == NOWECHAT)
check("顺序：找不到微信库目录 / db-dir 不存在 先于 0 个密钥",
      R("keys", "找不到微信库目录\n" + SCAN0)["cause"] == NODBDIR
      and R("keys", "db-dir 不存在: /a/b\n" + SCAN0)["cause"] == NODBDIR)
check("顺序：无法解密先于 0 个密钥",
      R("keys", SCAN0 + "\n无法解密 session.db")["cause"] == NOMATCH
      and R("keys", "无法解密 session.db\n提取到 0 个数据库密钥\n没有可用密钥")["cause"] == NOMATCH)
check("顺序：完全磁盘访问先于 0 个密钥",
      R("keys", DATA_ERR + "\n提取到 0 个数据库密钥")["cause"] == DISK
      and R("keys", "Operation not permitted: /Users/x/Library/Containers/com.tencent.xinWeChat/Data\n没有可用密钥")["cause"] == DISK)
check("顺序：无法解密先于完全磁盘访问", R("keys", "无法解密 a.db\n" + DATA_ERR)["cause"] == NOMATCH)

# 返回结构、tail、step 和 code 不影响结果
r = R("keys", "1\n\n  \n2\n3\n\n4\n5\n6\n7\n\n")
check("返回的键", set(r) == {"cause", "next", "known", "tail"}, set(r))
check("tail 只有最后 5 个非空行", r["tail"] == "3\n4\n5\n6\n7", r["tail"])
check("tail 不够 5 行就全给", R("keys", "\na\n\nb\n")["tail"] == "a\nb")
check("step 和退出码不改变判断", R("a", SCAN0, 0)["cause"] == R("b", SCAN0, 1)["cause"] == R("c", SCAN0, None)["cause"] == NOKEY)

# —— 去敏 ——
home, user = "/Users/张 三'x", "zhangsan"
KEY64, SALT32 = "ab12" * 16, "0f" * 16
text = "\n".join([f"{home}/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_0abc123_f9d2/db_storage/session/session.db",
                 f"key={KEY64}", f"salt={SALT32}", "contact a.b@example.com done", "user zhangsan logged in"])
out = D.scrub(text, home, user)
check("scrub：路径、账号、密钥、salt、邮箱、用户名都没了",
      not any(s in out for s in (home, "张 三", "wxid_0abc123", "f9d2", KEY64, SALT32, "a.b@example.com", "zhangsan")), out)
check("scrub：换成的东西都在", all(s in out for s in ("~/Library", "<hex>", "<账号>", "<邮箱>", "<用户>")), out)
check("scrub：整条路径照表换", out.splitlines()[0] == "~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号>/db_storage/session/session.db"
      and out.splitlines()[1:] == ["key=<hex>", "salt=<hex>", "contact <邮箱> done", "user <用户> logged in"], out)
check("scrub：不带 wxid_ 的账号目录名也遮", D.scrub("/x/xwechat_files/alice123/db_storage xwechat_files/", "/Users/q", None) == "/x/xwechat_files/<账号>/db_storage xwechat_files/")
check("scrub：不在 xwechat_files 下的 wxid 也遮", D.scrub("wxid_abc-DEF_9 sent, wxid_ alone", "/Users/q", None) == "wxid_<已遮> sent, wxid_ alone")
check("scrub：再洗一遍不变", D.scrub(out, home, user) == out)
check("scrub：32 位才算密钥", D.scrub("a" * 31 + " " + "a" * 32, "/Users/q", None) == "a" * 31 + " <hex>")
check("scrub：大小写十六进制都认", D.scrub("A1" * 20, "/Users/q", None) == "<hex>")

# 主目录：原样、realpath 后的；realpath 更长且把原样包在里面时（macOS 的 /var → /private/var）要先换长的
base = tmpdir()
(base / "real").mkdir()
(base / "link").symlink_to(base / "real")
check("scrub：软链接的主目录，原样和 realpath 都换", D.scrub(f"{base}/link/Library/a {os.path.realpath(base / 'link')}/Library/b", str(base / "link"), None)
      == "~/Library/a ~/Library/b")
h = str(tmpdir())
check("scrub：realpath 把原样包在里面也不留半截（/var 对 /private/var）", D.scrub(f"{os.path.realpath(h)}/Library/x {h}/Library/y", h, None) == "~/Library/x ~/Library/y")
check("scrub：主目录是 / 或空就不换（不然整条路径都没了）", D.scrub("/usr/bin /etc", "/", None) == "/usr/bin /etc" and D.scrub("/usr/bin", "", None) == "/usr/bin")
check("scrub：主目录末尾带 / 也行", D.scrub("/Users/q/Library", "/Users/q/", None) == "~/Library")

# 用户名：整词、长度 ≥ 2；英文边界只看字母数字下划线，中文用户名挨着汉字也要遮
check("scrub：用户名整词", D.scrub("zhangsan2 xzhangsan zhangsan. zhangsan-mac", "/Users/q", "zhangsan") == "zhangsan2 xzhangsan <用户>. <用户>-mac")
check("scrub：用户名 ray 不伤 array，也不伤 Ray（大小写不同）", D.scrub("array ray 发给 Ray", "/Users/q", "ray") == "array <用户> 发给 Ray")
check("scrub / safe：邮箱本地部分或域名含用户名、wxid、32+ 十六进制时先整段遮成 <邮箱>，不漏域名或残片",
      D.scrub(f"ray@company.com hi@ray.com wxid_abc123@company.com {SALT32}@company.com a@wxid_x.com", "/Users/ray", "ray")
      == "<邮箱> <邮箱> <邮箱> <邮箱> <邮箱>"
      and D.safe(f"contact ray@company.com hi@ray.com wxid_abc123@company.com {SALT32}@company.com\n", "/Users/ray", "ray")
      == "contact <邮箱> <邮箱> <邮箱> <邮箱>\n")
check("scrub：1 个字的用户名不遮", D.scrub("a b a", "/Users/q", "a") == "a b a")
check("scrub：中文用户名", D.scrub("用户张三的目录", "/Users/q", "张三") == "用户<用户>的目录")
check("scrub：用户名里的正则符号当普通字符", D.scrub("a.b a+b", "/Users/q", "a.b") == "<用户> a+b")

check("scrub：分解形式（NFD）的主目录和用户名也遮", D.scrub(unicodedata.normalize("NFD", "/Users/José/Library José"), "/Users/José", "José") == "~/Library <用户>")

# 默认值：主目录是 Path.home()（HOME 指到临时目录），用户名是 getpass.getuser()（LOGNAME）
check("scrub：默认的主目录和用户名", D.scrub(f"{Path.home()}/Library tester9x") == "~/Library <用户>", D.scrub(f"{Path.home()}/Library tester9x"))

# —— safe：先 scrub，再把仍有命中的整行删掉 ——
check("safe：scrub 正常时只是去敏，不丢行", D.safe(text, home, user) == D.scrub(text, home, user))
real_scrub = D.scrub
D.scrub = lambda t, *a, **k: t  # scrub 失灵时 safe 是最后一道防线
try:
    lines = ["第一行没事", f"{home}/Library/x", "wxid_0abc123 说话", f"key={KEY64}", f"salt={SALT32}", "a.b@example.com 来信", "zhangsan 登录",
             "wxid_ 单独一个不算", "wxid_<已遮> 已经遮了", "a" * 31 + " 31 位不算", "最后一行没事"]
    got = D.safe("\n".join(lines) + "\n", home, user)
    check("safe：scrub 失灵时，含 wxid / 主目录 / 密钥 / 邮箱 / 用户名的行整行删掉，其他行留着",
          got == "第一行没事\nwxid_ 单独一个不算\nwxid_<已遮> 已经遮了\n" + "a" * 31 + " 31 位不算\n最后一行没事\n", got)
    check("safe：末尾没有换行就不加", D.safe("甲\nwxid_x1\n乙", home, user) == "甲\n乙")
    check("safe：用户名要整词才算命中", D.safe("zhangsan2 不是\nzhangsan 是", home, user) == "zhangsan2 不是\n")
    check("safe：默认的主目录和用户名", D.safe(f"{Path.home()}/x\ntester9x\n好") == "好")
    check("safe：遮好的占位符不算命中（用户名恰好叫 hex 也不误删）", D.safe("key <hex> wxid_<已遮> <用户>", "/Users/q", "hex") == "key <hex> wxid_<已遮> <用户>")
finally:
    D.scrub = real_scrub
check("safe：scrub 换回来了", D.scrub is real_scrub and D.safe("wxid_abc1") == "wxid_<已遮>")

# —— 诊断报告 ——
facts = {"app_version": "0.3.0", "macos": "26.2", "chip": "Apple M2", "wechat_version": "4.2.1", "wechat_signature": "adhoc+task_allow",
         "permissions": {"disk": "ok", "appmgmt": "todo"}}
steps = [{"key": "install", "title": "安装微信", "state": "ok"},
         {"key": "sign", "title": "重签微信", "state": "failed", "summary": "重签没成功", "cause": CANCEL, "next": "要继续就再点一次，输入本机登录密码"},
         {"key": "keys", "title": "提取密钥", "state": "todo"}, {"key": "db", "title": "确认数据库", "state": "running"},
         {"key": "opt", "title": "可选的一步", "state": "skip"}, {"key": "chk", "title": "检查", "state": "unknown"}]
db = f"{Path.home()}/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_0abc123_f9d2/db_storage"
logs = {"sign": f"codesign: /Applications/WeChat.app: Operation not permitted\nopen {db}\n用户 tester9x 的邮箱 a.b@example.com tester9x@privcorp.io hi@tester9x.org",
        "keys": f"{SCAN0}\nkey={KEY64}\nsalt={SALT32}", "other": "没有对应步骤的日志"}
rep = D.report(facts, steps, logs)
rl = rep.splitlines()
check("报告：版本、签名", "微信版本：4.2.1" in rl and "签名：ad-hoc，带 get-task-allow" in rl, rl[:12])
check("报告：其他环境信息", all(s in rl for s in ("App 版本：0.3.0", "macOS：26.2", "芯片：Apple M2", "完全磁盘访问：通过", "App 管理：需要你操作")), rl[:12])
check("报告：每步一行 <序号>. <标题>：<状态>", all(s in rl for s in ("1. 安装微信：通过", "2. 重签微信：失败", "3. 提取密钥：需要你操作", "4. 确认数据库：进行中",
      "5. 可选的一步：不需要", "6. 检查：未确认")), rl)
check("报告：失败的步骤带上说明、原因、下一步", all(any(s in l for l in rl) for s in ("重签没成功", CANCEL, "要继续就再点一次")))
check("报告：日志正文在，没有对应步骤的日志也在", "codesign: /Applications/WeChat.app: Operation not permitted" in rl and "没有对应步骤的日志" in rl)
check("报告：日志按步骤标题分段", any("重签微信" in l and "sign" in l for l in rl[rl.index("6. 检查：未确认"):]), rl)
check("报告：主目录、账号、密钥、邮箱、用户名一个不剩",
      not any(s in rep for s in (str(Path.home()), "wxid_0abc123", "f9d2", KEY64, SALT32, "a.b@example.com", "tester9x", "privcorp.io", "tester9x.org")), rep)
check("报告：去敏后的样子", "open ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号>/db_storage" in rl
      and "key=<hex>" in rl and "用户 <用户> 的邮箱 <邮箱> <邮箱> <邮箱>" in rl, rl)
for sig, want in (("tencent", "签名：腾讯签名"), ("adhoc", "签名：ad-hoc"), (None, "签名：未安装")):
    got = D.report({**facts, "wechat_signature": sig}, [], {}).splitlines()
    check(f"报告：签名 {sig} → {want}", want in got and (sig != "adhoc" or "get-task-allow" not in "\n".join(got)), got)
check("报告：缺了信息也能出（写未知，不抛）", "微信版本：未知" in D.report({}, [], {}).splitlines() and isinstance(D.report({"permissions": None}, [{}], {"x": ""}), str))
check("报告：不改传进来的东西", steps[1]["state"] == "failed" and logs["sign"].startswith("codesign") and facts["permissions"] == {"disk": "ok", "appmgmt": "todo"})

summary()
