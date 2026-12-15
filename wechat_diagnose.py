"""诊断：把命令的原始输出认成「原因 + 下一步」，给文字去敏，拼出用户贴给 Ray 的诊断报告。

纯函数，不碰磁盘、进程和网络。设置向导（Task 4）每步跑完调 recognize 给人看；用户点「复制诊断报告」时调 report。
去敏分两层：scrub 按规则替换，safe 在它之上把仍有命中的行整行删掉（宁可少一行，不能多漏一个账号、密钥）。
"""
from __future__ import annotations

import getpass
import os
import re
import unicodedata
from pathlib import Path

VERIFIED_WECHAT = ("4.2.0",)  # 验证过能提取密钥的微信版本
# 步骤状态的中文：设置向导的页面和诊断报告都用这一份
STATE_LABELS = {"ok": "通过", "running": "进行中", "todo": "需要你操作", "failed": "失败", "unknown": "未确认", "skip": "不需要"}
SIGNATURE_LABELS = {"tencent": "腾讯签名", "adhoc": "ad-hoc", "adhoc+task_allow": "ad-hoc，带 get-task-allow", None: "未安装"}

# 认错误：-128 前面不能是字母数字或 -（AES-128 不算），后面不能再跟数字；0 个密钥前面不能是数字（10 个不算）
CANCELED = re.compile(r"(?<![\w-])-128(?!\d)|User canceled")
COMPILER = ("CalledProcessError", "xcrun: error:", "clang: error:", "xcode-select:")
NO_KEYS = re.compile(r"(?<!\d)0 unique keys|Matched 0/|提取到 0 个(?:数据)?库密钥|没有在内存里找到密钥 blob|没有可用密钥")

# 去敏：账号目录、wxid、32 位以上十六进制（密钥、salt）、邮箱。用户名整词的边界只看英文字母数字下划线，
# 这样中文用户名挨着汉字也会遮（\w 把汉字也算进去，「用户张三的目录」里的张三就漏了）
ACCOUNT_DIR = re.compile(r"xwechat_files/[^/\s]+")
WXID = re.compile(r"wxid_[A-Za-z0-9_-]+")
HEX = re.compile(r"[0-9a-fA-F]{32,}")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
WXID_LEFT = re.compile(r"wxid_[A-Za-z0-9]")
PLACEHOLDER = re.compile(r"<(?:账号|已遮|用户|hex|邮箱)>")  # 复查整行时先抠掉：用户名恰好叫 hex 也不能把遮好的行删了


def recognize(step: str, output: str, code: int | None = None, *, repeat: bool = False, wechat_version: str | None = None) -> dict:
    """命令输出 → {"cause", "next", "known", "tail"}。tail 是输出里最后 5 个非空行。

    step 和 code 是调用方顺手给的上下文，现在不参与判断（表里的每一条只看输出）。
    repeat：这个步骤是不是已经再试过一次（0 个密钥第二次还是 0 个，就别劝用户再等了）。
    """
    lines = output.splitlines()
    tail = "\n".join([line.rstrip() for line in lines if line.strip()][-5:])

    def hit(cause: str, nxt: str, known: bool = True) -> dict:
        return {"cause": cause, "next": nxt, "known": known, "tail": tail}

    if CANCELED.search(output):
        return hit("你在密码框点了取消", "要继续就再点一次，输入本机登录密码")
    if any("Operation not permitted" in line and "WeChat.app" in line for line in lines):
        return hit("「App 管理」权限没开，macOS 不让改微信", "打开「App 管理」，把「微信监控转发」的开关打开；弹出「想要修改其他 App」时点允许")
    if "task_for_pid" in output or "调试/读内存被系统拒绝" in output:
        return hit("读不了微信的内存：微信没重签，或重签后没有完全退出再打开", "回到第 4 步重签，再完全退出微信、重新打开登录")
    if "没有找到运行中的微信" in output:
        return hit("没有找到运行中的微信：提取密钥时微信必须开着", "先打开并登录微信（第 5 步），再回来提取密钥")
    if "找不到微信库目录" in output or "db-dir 不存在" in output:
        return hit("找不到微信的数据库目录：「完全磁盘访问权限」没开，或微信还没登录生成数据库",
                   "确认第 1 步「完全磁盘访问权限」已给「微信监控转发」打开，并在微信里登录账号后再试")
    if "无法解密" in output:
        return hit("密钥对不上这个账号（可能换了账号登录）", "重新提取密钥")
    if "PermissionError" in output or ("Operation not permitted" in output and "com.tencent.xinWeChat" in output):
        return hit("读不到微信的数据：「完全磁盘访问权限」没开", "打开「完全磁盘访问权限」，把「微信监控转发」加进去并打开开关")
    if any(m in output for m in COMPILER):
        return hit("编译密钥扫描探针失败：本机没装 macOS 命令行工具（Command Line Tools），或编译环境异常",
                   "在「终端」运行 xcode-select --install 安装命令行工具（或按系统弹窗安装），装好后再试")
    if NO_KEYS.search(output):
        cause = "扫描读到了微信的内存，但没找到密钥：刚登录时密钥可能还没进内存"
        if not repeat:
            return hit(cause, "正常用微信半小时、点开几个聊天，再点「再试一次」")
        unverified = f"微信 {wechat_version} 还没验证过能提取密钥。" if wechat_version and wechat_version not in VERIFIED_WECHAT else ""
        return hit(cause, unverified + "这个微信版本可能还不支持，请「复制诊断报告」发给 Ray")
    return hit("没认出来的错误", "展开详情看完整输出，或复制诊断报告发给 Ray", known=False)


def _homes(home: str | None) -> list[str]:
    """要遮成 ~ 的主目录写法：原样、realpath 后的，再各配 NFC / NFD（macOS 文件名可能是分解形式）。长的在前：
    macOS 的 /private/var/x 把 /var/x 包在里面，先换短的会留下半截 /private。主目录是空或 / 就不遮，不然整条路径都没了。"""
    home = str(Path.home()) if home is None else home
    if not home.rstrip("/"):
        return []
    forms = {unicodedata.normalize(f, h.rstrip("/")) for h in (home, os.path.realpath(home)) for f in ("NFC", "NFD")}
    return sorted(forms, key=len, reverse=True)


def _user_pattern(user: str | None) -> re.Pattern | None:
    """用户名整词的匹配；长度不到 2（或取不到用户名）就不遮。"""
    if user is None:
        try:
            user = getpass.getuser()
        except Exception:  # 没有用户信息的环境（容器）：各个 Python 版本抛的不一样
            return None
    if len(user) < 2:
        return None
    forms = sorted({unicodedata.normalize(f, user) for f in ("NFC", "NFD")}, key=len, reverse=True)
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(map(re.escape, forms)) + r")(?![A-Za-z0-9_])")


def scrub(text: str, home: str | None = None, user: str | None = None) -> str:
    """去掉账号目录、主目录、邮箱、wxid、用户名、密钥和 salt。按这个顺序换（主目录要在邮箱、用户名之前；邮箱要在 wxid、用户名、密钥之前；用户名要在密钥之前）。"""
    text = ACCOUNT_DIR.sub("xwechat_files/<账号>", text)
    for h in _homes(home):
        text = text.replace(h, "~")
    text = EMAIL.sub("<邮箱>", text)
    text = WXID.sub("wxid_<已遮>", text)
    pattern = _user_pattern(user)
    if pattern:
        text = pattern.sub("<用户>", text)
    return HEX.sub("<hex>", text)


def safe(text: str, home: str | None = None, user: str | None = None) -> str:
    """先 scrub，再把仍有命中的整行删掉：wxid_ 后面还有字母数字、主目录、用户名（整词）、32 位以上十六进制、邮箱。"""
    text = scrub(text, home, user)
    homes, pattern = _homes(home), _user_pattern(user)

    def leaks(line: str) -> bool:
        line = PLACEHOLDER.sub("", line)
        return bool(WXID_LEFT.search(line) or any(h in line for h in homes) or (pattern and pattern.search(line))
                    or HEX.search(line) or EMAIL.search(line))

    return "".join(line for line in text.splitlines(keepends=True) if not leaks(line))


def _label(state) -> str:
    return STATE_LABELS.get(state) or str(state or STATE_LABELS["unknown"])


def report(facts: dict, steps: list[dict], logs: dict[str, str]) -> str:
    """诊断报告：环境、每一步的状态（失败的带原因和下一步）、各步最近一次日志。整份过 safe，用户可以放心贴出去。"""
    fact = lambda key: str(facts.get(key) or "未知")
    perms = facts.get("permissions") or {}
    signature = facts.get("wechat_signature")
    out = ["微信监控转发 诊断报告", "", "【环境】",
           f"App 版本：{fact('app_version')}", f"macOS：{fact('macos')}", f"芯片：{fact('chip')}", f"微信版本：{fact('wechat_version')}",
           f"签名：{SIGNATURE_LABELS.get(signature, str(signature))}",
           f"完全磁盘访问：{_label(perms.get('disk'))}", f"App 管理：{_label(perms.get('appmgmt'))}", "", "【步骤】"]
    for i, step in enumerate(steps, 1):
        out.append(f"{i}. {step.get('title') or step.get('key') or ''}：{_label(step.get('state'))}")
        out += [f"   {name}：{step[key]}" for key, name in (("summary", "说明"), ("cause", "原因"), ("next", "下一步")) if step.get(key)]
    out += ["", "【日志】"]
    titles = {step.get("key"): step.get("title") for step in steps}
    # 先按步骤的先后，再放没有对应步骤的日志
    for key in dict.fromkeys([s.get("key") for s in steps if s.get("key") in logs] + list(logs)):
        out += [f"—— {titles[key]}（{key}）——" if titles.get(key) else f"—— {key} ——", (logs[key] or "").rstrip("\n") or "（没有输出）", ""]
    return safe("\n".join(out))
