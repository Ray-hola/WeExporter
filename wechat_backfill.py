"""回填：把一个监控组的历史消息一次补进来（spec 第 4 节）。一个任务两步：

1. 扫描（start）：终点（不含）——组在跑：没有游标的会话先从「现在」开始监控（Monitor.seed_marks），每个会话的终点取它的
   游标（Monitor.cursor_ts）；组没在跑（没开始过、或暂停了几天）：终点一律是「现在」，游标这时不动，确认后才挪到「现在」
   （Monitor.move_marks，取消了就当没提取过）。终点之前的归回填、之后的归监控，不重不漏。起点早于保留期的夹到保留期里
   （clamped_from 记原来要的）。后台按组的过滤数每个会话有几条还没放进过发件流，什么都不推；扫完 ready，等人确认。
2. 推（confirm）：组在跑就先暂停（发件流按 seq 发，接收端先收到历史、再收到增量），每个会话从旧到新一窗一窗做
   （一窗 = 台北的一天，见 WeChatSource.history）：会话还在组里、记录确实是这个会话的 → 过滤 → 组开了存 JSON 就写
   （这个组收件箱里还没有的）→ 进收件箱、直接已读（不发提醒事件）→ 放进每个目的地的发件流（kind = backfill），
   收件箱记「排队中」→ 记这个会话做到哪一秒（done_until）和一条运行记录。全部做完再读一遍同样的区间打 zip，然后 done；
   之前在跑、或要求回填完开始监控（then_run）的组让它跑——确认之后用户手动暂停过的不开。

任务和进度存在发件流的 jobs 表，控制台重启后 resume 接着做：running 的从每个会话的 done_until 接，scanning 的重扫。
每一窗都可以重来：先存 JSON 再进收件箱，存的时候退出了，重启后这一窗还没进收件箱、照样再存；收件箱、发件流对已有的记录跳过。
可以取消：已经放进发件流的照发，线程在下一窗前停；组在回填中被删也算取消。某个会话读不出来、写不进去（含存 JSON）、
被移出组只标这个会话失败（写原因），别的照做；zip 打不成只在任务里注明。
jobs 表没有的几项和会话进度一起存在 chats 列里：{"chats": [...], ...}，见 META。
"""
from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time

from wechat_destinations import DestinationError
from wechat_outbox import ACTIVE_JOBS, LINKS_MAX, TIME_FMT
import wechat_pipeline as pipeline
import wechat_records
from wechat_records import TAIPEI, taipei_day, taipei_midnight
from wechat_sender import QIANSHAO_PER_MIN
from wechat_sources import keep as _keep  # 一窗里过了组过滤的（监控的每日核查也用）

SESSIONS_MAX = 5000  # 会话名从会话列表里找：组里的会话不一定在最近 50 个里
ZIP_TITLE_MAX = 40  # export_zip 只留标题前 40 个字：组名长了先截组名，别把日期截掉
VIEW = ("id", "group_id", "state", "start_ts", "then_run", "chats", "total", "queued", "zip", "zip_error", "error", "eta_min", "clamped_from")
# chats 列里一起存的：会话进度、预计分钟数、zip 出错原因、确认时组在不在跑、确认后游标挪到哪一秒（开始时组没在跑才有）、
# 从哪一刻起看用户有没有手动暂停（开始时，确认时更新）、起点夹到保留期之前原来要的（台北日子 / "all"，没夹是 None）
META = ("chats", "eta_min", "zip_error", "was_running", "cursor_to", "since", "clamped_from")


class ChatStopped(Exception):
    """这个会话停下、别的照做：原因是给人看的话（会话被移出组、记录不是这个会话的、存 JSON 写不进去）。"""


class Backfill:
    """`log(kind, text)` 写活动（kind：captured / error），可以不接。archive_for(组) 给有 add(记录列表) 的存档对象。"""

    def __init__(self, outbox, monitor, source, destinations, inbox, archive_for, export_dir, cli_bin, log=None):
        self.outbox = outbox
        self.monitor = monitor
        self.source = source
        self.destinations = destinations
        self.inbox = inbox
        self.archive_for = archive_for
        self.export_dir = Path(export_dir)
        self.cli_bin = cli_bin
        self._log_to = log
        self._lock = threading.Lock()  # 任务换状态（开始、确认、取消、做完）排队：取消和做完同时来，先到的算
        self._threads = {}  # 任务号 → 正在做它的线程
        self._stops = {}  # 任务号 → 取消信号
        self._spool_root = Path(tempfile.gettempdir()) / f"weexporter-spool-{os.getuid()}"

    def _spool_path(self, job_id: int) -> Path:
        self._spool_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(self._spool_root)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError("临时暂存目录不可用")
        if (st.st_mode & 0o777) != 0o700:
            os.chmod(self._spool_root, 0o700)
        return self._spool_root / f"bf-{id(self)}-{job_id}.jsonl"

    # —— 对外 ——

    def start(self, group_id: str, start_ts: int | None, then_run: bool, now: float) -> dict:
        """建任务、后台扫描，返回任务字典。start_ts 为空 = 全部（从 0 起），早于保留期的夹到保留期里（任务的 clamped_from
        记原来要的：台北日子 / "all"，没夹是 None，给页面提示）；then_run = 回填完让这个组开始监控。"""
        with self._lock:
            group = self._group(group_id)
            if group is None:
                raise ValueError("这个监控组不存在了，刷新一下。")
            if not group["chats"]:
                raise ValueError("先给这个组加会话。")
            last = self.outbox.job_for_group(group_id)
            if last and last["state"] in ACTIVE_JOBS:
                raise ValueError("这个组正在提取历史")
            running = bool(group.get("running"))
            if running:  # 没有游标的会话从现在开始监控（这一秒和更早的归回填）；每个会话的终点都是它的游标
                self.monitor.seed_marks(group_id, group["chats"], int(now))
            start_ts, clamped = self._clamp(start_ts, now)
            chats = [{"id": c, "name": "", "end_ts": self.monitor.cursor_ts(group_id, c) if running else int(now) + 1, "count": None,
                      "done_until": int(start_ts or 0), "error": ""} for c in group["chats"]]
            job_id = self.outbox.job_create(group_id, start_ts, then_run, now)
            self.outbox.job_save(job_id, chats={"chats": chats, "eta_min": None, "zip_error": "", "was_running": False,
                                                "cursor_to": None if running else int(now), "since": time.time(), "clamped_from": clamped})
        self._spawn(job_id, self._scan)
        return self._view(self._load(job_id))

    def confirm(self, job_id: int) -> dict:
        """确认推：只接受 ready 的。组在跑就先暂停（先记下，重启后做完也能开回来），后台一窗一窗推。组已经删了算取消。"""
        with self._lock:
            job = self._must(job_id)
            if job["state"] != "ready":
                raise ValueError("扫描还没完成，或者这次提取已经结束了。")
            group = self._group(job["group_id"])
            if group is not None:
                job["was_running"] = bool(group.get("running"))
                job["since"] = time.time()  # 这之后用户手动暂停过的，做完不开回来（见 _restore）
                self.outbox.job_save(job_id, state="running", chats=_meta(job))
                if job["was_running"]:
                    try:
                        self.monitor.set_running(job["group_id"], False, user=False)
                    except ValueError:  # 刚好被删了：线程下一窗前会发现、算取消
                        pass
        if group is None:
            self._move(job_id, "cancelled")
        else:
            self._spawn(job_id, self._run)
        return self._view(self._load(job_id))

    def cancel(self, job_id: int) -> dict:
        """取消：扫描中、待确认、推送中的 → cancelled，组照「之前在跑或 then_run」恢复（之后用户手动暂停过的不恢复）；已经放进发件流的照发。
        已经结束的原样给回。正在做的线程在下一窗前停。"""
        self._must(job_id)
        self._move(job_id, "cancelled")
        try:
            self._spool_path(job_id).unlink(missing_ok=True)
        except OSError:
            pass
        return self._view(self._load(job_id))

    def get_for_group(self, gid: str) -> dict | None:
        """这个组最新的一个任务（不管什么状态），没有是 None。"""
        row = self.outbox.job_for_group(gid)
        return self._view(_flat(row)) if row else None

    def resume(self) -> None:
        """控制台起来时：扫描中的重扫，推送中的从每个会话的 done_until 接着推；待确认的等人确认。"""
        try:
            jobs = self.outbox.jobs_active()
        except (sqlite3.Error, OSError) as e:
            self._log("error", "提取历史：读不出没做完的任务：%s" % _reason(e))
            return
        for job in jobs:
            if job["state"] == "scanning":
                self._spawn(job["id"], self._scan)
            elif job["state"] == "running":
                self._spawn(job["id"], self._run)

    # —— 后台：扫描 ——

    def _scan(self, job: dict, stop: threading.Event) -> None:
        group = self._group(job["group_id"])
        if group is None:
            return self._move(job["id"], "cancelled")
        names = self._names()
        for chat in job["chats"]:
            chat.update(name=names.get(chat["id"]) or chat["name"] or chat["id"], count=None, error="")
        self._progress(job)
        dests = self._dests(group)
        # 每个前哨链接网关要发几个链接批：同 Outbox.enqueue，每窗还没进过它发件流的记录的文章链接去重后每 50 个一批
        batches = {d["id"]: 0 for d in dests if d.get("type") == "qianshao"}
        for chat in job["chats"]:
            count, last = 0, None
            try:
                for page in self._pages(chat, job["start_ts"] or 0):
                    if stop.is_set():
                        return
                    now_group = self._group(job["group_id"])
                    if now_group is None:
                        return self._move(job["id"], "cancelled")
                    _check(now_group, chat, page)
                    last, kept = _keep(group, page, last)
                    todo = self._todo(dests, kept)
                    count += len({r["id"] for rs in todo.values() for r in rs})  # 重跑重叠的区间：已经入过队的不算
                    for dest_id in batches:
                        batches[dest_id] += math.ceil(len(_article_urls(todo[dest_id])) / LINKS_MAX)
            except Exception as e:  # 一个会话读不出来不耽误别的
                chat["error"], count = _reason(e), 0
                self._log("error", "%s · %s：提取历史扫描失败：%s" % (group["name"], chat["name"], chat["error"]))
            chat["count"] = count
            self._progress(job)
        job["eta_min"] = math.ceil(max(batches.values()) / QIANSHAO_PER_MIN) if batches else None  # 每个网关各限各的
        total = sum(c["count"] for c in job["chats"] if not c["error"])
        self._move(job["id"], "ready", frm=("scanning",), restore=False, chats=_meta(job), total=total)

    # —— 后台：推 ——

    def _run(self, job: dict, stop: threading.Event) -> None:
        gid = job["group_id"]
        if job["cursor_to"] is not None:  # 开始时组没在跑：游标挪到开始那一秒，之后监控从那接着（重启后再挪一次也不碍事）
            self.monitor.move_marks(gid, [c["id"] for c in job["chats"]], job["cursor_to"])
        base_start = int(job["start_ts"] or 0)
        can_spool = all(c["done_until"] == base_start for c in job["chats"] if not c["error"])
        spool_file = None
        spool_fp = None
        if can_spool:
            try:
                spool_file = self._spool_path(job["id"])
                fd = os.open(spool_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                spool_fp = os.fdopen(fd, "w", encoding="utf-8")
            except OSError:
                spool_file, spool_fp = None, None
        try:
            for chat in job["chats"]:
                if chat["error"] or chat["done_until"] >= chat["end_ts"]:
                    continue
                last, began = None, time.monotonic()
                try:
                    for page in self._pages(chat, chat["done_until"]):
                        if stop.is_set():
                            return
                        group = self._group(gid)
                        if group is None:  # 组在回填中被删了
                            return self._move(job["id"], "cancelled")
                        _check(group, chat, page)
                        last, n, kept = self._window(group, page, last)
                        if spool_fp is not None and kept:
                            try:
                                spool_fp.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
                            except (OSError, TypeError, ValueError):
                                try:
                                    spool_fp.close()
                                except OSError:
                                    pass
                                spool_fp = None
                                if spool_file is not None:
                                    spool_file.unlink(missing_ok=True)
                                    spool_file = None
                        # 这一窗是台北的一整天：做到那天的末尾（最后一天到终点）
                        chat["done_until"] = min(taipei_midnight(taipei_day(page[-1]["timestamp"])) + 86400, chat["end_ts"])
                        job["queued"] += n
                        self._progress(job)
                        self._run_log(chat, len(page), began, "")
                        began = time.monotonic()
                    chat["done_until"] = chat["end_ts"]
                except Exception as e:  # 一个会话读不出来、写不进去，标这个会话失败，别的照做
                    chat["error"] = _reason(e)
                    self._run_log(chat, 0, began, chat["error"])
                    self._log("error", "%s · %s：提取历史失败：%s" % ((self._group(gid) or {}).get("name", gid), chat["name"], chat["error"]))
                self._progress(job)
            if spool_fp is not None:
                try:
                    spool_fp.flush()
                    spool_fp.close()
                except OSError:
                    if spool_file is not None:
                        spool_file.unlink(missing_ok=True)
                        spool_file = None
                spool_fp = None
            group = self._group(gid)
            if group is None:
                return self._move(job["id"], "cancelled")
            job["zip"], job["zip_error"] = self._zip(job, group, stop, spool_file)
            if stop.is_set():
                return
            if self._move(job["id"], "done", chats=_meta(job), queued=job["queued"], zip=job["zip"]):
                failed = [c["name"] for c in job["chats"] if c["error"]]
                self._log("captured", "%s · 提取历史完成：%d 条放进了发件流" % (group["name"], job["queued"])
                          + ("；%d 个会话没读到（%s）" % (len(failed), "、".join(failed)) if failed else ""))
                if failed:
                    self._alert("%s · 提取历史：%d 个会话没读到（%s）" % (group["name"], len(failed), "、".join(failed)), job)
        finally:
            if spool_fp is not None:
                try:
                    spool_fp.close()
                except OSError:
                    pass
            if spool_file is not None:
                try:
                    spool_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def _window(self, group: dict, page: list, last):
        """一窗：过滤 → 存 JSON（这个组收件箱里还没有的）→ 收件箱（直接已读，不发事件）→ 每个目的地的发件流，收件箱记排队中。
        返回 (分组状态, 新放进发件流的条数：至少有一个目的地之前没入过队的, 过了过滤的记录列表)。"""
        last, kept = _keep(group, page, last)
        if not kept:
            return last, 0, []
        wechat_records.add_yuanbao(kept)
        if group.get("archive") and self.archive_for:
            have = self.inbox.members(group["id"], [r["id"] for r in kept])
            fresh = [r for r in kept if r["id"] not in have]
            if fresh:
                try:
                    self.archive_for(group).add(fresh)
                except OSError as e:
                    raise ChatStopped("存 JSON 写不进去：%s" % (e.strerror or type(e).__name__)) from e
        self.inbox.add(group["id"], [wechat_records.public(r, media_url=True) for r in kept], read=True)
        dests = self._dests(group)
        todo = self._todo(dests, kept)  # 入队前看：哪些是这次才新放进去的（重跑时已经入过队的不算）
        for dest in dests:
            now = time.time()
            ids = [rid for b in self.outbox.enqueue(dest, group, kept, "backfill", self.source.source_id, now)
                   for rid in self.outbox.record_ids(b, dest["id"])]
            if ids:  # 只记这次新入队的：之前入过队的可能已经发走、记了结果
                self.inbox.record_delivery(ids, group["id"], [{"id": dest["id"], "name": dest.get("name", ""), "ok": False, "detail": "已排进发件流",
                                                               "time": datetime.fromtimestamp(now, TAIPEI).strftime(TIME_FMT), "state": "queued"}])
        return last, len({r["id"] for rs in todo.values() for r in rs}), kept

    def _zip(self, job: dict, group: dict, stop: threading.Event, spool_file: Path | None = None) -> tuple:
        """优先从 _run 阶段落好的 0600 暂存 JSONL 直接流式读取（免去第 3 遍全量扫描微信历史）；
        进程中途重启恢复没有暂存文件时回退 _pages 重读。出错的会话不算，打成 <组名>-历史-<起>_<止> 的 zip。"""
        records = []
        ok_chats = {c["id"] for c in job["chats"] if not c["error"]}
        try:
            used_spool = False
            if spool_file is not None and spool_file.is_file():
                try:
                    with open(spool_file, encoding="utf-8") as f:
                        for line in f:
                            if stop.is_set():
                                return "", ""
                            line = line.strip()
                            if not line:
                                continue
                            rec = json.loads(line)
                            if (rec.get("chat") or {}).get("id") in ok_chats:
                                records.append(rec)
                    used_spool = True
                except (OSError, ValueError):
                    records.clear()
                    used_spool = False
            if not used_spool:
                for chat in job["chats"]:
                    if chat["error"]:
                        continue
                    last = None
                    for page in self._pages(chat, job["start_ts"] or 0):
                        if stop.is_set():
                            return "", ""
                        last, kept = _keep(group, page, last)
                        records += kept
            if not records:
                return "", ""
            records.sort(key=lambda r: (r["timestamp"], r["id"]))
            first = taipei_day(job["start_ts"] or records[0]["timestamp"])
            end = taipei_day(max(c["end_ts"] for c in job["chats"] if not c["error"]) - 1)
            tail = "-历史-%s_%s" % (first, end)
            path = wechat_records.export_zip(group["name"][:ZIP_TITLE_MAX - len(tail)] + tail, records, self.export_dir, self.cli_bin,
                                             {"group": {"id": group["id"], "name": group["name"]}, "from": first, "to": end})
            return str(path), ""
        except Exception as e:  # zip 打不成不影响回填完成
            reason = _reason(e)
            self._log("error", "%s · 提取历史打 zip 失败：%s" % (group["name"], reason))
            return "", reason

    # —— 线程、状态 ——

    def _spawn(self, job_id: int, work) -> None:
        """起一个线程做这个任务的这一步（扫描 / 推）。同一步已经有线程在做就不再起（resume 叫了两次）；
        上一步的线程可能刚写完 ready、还没退出，不等它。"""
        name = "backfill-%d%s" % (job_id, work.__name__)
        with self._lock:
            old = self._threads.get(job_id)
            if old and old.is_alive() and old.name == name:
                return
            stop = self._stops[job_id] = threading.Event()
            thread = self._threads[job_id] = threading.Thread(target=self._guarded, args=(job_id, work, stop), name=name, daemon=True)
        thread.start()

    def _guarded(self, job_id: int, work, stop: threading.Event) -> None:
        """线程不能因意外而死、把组晾在暂停上：出错记成 failed，组照样恢复。"""
        try:
            work(self._load(job_id), stop)
        except Exception as e:
            reason = _reason(e)
            self._log("error", "提取历史出错：%s" % reason)
            try:
                self._move(job_id, "failed", error=reason)
            except Exception:  # 发件流库都打不开了：只能记活动
                pass

    def _move(self, job_id: int, state: str, frm=ACTIVE_JOBS, restore: bool = True, **fields) -> bool:
        """任务换状态：现在的状态在 frm 里才换（取消、做完、组被删同时来，先到的算），返回换没换。
        结束（restore）时组照「确认时在跑、或 then_run」开回来：先开组再写库，看得到任务结束的，组已经开回来了；开组出错也照写。"""
        with self._lock:
            cur = self.outbox.job(job_id)
            if cur is None or cur["state"] not in frm:
                return False
            try:
                if restore:
                    self._restore(_flat(cur))
            finally:
                self.outbox.job_save(job_id, state=state, **fields)
        if restore:
            stop = self._stops.get(job_id)
            if stop:
                stop.set()
        return True

    def _restore(self, job: dict) -> None:
        """组照「确认时在跑、或 then_run」开回来；确认（还没确认的是开始）之后用户手动暂停过的不开：用户的暂停算数。"""
        if not (job["then_run"] or job["was_running"]):
            return
        if (self.monitor.paused_at(job["group_id"]) or 0) > (job["since"] or job["created"]):
            return
        try:
            self.monitor.set_running(job["group_id"], True, user=False)
        except ValueError:  # 组删了、没有会话了
            pass

    def _progress(self, job: dict) -> None:
        """进度（每个会话的条数、done_until，放进发件流的条数）落盘。不动状态：取消可能就在这时发生。"""
        self.outbox.job_save(job["id"], chats=_meta(job), queued=job["queued"])

    def _load(self, job_id: int) -> dict:
        return _flat(self.outbox.job(job_id))

    def _must(self, job_id: int) -> dict:
        row = self.outbox.job(job_id)
        if row is None:
            raise ValueError("没有这个提取历史的任务，刷新一下。")
        return _flat(row)

    @staticmethod
    def _view(job: dict) -> dict:
        return {k: ([dict(c) for c in job[k]] if k == "chats" else job[k]) for k in VIEW}

    # —— 取数、查 ——

    def _pages(self, chat: dict, start: int):
        """这个会话 [start, 终点) 的记录，台北的一天一窗。问上游用 username（会话名可能重名、互相包含，会问错会话）。
        某一小时多到取不完时记一条活动（照给取到的）。"""
        def full(a, b):
            when = datetime.fromtimestamp(a, TAIPEI).strftime("%Y-%m-%d %H:%M")
            self._log("error", "%s：%s 起这段消息太多，只取到最新的一部分" % (chat["name"] or chat["id"], when))
        return self.source.history(chat["id"], start, chat["end_ts"], on_truncated=full)

    def _group(self, gid: str) -> dict | None:
        return next((g for g in self.monitor.groups() if g["id"] == gid), None)

    def _dests(self, group: dict) -> list:
        out = []
        for dest_id in group.get("destinations") or []:
            try:
                out.append(self.destinations.get(dest_id))
            except DestinationError:  # 已经删掉的目的地跳过
                continue
        return out

    def _names(self) -> dict:
        """username → 会话名（给人看的：任务里、活动里、运行记录里）。读不出会话列表就显示 username。"""
        try:
            return {s["username"]: s.get("chat") or s["username"] for s in self.source.sessions(SESSIONS_MAX)}
        except pipeline.PipelineError:
            return {}

    def _todo(self, dests: list, records: list) -> dict:
        """目的地 id → 这些记录里还没进过它发件流的（重跑重叠的区间时已经入过队的不算）。一个目的地问一次发件流（Outbox.queued）。"""
        ids = [r["id"] for r in records]
        out = {}
        for d in dests:
            have = self.outbox.queued(d["id"], ids) if ids else set()
            out[d["id"]] = [r for r in records if r["id"] not in have]
        return out

    def _clamp(self, start_ts, now: float) -> tuple:
        """起点早于保留期就夹到保留期里最早的一整天（台北今天往前 N-1 天的 0 点）：更早的写进收件箱、JSONL 又会被清理删掉，
        保留期边界那天的 JSONL 再提取还会重复追加。返回 (起点, 原来要的：台北日子 / "all"，没夹是 None)。
        保留期 0（一直留）、没接设置、设置文件坏了（同清理：不拿默认值办事）都不夹。保留期是监控的设置（清理也按它）。"""
        settings = getattr(self.monitor, "settings", None)
        if not settings:
            return start_ts, None
        values, broken = settings.read()
        days = values["retention_days"]
        if broken or not days:
            return start_ts, None
        keep = taipei_midnight((datetime.fromtimestamp(now, TAIPEI).date() - timedelta(days=days - 1)).isoformat())
        if start_ts is not None and start_ts >= keep:
            return start_ts, None
        return keep, "all" if start_ts is None else taipei_day(start_ts)

    def _run_log(self, chat: dict, count: int, began: float, error: str) -> None:
        try:
            self.outbox.run_log("backfill", self.source.source_id, chat["name"] or chat["id"], count, int((time.monotonic() - began) * 1000), error[:200])
        except (sqlite3.Error, OSError):  # 运行记录只是给界面、排查看的
            pass

    def _log(self, kind: str, text: str) -> None:
        if self._log_to:
            try:
                self._log_to(kind, text)
            except Exception:  # 写活动是顺带的，回调出错不能拖垮回填
                pass

    def _alert(self, text: str, job: dict) -> None:
        try:
            self.monitor.alert(text, ("backfill", job["id"]), group_id=job["group_id"])
        except Exception:  # 提醒是顺带的
            pass


def _check(group: dict, chat: dict, page: list) -> None:
    """每一窗做之前看一眼：会话还在组里、上游给回的确实是这个会话的记录；不对就停这个会话（写原因），别的照做。"""
    if chat["id"] not in group["chats"]:
        raise ChatStopped("这个会话已经不在这个组里了，没再往下做")
    if any(not isinstance(r.get("chat"), dict) or r["chat"].get("id") != chat["id"] for r in page):
        raise ChatStopped("上游给回的消息不是这个会话的，没再往下做")


def _article_urls(records: list) -> set:
    return {x["url"] for r in records for x in r.get("links") or []
            if isinstance(x, dict) and x.get("kind") == "article" and isinstance(x.get("url"), str) and x["url"]}


def _flat(row: dict) -> dict:
    """jobs 表的一行 → 任务：chats 列里存的是 {"chats": [...], 见 META}（刚建的还是空列表；旧版存的缺几项，当 None）。"""
    meta = row["chats"] if isinstance(row["chats"], dict) else {"chats": row["chats"]}
    return {**row, **{k: meta.get(k) for k in META}, "chats": meta.get("chats") or [], "zip_error": meta.get("zip_error") or "",
            "was_running": bool(meta.get("was_running"))}


def _meta(job: dict) -> dict:
    return {k: job[k] for k in META}


def _reason(e: Exception) -> str:
    """给人看的出错原因：上游的原话；写不进去的说原因；别的只说类型（不带记录内容）。"""
    if isinstance(e, (pipeline.PipelineError, ChatStopped)):
        return str(e)[:200]
    if isinstance(e, (sqlite3.Error, OSError)):
        return ("写不进去：%s" % (getattr(e, "strerror", None) or str(e) or type(e).__name__))[:200]
    return "内部错误：%s" % type(e).__name__
