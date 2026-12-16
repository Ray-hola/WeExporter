"""结构化消息记录（wechat-message/1）的出口：按天存的 JSONL、控制台的 /api/messages、导出的 zip、webhook。

记录本身由 wechat_cli_plus.build_record 生成（wechat-cli 带 WECHAT_PLUS_JSON=1 跑），这里只管拿到之后的事：
去掉下划线开头的内部字段、把图片视频文件等复制出来、写文件。字段说明见 docs/message-json.md。
"""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from urllib.parse import urlencode
import zipfile

import wechat_media
import wechat_pipeline as pipeline
import wechat_yuanbao

SCHEMA = "wechat-message/1"
ARCHIVE_DIR = Path.home() / "Downloads" / "微信消息"
EXPORT_DIR = Path.home() / "Downloads"  # 查询历史导出的 zip
MEDIA_MAX = 1024 * 1024 * 1024  # 超过 1 GB 的文件不复制，只记信息
FETCH_WORKERS = 8  # 媒体同时取几条：表情、视频号封面本机没有时要上网取，一条条取太慢
BATCH = 64  # 一批取完再按顺序写，内存里最多压一批的图片
EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp", "video/mp4": ".mp4",
       "audio/wav": ".wav"}
MARKER = ".wechat-monitor"  # 组文件夹里的标记：控制台认领了这个文件夹，清理只动带标记的（见 wechat_monitor.Monitor.cleanup）
DAY_JSONL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl")
# 给人看的时间和「哪一天」一律台北时间（固定 +08:00，台北 1979 年后没有夏令时；不引 zoneinfo）。
# timestamp（Unix 秒）才是真相；只有传给上游 wechat-cli 的 --start-time/--end-time 按本机时区写
TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")


def taipei_iso(ts: int) -> str:
    """Unix 秒 → 2026-12-13T21:05:00+08:00（记录的 time 字段）。"""
    return datetime.fromtimestamp(int(ts), TAIPEI).isoformat()


def taipei_day(ts: int) -> str:
    """Unix 秒落在台北的哪一天：2026-12-13。"""
    return datetime.fromtimestamp(ts, TAIPEI).strftime("%Y-%m-%d")


def taipei_midnight(day: str) -> int:
    """日期（2026-12-13）→ 那天台北 0 点的 Unix 秒。"""
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TAIPEI).timestamp())


def taipei_now_str() -> str:
    return datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def public(record: dict, media_url: bool = False) -> dict:
    """对外的记录：去掉内部字段。media_url=True 时给媒体附上控制台取文件的地址（/api/messages 用）。"""
    out = {k: copy.deepcopy(v) for k, v in record.items() if not k.startswith("_")}
    media = record.get("media")
    if media:
        out["media"] = {k: v for k, v in media.items() if not k.startswith("_")}
        ref = media.get("_ref") or {}
        if media_url and ref.get("p"):
            out["media"]["url"] = "/api/media?" + urlencode({"k": ref["k"], "p": ref["p"], "v": "full"})
    return out


def media_content(ref: dict, cli_bin: str):
    """(字节或文件路径, 扩展名)。和控制台 /api/media 看原图、原视频是同一套取法。"""
    kind, token = ref.get("k"), ref.get("p") or ""
    if kind == "voice":
        return pipeline.voice_wav(cli_bin, token), ".wav"
    if kind == "sticker":
        raw, mime = wechat_media.sticker(token)
        return raw, EXT.get(mime, ".gif")
    msg = wechat_media.msg_dir()
    if not msg:
        raise wechat_media.MediaError("未初始化")
    if kind == "img":
        raw, mime = wechat_media.image(msg, token, True, wechat_media.load_key())
        return raw, EXT.get(mime, ".jpg")
    if kind == "video":
        got = wechat_media.video(msg, token, False, wechat_media.load_key())
        return (got, ".mp4") if isinstance(got, Path) else (got[0], EXT.get(got[1], ".jpg"))
    if kind == "finder":  # 本机缓存的封面优先，没有再上网取（一条条上网取太慢）
        raw, mime = wechat_media.finder(msg, token, False)
        return raw, EXT.get(mime, ".jpg")
    if kind == "file":
        path = wechat_media.file_path(msg, token)
        return path, path.suffix
    raise wechat_media.MediaError("类型不对")


def _safe(name: str, limit: int = 60) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name or "").strip(" ._")[:limit] or "x"


def media_name(record: dict, ext: str) -> str:
    """副本的文件名：会话名_消息编号.扩展名；文件消息保留原名：消息编号_原文件名。"""
    local_id = record.get("id", "").rsplit(":", 1)[-1]
    if record.get("type") == "file":
        return f"{local_id}_{_safe((record.get('file') or {}).get('name') or 'file' + ext, 120)}"
    return f"{_safe((record.get('chat') or {}).get('name') or 'chat', 40)}_{local_id}{ext}"


GROUP_GAP = 120  # 秒：同一个人隔这么久以内接着发的算一组（先发图、再打字说明，常常要几十秒）
GROUP_CONTEXT = 20  # /api/messages 往前多取几条，组从上一页开头的也能接上


def assign_groups(records: list, last: dict | None = None) -> dict | None:
    """同一会话里同一个人连续发的消息（中间没别人插话、相邻两条不超过 GROUP_GAP 秒）归成一组：
    record["group"] = {"id": 这组第一条的 id, "index": 在组里是第几条，从 0 起}。records 按时间正序。
    last 是上一批最后一条的状态，监控跨轮次接着分；返回这一批最后一条的状态。没有发送者的（系统消息）各自一组。"""
    for r in records:
        sender = (r.get("sender") or {}).get("id") or (r.get("sender") or {}).get("name") or ""
        chat, ts = (r.get("chat") or {}).get("id", ""), r.get("timestamp") or 0
        if last and sender and (last["chat"], last["sender"]) == (chat, sender) and 0 <= ts - last["ts"] <= GROUP_GAP:
            last = {**last, "ts": ts, "index": last["index"] + 1}
        else:
            last = {"chat": chat, "sender": sender, "ts": ts, "id": r.get("id", ""), "index": 0}
        r["group"] = {"id": last["id"], "index": last["index"]}
    return last


def add_yuanbao(records: list) -> None:
    """元宝在微信里的回复（链接卡片）：打开回复页，把元宝的回答和被问的视频号放进这条记录的 yuanbao 字段。
    多条不同的元宝链接时走最多 4 并发拉取。"""
    targets: dict[str, list[dict]] = {}
    for record in records:
        if "yuanbao" in record:
            continue
        url = next((x["url"] for x in record.get("links") or [] if x.get("kind") == "yuanbao"), "")
        if url:
            targets.setdefault(url, []).append(record)
    if not targets:
        return

    def fetch_one(url: str) -> tuple[str, dict]:
        try:
            return url, wechat_yuanbao.reply_page(url)
        except wechat_yuanbao.YuanbaoError as e:
            return url, {"url": url, "error": str(e)}

    if len(targets) == 1:
        url = next(iter(targets))
        _, val = fetch_one(url)
        for rec in targets[url]:
            rec["yuanbao"] = copy.deepcopy(val)
        return

    with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
        for url, val in pool.map(fetch_one, list(targets)):
            for rec in targets[url]:
                rec["yuanbao"] = copy.deepcopy(val)


def _fetch(record: dict, cli_bin: str):
    """(字节或路径, 扩展名)，取不到返回异常本身；没有媒体返回 None。"""
    ref = (record.get("media") or {}).get("_ref") or {}
    if not ref.get("p"):
        return None
    try:
        data, ext = media_content(ref, cli_bin)
        if (data.stat().st_size if isinstance(data, Path) else len(data)) > MEDIA_MAX:
            raise wechat_media.MediaError("文件超过 1 GB，没有复制")
        return data, ext
    except (wechat_media.MediaError, OSError) as e:
        return e


def copy_all(records: list, cli_bin: str, write):
    """逐条给出对外的记录，媒体交给 write(记录, 文件名, 字节或路径) 存起来，media.file 是 write 返回的相对路径。
    媒体按批并发去取、按原顺序写；取不到只在 media.error 里说明，不影响记录本身。"""
    with ThreadPoolExecutor(FETCH_WORKERS) as pool:
        for start in range(0, len(records), BATCH):
            batch = records[start:start + BATCH]
            for record, got in zip(batch, pool.map(lambda r: _fetch(r, cli_bin), batch)):
                out = public(record)
                try:
                    if isinstance(got, Exception):
                        raise got
                    if got:
                        data, ext = got
                        out["media"]["file"] = write(record, media_name(record, ext), data)
                        out["media"]["size"] = data.stat().st_size if isinstance(data, Path) else len(data)
                except (wechat_media.MediaError, OSError) as e:
                    out["media"]["error"] = str(e) or type(e).__name__
                yield record, out


class Archive:
    """监控抓到的每条新消息追加进 <目录>/<日期>.jsonl（一行一条），媒体副本放 <目录>/<日期>/；日期是台北的日子。
    存放位置可以选到共享盘、外接盘上：新建的文件夹 700、文件 600。"""

    def __init__(self, root: Path = ARCHIVE_DIR, cli_bin=lambda: ""):
        self.root, self.cli_bin = Path(root), cli_bin
        self.lock = threading.Lock()

    @staticmethod
    def day(record: dict) -> str:
        """按天的文件、文件夹：这条消息落在台北的哪一天。"""
        return taipei_day(record.get("timestamp") or time.time())

    def add(self, records: list) -> int:
        def write(record, name, data):
            folder = self.root / self.day(record)
            with self.lock:
                folder.mkdir(mode=0o700, exist_ok=True)
                target = _unique(folder / name)
                os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # 先按 600 建出来，再写（不改权限）
            if isinstance(data, Path):
                shutil.copyfile(data, target)
            else:
                target.write_bytes(data)
            return f"{folder.name}/{target.name}"

        with self.lock:
            make_group_dir(self.root)
        by_day: dict[str, list[str]] = {}
        for record, out in copy_all(records, self.cli_bin(), write):
            by_day.setdefault(self.day(record), []).append(json.dumps(out, ensure_ascii=False) + "\n")
        if by_day:
            with self.lock:
                for day, lines in by_day.items():
                    fd = os.open(self.root / f"{day}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                    with open(fd, "a", encoding="utf-8") as f:
                        f.write("".join(lines))
        return len(records)


def make_group_dir(folder: Path) -> bool:
    """组文件夹不在就建出来（700）并放上标记，返回 True：控制台自己建的，清理才认它。
    已经在的（用户自己的同名文件夹、指向别处的链接……）一概不动、不认领，返回 False。存 JSONL、「在访达里打开」都走这里。"""
    try:
        folder.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        return False
    _mark(folder)
    return True


def claim_legacy(folder: Path) -> bool:
    """旧版控制台（还不放标记时）写的组文件夹补上标记：里面有 <日期>.jsonl、第一行是 wechat-message/1 的记录。
    只能在升级后第一次清理时做一次（见 Monitor.cleanup）：之后控制台往用户的同名文件夹里写的 JSONL 也长这样，
    不能再拿它当凭据。链接不认。返回认没认。"""
    if folder.is_symlink() or not folder.is_dir():
        return False
    if any(DAY_JSONL.fullmatch(p.name) and _record_file(p) for p in folder.iterdir()):
        return _mark(folder)
    return False


def _record_file(path: Path) -> bool:
    """普通文件，第一行是 wechat-message/1 的记录。"""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with open(path, "rb") as f:
            return json.loads(f.readline(1 << 20)).get("schema") == SCHEMA
    except (OSError, ValueError, AttributeError):
        return False


def _mark(folder: Path) -> bool:
    """放标记；已经有同名的（文件或链接）就不动，链接不跟过去。返回放没放上。"""
    try:
        os.close(os.open(folder / MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        return True
    except FileExistsError:
        return False


def group_dir(group: dict, root: Path) -> Path:
    """监控组存 JSONL 的文件夹：<存放位置>/<组名>/（存放位置见设置）。"""
    return Path(root) / _safe(group.get("name") or group.get("id") or "监控组", 40)


def _unique(path: Path) -> Path:
    n = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return candidate


def export_zip(title: str, records: list, out_dir: Path, cli_bin: str, note: dict | None = None) -> Path:
    """查询历史导出 JSON：<out_dir>/<会话>-<日期>.zip（台北的日期），里面 messages.json 和 files/ 下的媒体副本。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = _unique(out_dir / f"{_safe(title, 40)}-{datetime.now(TAIPEI).strftime('%Y%m%d')}.zip")  # 日期按台北
    part = path.with_name(path.name + ".part")
    used = set()
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_STORED) as z:
            def write(record, name, data):
                stem, ext, n = Path(name).stem, Path(name).suffix, 2
                while name in used:
                    name, n = f"{stem}-{n}{ext}", n + 1
                used.add(name)
                if isinstance(data, Path):
                    z.write(data, "files/" + name)
                else:
                    z.writestr("files/" + name, data)
                return "files/" + name

            add_yuanbao(records)
            items = [out for _, out in copy_all(records, cli_bin, write)]
            doc = {"schema": SCHEMA, "title": title, "exported_at": taipei_iso(time.time()),
                   **(note or {}), "count": len(items), "messages": items}
            z.writestr("messages.json", json.dumps(doc, ensure_ascii=False, indent=1), zipfile.ZIP_DEFLATED)
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return path
