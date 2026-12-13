#!/usr/bin/env python3
"""只读检查本机微信的图片/视频/语音是怎么存的，决定能不能在控制台里还原显示。

只输出数量和是/否，不输出路径、文件名、内容，可以直接贴给别人看。
要在有「完全磁盘访问权限」的终端里运行：python3 scripts/media_probe.py
有了图片密钥后再跑一次，会多出解密抽样的结果；还会报查询历史时图片、视频、语音、文件消息能对上本机数据的比例，
以及语音能不能转成 WAV。
"""
import glob
import json
import os
from pathlib import Path
import plistlib
import random
import re
import subprocess
import sys
import time
from collections import Counter

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
import wechat_media  # noqa: E402

SAMPLE = 300
V1 = b"\x07\x08V1\x08\x07"
V2 = b"\x07\x08V2\x08\x07"
MAGIC = {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png", b"GIF8": "gif", b"RIFF": "webp"}


def classify(head: bytes) -> str:
    if head.startswith(V2):
        return "V2 加密"
    if head.startswith(V1):
        return "V1 加密"
    for magic, name in MAGIC.items():
        if head.startswith(magic):
            return "明文 " + name
    if len(head) >= 2 and head[0] ^ 0xFF == head[1] ^ 0xD8:
        return "旧版异或(jpg)"
    if len(head) >= 2 and head[0] ^ 0x89 == head[1] ^ 0x50:
        return "旧版异或(png)"
    return "未知"


def head_of(path: str, n: int = 8) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def main() -> None:
    try:
        plist = plistlib.load(open("/Applications/WeChat.app/Contents/Info.plist", "rb"))
        print("微信版本:", plist.get("CFBundleShortVersionString"), plist.get("CFBundleVersion"))
    except OSError:
        print("微信版本: 读不到")
    state = os.path.expanduser("~/.wechat-cli")
    try:
        db_dir = json.load(open(os.path.join(state, "config.json")))["db_dir"]
        keys = json.load(open(os.path.join(state, "all_keys.json")))
    except (OSError, ValueError, KeyError):
        print("没有 ~/.wechat-cli 配置，先完成初始化")
        return
    base = os.path.dirname(db_dir)
    msg = os.path.join(base, "msg")
    for rel in ("hardlink/hardlink.db", "message/media_0.db"):
        print("%s: 存在=%s 有密钥=%s" % (rel, os.path.isfile(os.path.join(db_dir, rel)), rel in keys))

    # 图片：msg/attach/<会话md5>/<YYYY-MM>/Img/*.dat
    attach = os.path.join(msg, "attach")
    try:
        chats = [d for d in os.listdir(attach) if os.path.isdir(os.path.join(attach, d))]
    except OSError as e:
        print("图片目录: 读不到（%s）" % type(e).__name__)
        chats = []
    files = []
    for chat in chats:
        for root, _, names in os.walk(os.path.join(attach, chat)):
            if os.path.basename(root) == "Img":
                files += [os.path.join(root, n) for n in names if n.endswith(".dat")]
    print("图片: 会话目录 %d 个, .dat 文件 %d 个" % (len(chats), len(files)))
    kinds = Counter()
    for path in random.sample(files, min(SAMPLE, len(files))):
        suffix = "_t" if path.endswith("_t.dat") else "_h" if path.endswith("_h.dat") else "原图"
        kinds[(suffix, classify(head_of(path)))] += 1
    for (suffix, kind), n in sorted(kinds.items()):
        print("  抽样 %s: %s × %d" % (suffix, kind, n))
    key = wechat_media.load_key()
    print("图片密钥:", "有" if key else "没有（在控制台页脚点「获取图片密钥」，或运行 python3 wechat_media.py key）")
    if key:
        got = Counter()
        for path in random.sample(files, min(100, len(files))):
            try:
                raw = wechat_media.decrypt_dat(open(path, "rb").read(), *key)
                got[wechat_media.sniff(raw) or ("wxgf" if raw[:4] == b"wxgf" else "解开但格式不认识")] += 1
            except (OSError, wechat_media.MediaError) as e:
                got["失败：%s" % e] += 1
        print("  解密抽样 %d 个:" % sum(got.values()), "，".join("%s × %d" % kv for kv in got.most_common()))

    # 视频：msg/video/<YYYY-MM>/*.mp4
    videos, thumbs, plain = 0, 0, 0
    for root, _, names in os.walk(os.path.join(msg, "video")):
        for n in names:
            if n.endswith(".mp4"):
                videos += 1
                if plain < 50 and head_of(os.path.join(root, n))[4:8] == b"ftyp":
                    plain += 1
            elif n.endswith("_thumb.jpg"):
                thumbs += 1
    print("视频: mp4 %d 个（抽查前 50 个里明文 %d 个）, 缩略图 %d 个" % (videos, plain, thumbs))

    # 文件：msg/file/<YYYY-MM>/原文件名
    count = sum(len(names) for _, _, names in os.walk(os.path.join(msg, "file")))
    print("文件: %d 个" % count)

    # 视频号、卡片消息的封面：cache/<YYYY-MM>/Message/<会话md5>/Thumb/<local_id>_<时间>_thumb.jpg
    thumbs = glob.glob(os.path.join(base, "cache", "*", "Message", "*", "Thumb", "*_thumb.jpg"))
    kinds = Counter(classify(head_of(p)) for p in random.sample(thumbs, min(50, len(thumbs))))
    print("视频号/卡片封面（cache/…/Thumb）: %d 个" % len(thumbs)
          + ("，抽样: " + "，".join("%s × %d" % kv for kv in kinds.most_common()) if kinds else ""))
    match_messages(base)


def match_messages(base: str) -> None:
    """最近 8 个会话里各取 30 条图片、视频、语音、文件消息，看能对上本机数据（带 ⟦…⟧ 标记）的有几条；
    语音再挑 3 条实际转成 WAV，看解码通不通。"""
    python = PROJ / ".venv" / "bin" / "python"
    if not python.is_file():
        print("消息对文件: 跳过（项目里没有 .venv，先运行 ./install.sh）")
        return

    routes, misses = Counter(), []

    def run(*args, media=False):
        env = {**os.environ, "WECHAT_PLUS_MEDIA": "1", "WECHAT_PLUS_MEDIA_STATS": "1"} if media else None
        proc = subprocess.run([str(python), str(PROJ / "wechat_cli_plus.py"), *args, "--format", "json"],
                              capture_output=True, text=True, env=env, timeout=120)
        for line in proc.stderr.splitlines():
            if line.startswith("MEDIA_STATS "):
                routes.update(json.loads(line[len("MEDIA_STATS "):]))
            elif line.startswith("MEDIA_MISS "):
                misses.extend(json.loads(line[len("MEDIA_MISS "):]))
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return {}
    sessions = run("sessions", "--limit", "8")
    chats = [r.get("chat") for r in (sessions if isinstance(sessions, list) else sessions.get("sessions", []))]
    voices = []
    for kind, mark, label in (("image", "⟦img:", "图片"), ("video", "⟦video:", "视频"),
                              ("voice", "⟦voice:", "语音"), ("file", "⟦file:", "文件"), ("link", "⟦finder:", "视频号")):
        total = hit = 0
        for chat in filter(None, chats):
            if chat.startswith("-"):
                continue
            lines = run("history", chat, "--type", kind, "--limit", "30", media=True).get("messages") or []
            total += len(lines)
            hit += sum(mark in line for line in lines)
            voices += [line.rsplit(mark, 1)[1].rstrip("⟧") for line in lines if kind == "voice" and mark in line]
        if kind == "link":
            # 链接类消息里只有视频号带标记，比例没意义，只报封面从哪来
            got = [(step, routes["finder:" + step]) for step in ("本机", "网上", "没找到") if routes["finder:" + step]]
            print("视频号封面:", "，".join("%s × %d" % kv for kv in got) or "最近会话里没有视频号消息")
            continue
        print("消息对上本机数据 %s: %d 条里 %d 条" % (label, total, hit))
        key = {"image": "img"}.get(kind, kind)
        steps = [(step, routes[f"{key}:{step}"]) for step in ("当月", "其他月份", "hardlink", "没找到") if routes[f"{key}:{step}"]]
        if steps:
            print("  找到的步骤:", "，".join("%s × %d" % kv for kv in steps))
    explain_misses(misses, base)
    ok = Counter()
    for sid in voices[:3]:
        proc = subprocess.run([str(python), str(PROJ / "wechat_cli_plus.py"), "voice", sid], capture_output=True, timeout=120)
        ok[{0: "成功", 3: "库里没有或转不出", 4: "没装解码库"}.get(proc.returncode, "出错")] += 1
    if ok:
        print("语音转 WAV 试 %d 条:" % sum(ok.values()), "，".join("%s × %d" % kv for kv in ok.most_common()))

def shape(name: str) -> str:
    """文件名只留形状：md5、数字、非 ASCII 字符都换成占位符（一次换完，免得 <md5> 里的 5 又被换掉）。"""
    name = re.sub(r"[0-9a-f]{32}|\d+", lambda m: "<md5>" if len(m.group()) == 32 else "<n>", name)
    return re.sub(r"[^\x00-\x7f]+", "<字>", name)


def explain_misses(misses: list, base: str) -> None:
    """找不到文件的图片、视频：可能放它们的几个目录在不在、里面的文件名长什么样、
    文件名里能不能找到这条消息的编号或 md5。只输出数量和形状。"""
    if not misses:
        return
    exists, shapes, keys, none = Counter(), Counter(), Counter(), Counter()
    seen = set()
    for m in misses:
        month = time.strftime("%Y-%m", time.localtime(m["ts"]))
        places = {"cache/<月>/Message/<会话>": os.path.join(base, "cache", month, "Message", m["chat"]),
                  "cache/<月>/Message/<会话>/Thumb": os.path.join(base, "cache", month, "Message", m["chat"], "Thumb"),
                  "msg/attach/<会话>/<月>/Img": os.path.join(base, "msg", "attach", m["chat"], month, "Img"),
                  "msg/video/<月>": os.path.join(base, "msg", "video", month)}
        ids = [("local_id", str(m["local_id"])), ("server_id", str(m["server_id"] or "")), ("create_time", str(m["ts"]))]
        ids += [("md5", x) for x in m["md5s"]]
        matched = False
        for label, path in places.items():
            try:
                names = os.listdir(path)
            except OSError:
                exists[(m["kind"], label, "不在")] += 1
                continue
            exists[(m["kind"], label, "在")] += 1
            if path not in seen:
                seen.add(path)
                shapes.update((label, shape(n)) for n in names)
            # 按 _ 和 . 切开整段比，不看子串：短编号在 md5 里碰巧出现不算
            parts = {part for n in names for part in re.split(r"[_.]", n)}
            for key, value in ids:
                if value and value in parts:
                    keys[(m["kind"], key, label)] += 1
                    matched = True
        if not matched:
            none[m["kind"]] += 1
    label = {"img": "图片", "video": "视频"}
    print("没找到文件的:", "，".join("%s %d 条" % (label[k], n) for k, n in Counter(m["kind"] for m in misses).items()))
    print("  目录在不在:", "，".join("%s %s %s × %d" % (label[k], p, e, n) for (k, p, e), n in sorted(exists.items())))
    for place in dict.fromkeys(p for p, _ in shapes):
        top = [(n, c) for (p, n), c in shapes.most_common() if p == place][:6]
        print("  %s 里的文件名:" % place, "，".join("%s × %d" % kv for kv in top))
    print("  文件名里找得到这条消息的:", "，".join("%s 的 %s 在 %s × %d" % (label[k], key, p, n) for (k, key, p), n in sorted(keys.items())) or "没有")
    if none:
        print("  哪儿都对不上:", "，".join("%s × %d" % (label[k], n) for k, n in none.items()))


if __name__ == "__main__":
    main()
