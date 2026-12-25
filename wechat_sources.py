"""来源层：控制台从哪儿取消息。现在只有本机微信（WeChatSource，包住 wechat_pipeline 和 wechat_cli_plus 的结构化模式）；
监控取增量、回填取历史、导出和会话页都经它取。按组过滤（passes）也放这里，监控、回填、导出共用这一个。

时间：记录的 timestamp（Unix 秒）是唯一真相；按天切窗、给页面看的时间一律台北时间（wechat_records.TAIPEI）。
只有传给上游 wechat-cli 的 --start-time / --end-time 按本机时区写（上游这么读）。
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import time

import wechat_pipeline as pipeline
from wechat_records import TAIPEI, assign_groups, taipei_day, taipei_midnight

# 监控取增量时一个会话一次最多取几条（--start-time 已经框住了范围）。上游给的是范围里最新的这么多条，取满了说明更早的可能没取到
DRAIN_LIMIT = 5000
DRAIN_TIMEOUT = 300  # 秒：积压很久（Mac 睡了几天）时一次要取很多条、每条还要查媒体，比别的命令慢得多
DRAIN_MIN = 50  # 超时了下一轮只取十分之一，最少这么多：积压里更早的跳过，不能每轮同样超时、永远卡在这
HISTORY_LIMIT = 1000  # 取历史时一次最多问几条：一次 5000 条、每条查媒体要几百秒会超时；取满了拆开再取，拆分保证取全
SPLIT_MIN = 3600  # 秒：取历史时一窗取满（或超时）了就拆开再取，拆到这么短还满就不拆了（回调 on_truncated，照给；还超时就抛）
HASHES_MAX = 400  # 游标里记最近给过的多少条（边界上去重用）
SESSIONS_ALL = 5000  # 要全部会话时问上游要几个（SessionTable 一般几千行）：监控、回填找会话名、页面列表都用
# "YYYY-MM-DD HH:MM[:SS]" → epoch（本机时区）；分钟精度时补 :00
TIME_FMT = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")
# 页面上的类型过滤 → 记录里的 type（见 docs/message-json.md）；「链接」另外包括正文里带链接的
TYPE_FILTERS = {
    "text": {"text", "quote"},
    "link": {"link", "music", "note", "card", "miniprogram"},
    "channels": {"channels", "channels_live"},
    "image": {"image"}, "video": {"video"}, "file": {"file"}, "voice": {"voice"},
    "chat_record": {"chat_record"},
    "other": None,  # 上面都不是的：表情、位置、名片、转账、红包、系统消息……
}
KNOWN_TYPES = set().union(*(v for v in TYPE_FILTERS.values() if v))
WORDS_MAX, WORD_MAX = 50, 60


def passes(group: dict, record: dict) -> bool:
    """这条消息过不过这个组的过滤：类型（不选 = 全要）、包含任一关键词、不含排除词、发送者在名单里。"""
    types = group.get("types") or []
    if types:
        kind = record.get("type", "")
        ok = any(kind in TYPE_FILTERS[t] if TYPE_FILTERS[t] else kind not in KNOWN_TYPES for t in types)
        if not (ok or "link" in types and record.get("links")):
            return False
    text = " ".join([record.get("text") or ""] + [f"{x.get('url', '')} {x.get('title', '')}" for x in record.get("links") or []]).lower()
    include = group.get("include") or []
    if include and not any(w.lower() in text for w in include):
        return False
    if any(w.lower() in text for w in group.get("exclude") or []):
        return False
    senders = group.get("senders") or []
    who = record.get("sender") or {}
    return not senders or who.get("name") in senders or who.get("id") in senders


def keep(group: dict, page: list, last):
    """一窗里过了组过滤的记录，带上 group（连着发的分组，接着上一窗、过滤前分，同监控）和 monitor（哪个组）。
    返回 (这一窗最后一条的分组状态, 过了过滤的)。回填、监控的每日核查一窗一窗取历史时用。"""
    last = assign_groups(page, last)
    kept = [r for r in page if passes(group, r)]
    for r in kept:
        r["monitor"] = {"id": group["id"], "name": group["name"]}
    return last, kept


def words(value, label: str) -> list:
    """关键词、发送者名单：列表，或用逗号、换行隔开的一段字。"""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = re.split(r"[,，、\n]", value)
    if not isinstance(value, list) or len(value) > WORDS_MAX or not all(isinstance(w, str) for w in value):
        raise ValueError(f"{label}最多 {WORDS_MAX} 个。")
    out = []
    for w in (w.strip() for w in value):
        if len(w) > WORD_MAX:
            raise ValueError(f"{label}每个最多 {WORD_MAX} 个字。")
        if w and w not in out:
            out.append(w)
    return out


def account_source_id(config_file: Path | None = None) -> str:
    """来源 id："wechat-" + 微信账号文件夹名（config.json 里 db_dir 的上一级，形如 wxid_…）的 sha256 前 12 位，
    只取哈希、不外露原名。读不到时 "wechat-local"。"""
    path = Path(config_file) if config_file else Path.home() / ".wechat-cli" / "config.json"
    try:
        name = Path(json.loads(path.read_text(encoding="utf-8"))["db_dir"]).parent.name
    except (OSError, ValueError, KeyError, TypeError):
        return "wechat-local"
    return "wechat-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12] if name else "wechat-local"


class WeChatSource:
    """本机微信。记录是 wechat-cli 带 WECHAT_PLUS_JSON=1 跑出来的结构化记录（wechat_cli_plus.build_record），带内部字段。"""

    kind = "wechat"
    name = "本机微信"

    def __init__(self, cli_bin: str, source_id: str | None = None):
        self.cli_bin = cli_bin
        self._source_id = source_id

    @property
    def source_id(self) -> str:
        """没给就头一回用到时读 ~/.wechat-cli/config.json（只是起监控用不着它）。"""
        if self._source_id is None:
            self._source_id = account_source_id()
        return self._source_id

    def status(self) -> dict:
        state = pipeline.setup_status(self.cli_bin)["state"]
        state, detail = {"ready": ("ready", ""), "not_installed": ("error", "还没有安装 wechat-cli，请先运行 ./install.sh"),
                         "wechat_not_running": ("needs_init", "请先打开并登录微信，再提取密钥"),
                         "no_keys": ("needs_init", "还没有提取微信数据库密钥")}.get(state, ("error", "读不出微信的状态"))
        return {"id": self.source_id, "name": self.name, "state": state, "detail": detail}

    def sessions(self, limit: int = 50) -> list:
        return pipeline.list_sessions(self.cli_bin, limit)

    # ---- 历史（回填） ----
    def history(self, chat: str, start_ts: int, end_ts: int, on_truncated=None):
        """[start_ts, end_ts) 里的记录，按台北的日子一天一窗、从旧到新一窗窗给，窗内按 (timestamp, id) 排；
        一条都没有的日子不给。怎么问上游见 _span；某一小时里的多到取不完时回调 on_truncated(窗起, 窗止)，照给取到的。"""
        page = []
        for record in self._span(chat, int(start_ts), int(end_ts), on_truncated):
            if page and taipei_day(record["timestamp"]) != taipei_day(page[-1]["timestamp"]):
                yield page
                page = []
            page.append(record)
        if page:
            yield page

    def _span(self, chat: str, start: int, end: int, on_truncated):
        """[start, end) 里的记录，从旧到新。先整段问一次：没取满就是全部；取满了（上游给的是最新的那些，更早的没取到）
        就拆开再问——跨天的在离中间最近的台北 0 点上拆（一窗不跨天），一天以内的对半拆，拆到 SPLIT_MIN 秒还满就回调、照给。
        这样「全部」从 1970 年起也只问几次上游，不逐天问。超时（这一段条数多、每条还要查媒体）也当成取满了拆开再问，
        拆到 SPLIT_MIN 秒还超时才往外抛（这个会话失败）。"""
        if start >= end:
            return
        began = time.monotonic()
        try:
            rows, full = self._fetch(chat, start, end)
        except pipeline.PipelineError:
            if time.monotonic() - began < DRAIN_TIMEOUT or end - start <= SPLIT_MIN:
                raise
            rows, full = [], True
        if full and end - start > SPLIT_MIN:
            cut = _cut(start, end)
            yield from self._span(chat, start, cut, on_truncated)
            yield from self._span(chat, cut, end, on_truncated)
            return
        if full and on_truncated:
            on_truncated(start, end)
        yield from rows

    def _fetch(self, chat: str, start: int, end: int) -> tuple:
        """([start, end) 里最新的至多 HISTORY_LIMIT 条，按 (timestamp, id) 从旧到新, 取满了没有)。上游 --end-time 含那一秒，传终点前一秒。"""
        try:
            data = pipeline.run_cli(self.cli_bin, "history", chat, "--start-time", _upstream_time(start),
                                    "--end-time", _upstream_time(end - 1, end=True), "--limit", str(HISTORY_LIMIT),
                                    env={**os.environ, "WECHAT_PLUS_JSON": "1"}, timeout=DRAIN_TIMEOUT)
        except pipeline.PipelineError as e:
            if pipeline.NO_RECORDS.search(str(e)):  # 会话列表里有、本机一条消息都没存的：当成空的
                return [], False
            raise
        rows = [r for r in data.get("messages") or [] if isinstance(r, dict)]
        # 上游可能多给（夏令时那一小时起点读早了、终点挪后了），按时间筛
        keep = [r for r in rows if isinstance(r.get("timestamp"), (int, float)) and start <= r["timestamp"] < end]
        return sorted(keep, key=lambda r: (r["timestamp"], str(r.get("id") or ""))), len(rows) >= HISTORY_LIMIT

    # ---- 增量（监控） ----
    def new_since(self, chat: str, cursor: dict, session_ts: int, on_truncated=None) -> tuple:
        """游标之后的新记录（从旧到新、每条带 _line）和处理完后要存的游标。
        游标 {"ts": 高水位, "hashes": 最近给过的, "floor": 开始监控那一秒, "limit"?: 超时后少取}，见监控的高水位；
        返回的是它的浅拷贝：去掉 limit，ts / floor 推进到 max(新记录最晚那条, session_ts)，hashes 加上这次的。
        传进来的游标不改，只有超时时记 limit（下一次少取，存下来重启后也接着），再抛 PipelineError。
        取满了（更早的可能没取到）回调 on_truncated(条数)。"""
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cursor["ts"]))
        limit, began = cursor.get("limit") or DRAIN_LIMIT, time.monotonic()
        try:
            data = pipeline.run_cli(self.cli_bin, "history", chat, "--start-time", start, "--limit", str(limit),
                                    env={**os.environ, "WECHAT_PLUS_JSON": "1"}, timeout=DRAIN_TIMEOUT)
        except pipeline.PipelineError:
            if time.monotonic() - began >= DRAIN_TIMEOUT:  # 超时了：下一轮少取
                cursor["limit"] = max(DRAIN_MIN, limit // 10)
            raise
        records = [r for r in data.get("messages") or [] if isinstance(r, dict)]
        if len(records) >= limit and on_truncated:
            on_truncated(limit)
        fresh, new_hashes, high, floor = [], [], cursor["ts"], _floor(cursor)
        for record in records:
            # 去重按「那一行文字 + 记录 id」：同一个人同一分钟发两条一样的（连发两张图），那一行文字一样，靠 id 分开；
            # 升级前存下的 hashes 只有那一行文字，也认（边界上发过的不重发）
            line = pipeline.parse_line(record.get("_line") or "")
            h, legacy = _hash(line["raw"] + "\n" + str(record.get("id") or "")), _hash(line["raw"])
            # 时间用记录里到秒的 timestamp：那一行的时间只到分钟，拿它和到秒的高水位比，同一分钟里后到的会被当成重叠丢掉
            stamp = record.get("timestamp")
            ts = int(stamp) if isinstance(stamp, (int, float)) and stamp > 0 else line_time(line["time"]) or cursor["ts"]
            if ts < cursor["ts"] or (floor is not None and ts <= floor) or h in cursor["hashes"] or legacy in cursor["hashes"]:
                continue  # 边界重叠、开始监控前的、或已给过
            fresh.append(record)
            new_hashes.append(h)
            high = max(high, ts)
        nxt = {k: v for k, v in cursor.items() if k != "limit"}
        _advance(nxt, max(high, int(session_ts or 0)))
        nxt["hashes"] = (cursor["hashes"] + new_hashes)[-HASHES_MAX:]
        return fresh, nxt

    # ---- 会话页、导出 ----
    def query(self, display: bool = False, **kwargs) -> tuple:
        """(标题, 消息列表)，参数原样转给 pipeline.query_messages。display=False：结构化记录（导出 JSON、/api/messages）；
        display=True：「行 + 媒体标记」的展示行（原来给查询历史页；会话页现在读 display=False 的结构化记录，这一路目前只有测试在用），
        每行的时间（上游给的是本机时区）换成台北时间。"""
        if not display:
            return pipeline.query_messages(self.cli_bin, **kwargs, records=True)
        title, msgs = pipeline.query_messages(self.cli_bin, **kwargs, media=True)
        return title, [_to_taipei(m) for m in msgs]


def default_source(cli_bin: str) -> WeChatSource:
    return WeChatSource(cli_bin)


def _to_taipei(message: dict) -> dict:
    """「行」形式的一条（display=True 的查询、导出 txt / md 都用，见 weexporter_web.App.export）：时间从本机时区换成台北（精度不变），
    raw 开头的 [时间] 跟着换。认不出时间的原样给。"""
    old = message.get("time") or ""
    stamp = line_time(old)
    if not stamp:
        return message
    new = datetime.fromtimestamp(stamp, TAIPEI).strftime(TIME_FMT[0] if len(old) > 16 else TIME_FMT[1])
    raw = message.get("raw") or ""
    if raw.startswith("[%s]" % old):
        raw = "[%s]%s" % (new, raw[len(old) + 2:])
    return {**message, "time": new, "raw": raw}


def _upstream_time(ts: int, end: bool = False) -> str:
    """传给上游 --start-time / --end-time 的时间：本机时区、到秒（上游按本机时区读，同 pipeline.query_args）。
    夏令时结束那一小时本机时间走两遍，上游按第一遍读、可能早一小时：起点早了多给的按时间筛掉；终点早了会漏，往后挪一小时。"""
    text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    if end and line_time(text) < ts:
        text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts + 3600))
    return text


def _cut(start: int, end: int) -> int:
    """取满了在哪儿拆：区间里有台北 0 点就取离中间最近的那个，没有（一天以内）就对半。"""
    mid = (start + end) // 2
    day = taipei_midnight(taipei_day(mid))
    return next((c for c in sorted((day, day + 86400), key=lambda c: abs(c - mid)) if start < c < end), mid)


def line_time(stamp: str) -> int:
    for fmt in TIME_FMT:
        try:
            return int(datetime.strptime(stamp, fmt).timestamp())
        except ValueError:
            continue
    return 0


def _floor(mark: dict):
    """开始监控那一秒：这一秒和更早的都是历史，不当新消息发；没有（已经挪过去了）是 None。
    旧版存的高水位没有这一项：一条都没发过（hashes 空）的，高水位就是开始那一秒。"""
    if "floor" in mark:
        return mark["floor"]
    return mark["ts"] if not mark["hashes"] else None


def _advance(mark: dict, ts: int) -> None:
    """高水位往后挪到 ts；挪过了开始监控那一秒，floor 记成 None（不删：删了会被当成旧版的高水位），
    那一秒记进 since（每日核查只补这之后的，见 Monitor.reconcile）。"""
    floor = _floor(mark)
    mark["ts"] = max(mark["ts"], ts)
    mark["floor"] = floor if floor is not None and floor >= mark["ts"] else None
    if floor is not None and mark["floor"] is None:
        mark["since"] = floor


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
