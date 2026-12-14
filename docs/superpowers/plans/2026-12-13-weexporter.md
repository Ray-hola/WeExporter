# WeExporter：来源层、发件流（推 / 拉）与一键回填 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 wechat-cli 控制台做成发端 WeExporter：统一的来源层取数，带确认的发件流可靠地推给接收端或让接收端来拉，监控组能一键回填历史、先推历史再推增量。

**Architecture:** 新增 `wechat_sources.py`（来源接口 + 微信来源 + 统一过滤）、`wechat_outbox.py`（`.local/outbox.db`：批次、已发索引、回填任务、运行记录）、`wechat_sender.py`（发送线程）、`wechat_feed.py`（拉取口监听）、`wechat_backfill.py`（回填任务）。监控只负责取增量、放进发件流；发送、拉取、回填各自独立，控制台把它们接起来并加界面。

**Tech Stack:** Python 3 标准库（sqlite3、http.server、urllib、threading），原生 JS 页面，Playwright 测试页（只在 scratchpad）。

**Spec:** `docs/superpowers/specs/2026-12-13-weexporter-design.md`

## Global Constraints

- 不加任何第三方依赖（Python 只用标准库；页面不引外部脚本）。
- `.local/` 下新文件（`outbox.db` 及其 `-wal`/`-shm`）权限 600：库文件先以 600 建好再打开（照 `wechat_inbox.Inbox` 的做法），WAL。
- 记录格式 `wechat-message/1`（`wechat_records.SCHEMA`）。推出去的记录用 `wechat_records.public(record)`，再去掉 `media.file`、`media.url`。
- `source_id = "wechat-" + sha256(Path(db_dir).parent.name 的 UTF-8)[:12]`，`db_dir` 取自 `~/.wechat-cli/config.json`；读不到时 `"wechat-local"`。
- 信封：`{"batch_id", "seq", "schema", "source_id", "kind", "group": {"id", "name"}, "records": [...]}`，每批最多 **100** 条、序列化后不超过 **1,000,000** 字节；`kind` ∈ `backfill / live / manual`。
- 记录批的 `batch_id = sha256(json.dumps({"schema": …, "source_id": …, "ids": sorted(ids)}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()`。
- 链接批（前哨链接网关、链接型 webhook）：正文**只有** `{"batch_id", "urls"}`，`urls` 去重排序后最多 **50** 个，`batch_id = sha256(json.dumps(sorted(urls), separators=(",", ":")).encode()).hexdigest()`（和 `wechat_cli` / PR #6 客户端一致）。
- 推送结果：2xx 发出（回执里有 `batch_id`/`total` 必须对得上）；429 按 `Retry-After`；5xx 和网络错误退避 **30、120、600、1800、3600** 秒（之后一直 3600），从建批起满 **86400** 秒搁置；400/409/413/422 立即搁置；401/403 立即搁置、原因「令牌不对」。前哨链接网关每个目的地每分钟最多 **20** 批。
- 拉取口：默认 `127.0.0.1:8766`；`GET /v1/feed/next?after=<seq>&limit=<n>`（`limit` 最大 **50**）、`POST /v1/feed/ack`；`Authorization: Bearer <令牌>`，令牌只存 sha256；已确认的批次 **7** 天后删。
- **时间**：`timestamp`（Unix 秒）是唯一真相；给人看的时间和「哪一天」一律台北时间 `wechat_records.TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")`（不引 zoneinfo）：记录 `time`、按天 JSONL / 媒体文件夹、回填日期、清理、导出文件名、页面显示。只有传给上游 `wechat-cli` 的 `--start-time/--end-time` 按本机时区写。
- 页面文案中文；网格沿用现有规则（左栏 300px、`--pad` 贴边行、表单标签列 7em、控件 36px、小按钮 30px）。
- **不提交**：Ray 开口才 commit。每个任务的检查点是「全部测试通过」。
- 测试沿用项目风格：脚本里 `check(label, ok, got)`，跑 `.venv/bin/python tests/<file>.py`，最后一行 `FAILS: 0`；新测试文件从 `tests/checks.py` 导入 `check, raises, tmpdir, write_json, summary`。测试里起子进程一律 `env={**os.environ, "XDG_CONFIG_HOME": <临时目录>, "HOME": <临时目录>}`；`wechat_records.ARCHIVE_DIR`、`EXPORT_DIR` 指临时目录。
- 不启动、停止、重启真实控制台或菜单栏 app，不跑 `app/build.sh`，不读微信数据、`.local/`、`~/Downloads`。

## Review Focus

1. 「全部」回填一个大群（几万条、跨几百天）：一窗一窗读、一窗一窗放进发件流，内存不随总量涨，页面照常响应 → Task 7 测「12,000 条跨 40 天：每个窗口单独入队，任何时候进程里最多一个窗口的记录」。
2. 目的地删掉时它还有排队的批次：发送线程跳过、标「目的地已删除」搁置，不崩 → Task 5 测。
3. 回填进行中组被删或会话被移出：任务干净地停成「已取消」，已入队的照发，不抛异常 → Task 7 测。
4. 发送到一半控制台重启（批次停在 `sending`）：启动时改回 `pending` 重发（接收端按 `batch_id` 幂等） → Task 2 测 `Outbox.__init__` 复位。
5. 设备时区不是 +08:00（比如美西）：回填「最近 7 天」从台北 0 点算、按台北日切窗口，传给上游的时间换回本机时区后不重不漏；起点含、终点不含，终点前一秒的有、终点那一秒的没有 → Task 1 用 `TZ=America/Los_Angeles` 跑桩测 `history` 边界和 `time` 字段。

---

## 任务之间的文件归属（并行时按这个分）

| 任务 | 只改这些文件 | 前置 |
|---|---|---|
| 1 来源层 | `wechat_sources.py`(新)、`wechat_monitor.py`（取增量那段、`passes`）、`tests/test_sources.py`(新)、`tests/test_monitor.py`、`tests/test_console.py`（只改 `monitor.passes` / `monitor.DRAIN_*` 的引用） | — |
| 2 发件流存储 | `wechat_outbox.py`(新)、`tests/test_outbox.py`(新) | — |
| 3 目的地推送 | `wechat_destinations.py`、`tests/test_destinations.py`(新) | — |
| 10 文档和打包 | `README.md`、`docs/protocol.md`(新)、`docs/message-json.md`、`scripts/build_bundle.sh` | — |
| 4 拉取口 | `wechat_feed.py`(新)、`wechat_settings.py`、`tests/test_feed.py`(新)、`tests/test_settings.py` | 2、3 |
| 5 发送线程 | `wechat_sender.py`(新)、`tests/test_sender.py`(新) | 2、3 |
| 6 监控接发件流 | `wechat_monitor.py`、`wechat_inbox.py`、`tests/test_monitor.py`、`tests/test_inbox.py` | 1、2 |
| 7 回填 | `wechat_backfill.py`(新)、`tests/test_backfill.py`(新) | 1、2、6 |
| 8 控制台接线 | `wechat_cli_web.py`、`wechat_destinations.py`（删旧投递）、`tests/test_console.py` | 4、5、7 |
| 9 页面 | `web/**`、scratchpad 测试页 | 8 的接口（可先按本计划的合约对着 mock 做） |

---

### Task 1: 来源层

**Files:**
- Create: `wechat_sources.py`
- Modify: `wechat_monitor.py`（`passes`、`_words`、`DRAIN_LIMIT/DRAIN_TIMEOUT/DRAIN_MIN` 和 `_drain` 里「取 + 去重」那段搬走；`_drain` 改调 `source.new_since`；清理的 `cutoff` 按台北日子）、`wechat_records.py`（台北时间工具；按天文件夹、导出文件名、`exported_at` 用台北）、`wechat_cli_plus.py`（`build_record` 的 `time` 用台北）
- Test: `tests/test_sources.py`；`tests/test_monitor.py`、`tests/test_console.py` 里对 `monitor.passes`、`monitor.DRAIN_*` 的引用改成 `wechat_sources`

**Interfaces:**
- Produces（`wechat_sources.py`）：
  - 常量 `DRAIN_LIMIT = 5000`、`DRAIN_TIMEOUT = 300`、`DRAIN_MIN = 50`（从 `wechat_monitor` 原样搬来，注释一起搬）。
  - `passes(group: dict, record: dict) -> bool`、`words(value, label: str) -> list`（原 `_words`）——原样搬；`wechat_monitor` 改成 `from wechat_sources import passes, words as _words`，旧名字继续能用。
  - `account_source_id(config_file: Path | None = None) -> str`（默认 `Path.home() / ".wechat-cli" / "config.json"`）。
  - `class WeChatSource`：
    - `__init__(self, cli_bin: str, source_id: str | None = None)`；属性 `source_id`、`kind = "wechat"`、`name = "本机微信"`。
    - `status(self) -> dict` → `{"id", "name", "state": "ready" | "needs_init" | "error", "detail"}`（据 `pipeline.setup_status`）。
    - `sessions(self, limit: int = 50) -> list[dict]`（`pipeline.list_sessions` 原样）。
    - `history(self, chat: str, start_ts: int, end_ts: int, on_truncated=None) -> Iterator[list[dict]]`：`start_ts` 含、`end_ts` 不含；一次给一个时间窗的记录（`WECHAT_PLUS_JSON=1` 的结构化记录，带内部字段），窗内按 `(timestamp, id)` 从旧到新。
    - `new_since(self, chat: str, cursor: dict, session_ts: int) -> tuple[list[dict], dict]`：返回（新记录，从旧到新、每条带 `_line`；处理完后要存的游标）。
    - `query(self, display: bool = False, **kwargs) -> tuple[str, list]`：`display=False` 时 `pipeline.query_messages(self.cli_bin, **kwargs, records=True)`（导出 JSON、`/api/messages` 用）；`display=True` 时 `media=True` 的「行 + 媒体标记」（查询历史页用），其余参数原样转发。
  - `default_source(cli_bin: str) -> WeChatSource`。
  - `wechat_records.py` 新增：`TAIPEI`、`taipei_iso(ts: int) -> str`（`2026-12-13T21:05:00+08:00`）、`taipei_day(ts: int) -> str`（`2026-12-13`）、`taipei_midnight(day: str) -> int`（`"2026-12-13"` → 那天台北 0 点的 Unix 秒）、`taipei_now_str() -> str`（`%Y-%m-%d %H:%M:%S`）。

- [ ] **Step 1: 写失败的测试 `tests/test_sources.py`**

用一个写在临时目录里的桩 `wechat-cli`（按 `--start-time`/`--end-time`/`--limit` 过滤、`history` 结构化输出，形状照 `tests/stub-wechat-cli` 的 `WECHAT_PLUS_JSON` 分支；不要改 `tests/stub-wechat-cli`）。断言：

```python
check("source_id：账号文件夹名哈希", account_source_id(cfg) == "wechat-" + hashlib.sha256("wxid_abc_1234".encode()).hexdigest()[:12])
check("source_id：读不到配置", account_source_id(tmpdir() / "none.json") == "wechat-local")
pages = list(src.history("群A", ts("2026-03-01 00:00:00"), ts("2026-03-04 00:00:00")))
flat = [r["timestamp"] for p in pages for r in p]
check("history：从旧到新、不重", flat == sorted(set(flat)))
check("history：终点前一秒的有、终点那一秒的没有", ts("2026-03-03 23:59:59") in flat and ts("2026-03-04 00:00:00") not in flat)
check("history：一天一个窗口", len(pages) == 3)
# 某天条数 >= DRAIN_LIMIT：对半拆到不满为止；拆到 1 小时还满就回调 on_truncated 并照给
check("history：满了对半拆", ...)            # DRAIN_LIMIT 临时改 10，一天塞 25 条 → 25 条都拿到
check("history：1 小时还满 → on_truncated", ...)
# new_since：把 test_monitor 里「同一分钟丢消息」「两条一样的文字」「旧版游标」「超时降上限」几组用例改成直接调 new_since 的形式
check("new_since：同一分钟后到的不丢", ...)
check("new_since：超时 → cursor['limit'] 降到十分之一并抛 PipelineError", ...)
check("new_since：不改传进来的游标（超时的 limit 除外）", ...)
check("passes 搬家后 wechat_monitor.passes 仍可用", monitor.passes is wechat_sources.passes)
# 时区：子进程 / os.environ['TZ'] + time.tzset() 设成 America/Los_Angeles 跑
check("time 字段是台北时间", rec["time"].endswith("+08:00") and rec["time"] == taipei_iso(rec["timestamp"]))
check("按天文件夹按台北的日子", Archive 写出的日期 == taipei_day(ts))
check("history 按台北日切窗、设备在美西也不重不漏", ...)
check("taipei_midnight('2026-12-13') == 1797091200", taipei_midnight("2026-12-13") == 1797091200)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python tests/test_sources.py` → Expected: `ModuleNotFoundError: wechat_sources`

- [ ] **Step 3: 实现 `wechat_sources.py`，`wechat_monitor._drain` 改调 `new_since`**

`history` 的窗口：从 `start_ts` 起按台北日历日切 `[当天 00:00, 次日 00:00)`（用 `taipei_midnight`），和 `[start_ts, end_ts)` 取交集；每窗跑 `history <chat> --start-time <窗起> --end-time <窗止前一秒> --limit DRAIN_LIMIT`（上游 `--end-time` 含这一秒）；结果条数 ≥ `DRAIN_LIMIT` 且窗长 > 3600 秒就对半拆、递归；≤ 3600 秒还满就 `on_truncated(窗起, 窗止)`（没给回调就忽略）并照给。传给上游的时间格式用 `time.localtime`（本机时区，和 `pipeline.query_args` 一致）。`query(display=True)` 给页面的每行时间（上游给的是本机时区、到分钟）换成台北时间再返回。`build_record` 的 `time` 改用 `taipei_iso`；`Archive` 的按天文件夹改用 `taipei_day`；监控清理的 `cutoff` 改成「台北今天往前 N 天」那一天。

`new_since` 就是现在 `_drain` 里从 `start = …` 到算出 `fresh / new_hashes / high` 的那段，加上「处理完后游标」的计算：返回的游标 = 传入游标的浅拷贝，去掉 `limit`，`ts`/`floor` 按 `_advance(…, max(high, session_ts))` 推进，`hashes = (旧 + 新)[-400:]`。没有新记录时同样返回推进到 `session_ts` 的游标。`_floor`、`_advance`、`_hash`、`line_time` 一起搬过来（`wechat_monitor` 里保留同名引用）。

`_drain` 改成：`records, nxt = self.source.new_since(session["chat"], mark, session_ts)`，其余（分组、存 JSON、收件箱、投递、超时日志）逻辑和现在一样；原来「投递成功才推进」的那两行改成在成功时 `self.marks[key] = {**nxt, "archived": mark.get("archived"), "group": mark.get("group")}`（`archived`/`group` 仍由监控维护）。`Monitor.__init__` 多一个参数 `source=None`，默认 `wechat_sources.default_source(cli_bin)`。

- [ ] **Step 4: 跑测试**

Run: `.venv/bin/python tests/test_sources.py`、`tests/test_monitor.py`、`tests/test_console.py`、`tests/test_inbox.py`、`tests/test_settings.py` → 都是 `FAILS: 0`（现有监控测试一条不能少）。

---

### Task 2: 发件流存储 `wechat_outbox.py`

**Files:**
- Create: `wechat_outbox.py`
- Test: `tests/test_outbox.py`

**Interfaces:**
- Consumes：`wechat_records.public`、`wechat_records.SCHEMA`。
- Produces：
  - 常量 `ENVELOPE_MAX_RECORDS = 100`、`ENVELOPE_MAX_BYTES = 1_000_000`、`LINKS_MAX = 50`、`FEED_LIMIT_MAX = 50`、`KEEP_DONE_DAYS = 7`、`BACKOFF = (30, 120, 600, 1800, 3600)`、`GIVE_UP_SEC = 86400`。
  - `links_mode(dest: dict) -> bool`：`dest["type"] == "qianshao" or (dest["type"] == "webhook" and dest.get("content") == "links")`。
  - `push_record(record: dict) -> dict`：`public(record)` 再去掉 `media.file`、`media.url`。
  - `class Outbox`：
    - `__init__(self, path: Path)`：600 建库、WAL；建表 `batches`、`items`、`jobs`、`runs`；**把所有 `status='sending'` 改回 `pending`**（重启后重发）。
    - `enqueue(self, dest: dict, group: dict, records: list, kind: str, source_id: str, now: float) -> list[str]`：一个事务里：跳过 `(dest_id, record_id)` 已在 `items` 的；记录批按条数和字节切批；链接批取每条 `links[]` 里 `kind == "article"` 的 `url`，去重后每 50 个一批，没有链接的记录也写进 `items`（`batch_id` 为空，表示「无链接，不用发」）；拉取口目的地（`type == "pull"`）一律记录批。返回新批次的 `batch_id`。
    - `due(self, now: float) -> list[dict]`：每个推送型目的地（`type != "pull"`）给出 `seq` 最小的、`status = 'pending'` 且 `next_at <= now` 的一批 → `{"batch_id", "seq", "dest_id", "group_id", "kind", "body": dict, "attempts", "created"}`。
    - `begin(self, batch_id: str, dest_id: str) -> None`（→ `sending`）、`mark_sent(self, batch_id, dest_id, receipt: dict, now) -> None`、`mark_failed(self, batch_id, dest_id, reason: str, now: float, retry_after: float | None = None, permanent: bool = False) -> str`（返回新状态 `pending` / `parked`）、`retry(self, batch_id, dest_id) -> bool`、`discard(self, batch_id, dest_id) -> bool`。
    - `sent_recent(self, dest_id: str, now: float, window: int = 60) -> int`。
    - `feed_next(self, dest_id: str, after: int, limit: int) -> dict` → `{"batches": [body…], "next_after": int, "has_more": bool}`（只给 `pending`、`seq > after`、按 `seq`；`limit` 夹在 1–50）。
    - `ack(self, dest_id: str, now: float, through_seq: int | None = None, batch_ids: list | None = None) -> list[str]`（只动这个目的地的 `pending` 批；→ `acked`；返回这次确认的 `batch_id`）。
    - `record_ids(self, batch_id: str, dest_id: str) -> list[str]`。
    - `status(self, dest_id: str) -> dict` → `{"queued": int, "parked": [{"batch_id", "seq", "count", "reason", "created"}], "last_sent": str | None}`。
    - `prune(self, now: float) -> None`：删 `sent/acked/discarded` 且超过 7 天的批次（`items` 留着），删 7 天前的 `runs`。
    - 回填任务：`job_create(self, group_id: str, start_ts: int | None, then_run: bool, now: float) -> int`、`job(self, job_id: int) -> dict | None`、`job_for_group(self, group_id: str) -> dict | None`（最新一个）、`jobs_active(self) -> list[dict]`（`scanning/ready/running`）、`job_save(self, job_id: int, **fields) -> None`（`state`、`chats`（JSON 列表）、`total`、`queued`、`zip`、`error`）。
    - 运行记录：`run_log(self, kind: str, source_id: str, chat: str, count: int, ms: int, error: str = "", now: float = None) -> None`、`runs(self, limit: int = 100) -> list[dict]`。
  - 信封里 `seq` 就是这行的自增 `seq`；`(dest_id, batch_id)` 唯一。

- [ ] **Step 1: 写失败的测试** — 断言（值照 Global Constraints）：
  - 同样的记录对同一目的地 `enqueue` 两次，第二次返回 `[]`；对另一个目的地照样入队。
  - `batch_id` 按公式算，记录顺序打乱结果不变。
  - 250 条 → 3 批（100、100、50）；单条 600 KB 的两条 → 2 批（字节上限）。
  - 链接批正文的键只有 `batch_id`、`urls`；120 个不同链接 → 3 批（50、50、20）；没链接的记录进 `items` 但不出批。
  - `push_record` 去掉 `media.file`、`media.url` 和 `_` 开头的键。
  - `due` 每个目的地只给最小 `seq` 的一批；`pull` 目的地不出现。
  - `mark_failed`：第 1–6 次的 `next_at` 依次 +30/+120/+600/+1800/+3600/+3600；`retry_after=90` 时取 `max(90, 退避)`；`permanent=True` → `parked`；`created` 满 86400 秒 → `parked`。
  - 重开 `Outbox`：`sending` 变回 `pending`。
  - `feed_next` / `ack`：`through_seq` 只确认这个目的地的；没确认的再取到同一个 `batch_id`；`limit=500` 按 50 给。
  - `prune` 删 8 天前已发的、留 6 天前的、留 `items`。
  - 库文件和 `-wal`、`-shm` 权限 600。
  - 任务：`job_create` → `job_save(state="running", chats=[…])` → `jobs_active` 有它；`state="done"` 后没有。
- [ ] **Step 2: 跑测试确认失败**：`.venv/bin/python tests/test_outbox.py` → `ModuleNotFoundError`
- [ ] **Step 3: 实现 `wechat_outbox.py`**（连接、加锁、建库方式照 `wechat_inbox.Inbox`）
- [ ] **Step 4: 跑测试** → `FAILS: 0`

---

### Task 3: 目的地推送

**Files:**
- Modify: `wechat_destinations.py`（新增类型和 `push`；旧的 `deliver_to/_deliver/_payload/_deliver_webhook/_deliver_qianshao` 先保留，Task 8 再删）
- Test: `tests/test_destinations.py`

**Interfaces:**
- Produces：
  - `TYPES = ("webhook", "qianshao", "weimporter", "pull")`、`WEIMPORTER_PATH = "/v1/records/batches"`、`WEIMPORTER_KEYCHAIN = "weexporter.weimporter"`。
  - `class PushError(Exception)`：`__init__(self, reason: str, permanent: bool, retry_after: float | None = None)`，属性同名。
  - `DestinationStore.add(data)` 新增：
    - `weimporter`：`url`（`https?://` 基地址，去掉末尾 `/`）+ `token`（≥ 32 个 URL 安全字符）→ 令牌存钥匙串（service `WEIMPORTER_KEYCHAIN`，account `sha256(origin)`，写法照 `wechat_cli.keychain_token`，走 stdin，不进 argv），`content` 固定 `records`。
    - `pull`：只要名称；生成 `secrets.token_urlsafe(32)`，只存 `token_sha256`；返回 `{"id", "token", "note": "拉取令牌只显示这一次"}`；`content` 固定 `records`。
  - `DestinationStore.get(self, dest_id: str) -> dict`（原 `_get` 的公开版）。
  - `DestinationStore.push(self, dest: dict, body: dict) -> dict`：发一批，返回回执 dict（webhook 没有 JSON 回执时返回 `{}`）；失败抛 `PushError`。
    - webhook：沿用 HMAC 签名头 `X-Wechat-Signature` 和可选 Bearer，发到填的地址。
    - qianshao：`wechat_cli.request(gw, upload_token(gw), BATCHES, body)`。
    - weimporter：`POST <url>/v1/records/batches`，Bearer 从钥匙串取。
    - 分类照 Global Constraints；`Retry-After` 只认秒数；回执有 `batch_id` 却不等、或有 `total` 却不等于这批条数（`len(records)` 或 `len(urls)`）→ `PushError("回执对不上", permanent=False)`；钥匙串读不到 → `PushError("读不到令牌…", permanent=True)`。
  - `DestinationStore.by_token(self, token: str) -> dict | None`：只看 `pull` 类，`hmac.compare_digest` 比 sha256。
  - `public()` 多给 `type` 的中文名不用（页面自己映射）；`pull` 类不出现 `token_sha256`。

- [ ] **Step 1: 写失败的测试**（用本进程里起在 `127.0.0.1:0` 的 `ThreadingHTTPServer` 当接收端，按路径回不同状态码；钥匙串用 monkeypatch 替掉 `subprocess.run`，不碰真钥匙串）。断言：
  - 2xx → 返回回执；回执 `batch_id` 不对 → `PushError(permanent=False)`。
  - 429 + `Retry-After: 90` → `retry_after == 90`，不是 permanent。
  - 500、连接被拒 → 不是 permanent。
  - 400/409/413/422 → permanent。
  - 401/403 → permanent，`reason == "令牌不对"`。
  - 签名头等于 `sha256=` + HMAC。
  - weimporter 打到 `/v1/records/batches`，带 Bearer。
  - pull 的 `add` 返回的令牌 `by_token` 找得到、错令牌找不到。
  - `destinations.json` 里没有明文拉取令牌，`public()` 里也没有 `token_sha256`。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**
- [ ] **Step 4: 跑测试** → `tests/test_destinations.py`、`tests/test_console.py` 都 `FAILS: 0`

---

### Task 4: 拉取口 `wechat_feed.py` 和设置项

**Files:**
- Create: `wechat_feed.py`
- Modify: `wechat_settings.py`（`DEFAULTS` 加 `"feed": {"on": false, "host": "127.0.0.1", "port": 8766}`，`save` 校验）
- Test: `tests/test_feed.py`、`tests/test_settings.py`

**Interfaces:**
- Consumes：`Outbox.feed_next/ack`（Task 2）、`DestinationStore.by_token`（Task 3）。
- Produces：
  - 设置校验：`host` 只能是 IPv4 字面量（`127.0.0.1`、`0.0.0.0` 或私有网段地址），`port` 1024–65535，且不能等于控制台端口（`Settings.save(data, console_port: int | None = None)` 多一个可选参数）；不合法抛 `ValueError`，消息点名「拉取口」。
  - `class FeedServer`：`__init__(self, outbox, destinations, host: str, port: int, on_ack=None)`（`on_ack(dest: dict, batch_ids: list[str])`，确认后调，Task 8 接到收件箱写 `state="taken"`；回调出错不影响回应）、`start(self) -> None`（绑不上抛 `OSError`）、`stop(self) -> None`、属性 `address -> str`（`"host:port"`）。
  - 接口只有：
    - `GET /v1/feed/next?after=&limit=` → 200 `{"batches", "next_after", "has_more"}`。
    - `POST /v1/feed/ack`，体 `{"through_seq": int}` 或 `{"batch_ids": [str]}`，16 KB 上限 → 200 `{"acked": n}`（n = 这次确认的批数），并调 `on_ack`。
  - 鉴权：没令牌或令牌不对 → 401 `{"error": "令牌不对"}`（不透露有没有这个发件流）；别的路径 → 404；参数不对 → 400。不发任何 CORS 头，不认控制台令牌。

- [ ] **Step 1: 写失败的测试**。断言：
  - 起在 `127.0.0.1:0`：错令牌 401；对的令牌取到自己的批、取不到别的目的地的。
  - `after` 生效；`limit=999` 最多 50；确认后不再给；没确认的再取同一个 `batch_id`；确认时 `on_ack` 收到这次确认的 `batch_id`，回调抛异常也照样回 200。
  - `/`、`/api/state` 404；坏 JSON 400；17 KB 的体 413。
  - 响应头里没有 `Access-Control-Allow-Origin`。
  - 设置：`{"feed": {"host": "8.8.8.8"}}` 拒；`port` 等于控制台端口拒；默认值照抄。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**（`ThreadingHTTPServer` + 自己的 Handler，结构照 `wechat_cli_web` 的写法，后台线程跑 `serve_forever`）
- [ ] **Step 4: 跑测试** → `test_feed`、`test_settings` 都 `FAILS: 0`

---

### Task 5: 发送线程 `wechat_sender.py`

**Files:**
- Create: `wechat_sender.py`
- Test: `tests/test_sender.py`

**Interfaces:**
- Consumes：`Outbox.due/begin/mark_sent/mark_failed/sent_recent/record_ids`（Task 2），`DestinationStore.get/push/PushError`（Task 3），`Inbox.record_delivery(msg_ids, group_id, results)`（结果里带 `state`，见 Task 6）。
- Produces：
  - `QIANSHAO_PER_MIN = 20`、`TICK = 2`。
  - `class Sender`：`__init__(self, outbox, destinations, inbox=None, log=None, alert=None)`（`log(kind: str, text: str)` 写活动；`alert(text: str, key)` 在批次被搁置时调，`key = ("park", dest_id)`，Task 8 接到 `Monitor.alert`）；`step(self, now: float) -> int`；`send_now(self, dest_id: str, batch_ids: list[str], now: float) -> dict`（手动「发到…」：立刻发这几批，返回 `{"id", "name", "ok", "detail", "time", "state"}`）；`start(self)`、`stop(self)`（每 `TICK` 秒 `step` 一次的守护线程）。
  - 每批发完：`inbox.record_delivery(record_ids, group_id, [{"id": dest_id, "name", "ok", "detail", "time", "state"}])`，`state` 为 `sent`（成功）、`failed`（搁置）；重试中不写（保持 `queued`）。
  - 目的地已删（`get` 抛 `DestinationError`）→ 这批 `mark_failed(..., "目的地已删除", permanent=True)`。
  - 前哨链接网关：`sent_recent(dest_id, now) >= 20` 时这一轮跳过这个目的地。

- [ ] **Step 1: 写失败的测试**（用假的 outbox / destinations / inbox 对象，或真 `Outbox` + 假 `push`）。断言：
  - 成功 → `mark_sent`、收件箱写 `state="sent"`。
  - `PushError(permanent=True)` → 搁置、收件箱写 `failed` 带原因。
  - `PushError(retry_after=90)` → `next_at` ≥ now+90。
  - 一个目的地一直 500 不影响另一个目的地这一轮发出。
  - 前哨第 21 批在同一分钟里不发。
  - 目的地已删 → 搁置、不抛异常。
  - `send_now` 立刻发、返回结果。
  - `step` 里 `push` 抛任意异常也不让线程死（记活动、按非永久失败处理）。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**
- [ ] **Step 4: 跑测试** → `FAILS: 0`

---

### Task 6: 监控接发件流、收件箱投递状态

**Files:**
- Modify: `wechat_monitor.py`、`wechat_inbox.py`
- Test: `tests/test_monitor.py`、`tests/test_inbox.py`

**Interfaces:**
- Consumes：`WeChatSource.new_since`（Task 1）、`Outbox.enqueue`（Task 2）。
- Produces：
  - `Monitor.__init__(..., outbox=None, source=None)`；`destinations` 参数保留（取目的地配置用 `destinations.get`）。
  - 组多 `source_id`：`_load_state` 里 `g.setdefault("source_id", self.source.source_id)`；`save_group` 保留已有值、新组填当前来源。
  - `Monitor.seed_marks(self, gid: str, chats: list[str], ts: int) -> None`：给还没有游标的会话设 `{"ts": ts, "hashes": [], "floor": ts}`，已有的不动；落盘。
  - `Monitor.cursor_ts(self, gid: str, chat: str) -> int | None`。
  - `Monitor.alert(self, text: str, key, group_id: str = "") -> None`：现有 `_error_once` 的公开版（同样 10 分钟限流、免打扰照旧）。
  - 每次 `_drain` 调一次 `self.outbox.run_log("live", source_id, chat, 条数, 毫秒, 错误)`（有 outbox 时）。
  - `Inbox`：`deliveries` 表加 `state TEXT NOT NULL DEFAULT ''`（老库用 `PRAGMA table_info` 判断后 `ALTER TABLE` 补列）；`record_delivery` 的结果可带 `state`；`_items` 给每个投递加 `state`，老行空 `state` 时按 `ok` 补成 `sent` / `failed`。取值：`queued / sent / taken / failed`。

- [ ] **Step 1: 写失败的测试**。断言：
  - 监控取到新消息 → 每个目的地 `enqueue` 一次（`kind="live"`），收件箱写 `state="queued"`。
  - 游标在入队后才推进。
  - `enqueue` 抛 `sqlite3.OperationalError` → 游标不动，下一轮同一批又出现、只入队一次（`items` 去重）。
  - 目的地 HTTP 一直失败 → 不影响游标前进（监控不再调推送）。
  - 老组补上 `source_id`。
  - `seed_marks` 只补没有的。
  - 收件箱老库补列后 `_items` 的老行 `state` 正确。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**：`_drain` 里原来 `self.destinations.deliver_to(...)` 那段换成对 `group["destinations"]` 里每个还存在的目的地调 `self.outbox.enqueue(dest, group, [m["record"] for m in wanted], "live", self.source.source_id, now)`；全部成功才写游标（`self.marks[key] = {**nxt, ...}`）；`stats["forwarded"]` 改记入队条数；活动写「N 条 → 目的地：已排进发件流」；投递失败的提醒事件挪给 Task 5 的发送线程（搁置时）。没有 `outbox`（老测试）时保持现在的直接投递路径不变，Task 8 接上后再删。
- [ ] **Step 4: 跑测试** → `test_monitor`、`test_inbox`、`test_console` 都 `FAILS: 0`

---

### Task 7: 回填任务 `wechat_backfill.py`

**Files:**
- Create: `wechat_backfill.py`
- Test: `tests/test_backfill.py`

**Interfaces:**
- Consumes：`WeChatSource.history`、`passes`（Task 1）；`Outbox.enqueue/job_*`（Task 2）；`Monitor.groups/set_running/seed_marks/cursor_ts`（Task 6，`set_running` 已有）；`DestinationStore.get`；`Inbox.add/mark_read/record_delivery`；`wechat_records.Archive`（经 `archive_for(group)`）、`wechat_records.export_zip`、`wechat_records.add_yuanbao`。
- Produces：
  - `class Backfill`：`__init__(self, outbox, monitor, source, destinations, inbox, archive_for, export_dir, cli_bin, log=None)`。
  - `start(self, group_id: str, start_ts: int | None, then_run: bool, now: float) -> dict`：`start_ts=None` 表示全部（用 0）；同组已有进行中的任务 → `ValueError("这个组正在提取历史")`；建任务（`state="scanning"`），后台线程扫描：每个会话的终点 = 现有游标 `cursor_ts`，没有游标的 = `int(now) + 1` 并 `seed_marks(gid, [这些会话], int(now))`；按组过滤数每个会话的条数；完了 `state="ready"`。
  - `confirm(self, job_id: int) -> dict`：只接受 `ready`；组在跑就先 `set_running(gid, False)` 并记下；`state="running"`，后台线程从旧到新一窗一窗做：
    1. 过滤；
    2. 进收件箱，然后 `mark_read(ids)`，不发事件；
    3. 组开了存 JSON 就写存档；
    4. 每个目的地 `enqueue(..., "backfill", ...)`，再写收件箱 `state="queued"`；
    5. 每窗做完记会话进度 `done_until`，并 `outbox.run_log("backfill", source_id, chat, 条数, 毫秒, 错误)`。

    全部做完再读一遍同样区间打 zip（`export_zip(f"{组名}-历史-{起}_{止}", …)`，失败只在任务里记 `zip_error`）；`state="done"`；之前在跑或 `then_run` 就 `set_running(gid, True)`。
  - `cancel(self, job_id: int) -> dict`：`scanning/ready/running` → `cancelled`（线程在下一窗前停）；之后照「之前在跑或 then_run」恢复组。
  - `get_for_group(self, gid: str) -> dict | None`、`resume(self) -> None`（启动时把 `scanning/running` 的接着做，`running` 从每个会话的 `done_until` 接）。
  - 任务字典：`{"id", "group_id", "state", "start_ts", "then_run", "chats": [{"id", "name", "end_ts", "count", "done_until", "error"}], "total", "queued", "zip", "zip_error", "error", "eta_min"}`；`eta_min` 只对前哨链接网关算：链接批数 / 20。

- [ ] **Step 1: 写失败的测试**（真 `Outbox`、真 `Inbox`、临时目录、桩 `wechat-cli`；监控用真 `Monitor` 但不起线程）。断言：
  - 没开始的组：终点 = `now+1`，回填后游标 `floor = now`。
  - 在跑的组：终点 = 游标；回填期间组暂停，完了恢复。
  - 收件箱里全部已读，没有事件。
  - 开了存 JSON 的有 JSONL；zip 在 `export_dir`。
  - 再回填一次重叠区间只入队缺的。
  - 某会话桩返回错误 → 这个会话 `error`，别的会话照做，任务 `done`。
  - 取消：`cancelled`，已入队的还在。
  - 组在回填中被删 → `cancelled`，不抛异常（Review Focus 3）。
  - 重启（新 `Backfill` 对象 + `resume()`）从 `done_until` 接着做，不重复入队。
  - 12,000 条跨 40 天：每窗单独入队（Review Focus 1：数 `enqueue` 调用次数 ≥ 40，监视最大单次条数 ≤ 一天的量）。
  - 前哨链接网关 `eta_min` = `ceil(链接批数 / 20)`。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**
- [ ] **Step 4: 跑测试** → `FAILS: 0`

---

### Task 8: 控制台接线

**Files:**
- Modify: `wechat_cli_web.py`、`wechat_destinations.py`（删掉旧的 `deliver_to/_deliver/_payload/_deliver_webhook/_deliver_qianshao`，`test` 改走 `push`）、`wechat_monitor.py`（删掉没有 outbox 时的直接投递分支）
- Test: `tests/test_console.py`

**Interfaces:**
- Consumes：Task 1–7 全部。
- Produces（页面用，Task 9 照这个做）：
  - `App.__init__`：`self.source = wechat_sources.default_source(cli_bin())`、`self.outbox = Outbox(config_path.with_name("outbox.db"))`；`Monitor(..., outbox=self.outbox, source=self.source)`；`self.sender = Sender(...)`；`self.backfill = Backfill(...)`；`self.feed = None`。
  - `App.start()` 多做：`sender.start()`、`backfill.resume()`、`outbox.prune(now)`；设置里 `feed.on` 就起 `FeedServer`（`on_ack` 接收件箱 `state="taken"`），起不来只记活动。`Sender` 的 `log` 接 `monitor._log`、`alert` 接 `monitor.alert`。
  - 新 GET（只要 Host 校验）：
    - `/api/backfill?group=<gid>` → `{"job": 任务字典 | null}`；
    - `/api/outbox` → `{"<dest_id>": Outbox.status(...)}`；
    - `/api/sources` → `[WeChatSource.status()]`。
  - 新 POST（进 `POST_ACTIONS`，带 Origin + 令牌校验）：
    - `backfill-start {"group", "start": "YYYY-MM-DD" | "", "then_run": bool}`（日期按本地 00:00 转秒；空 = 全部）；
    - `backfill-confirm {"job"}`、`backfill-cancel {"job"}`；
    - `outbox-retry {"dest", "batch"}`、`outbox-discard {"dest", "batch"}`。
  - `destination-add` 支持 `weimporter`（`url`、`token`）和 `pull`（返回一次性 `token`）；`destination-test` 走 `push`（不入发件流）。
  - `settings-save` 带 `feed` 时：校验（传控制台端口）、按新值重起拉取口；`/api/state` 多 `"feed": {"on", "address", "running", "error"}`。
  - `inbox-send`：`enqueue(kind="manual")` + `sender.send_now`，返回 `{ok, detail, name}`（和现在一样）；已经发过（`items` 里有）→ 200 `{"ok": true, "detail": "已经发过了", "name"}`。
  - 导出 JSON、`/api/messages`：改调 `self.source.query(...)`；查询历史（`POST /api/history`）改调 `self.source.query(display=True, ...)`，返回给页面的东西不变。
  - 删组：`backfill` 有进行中的任务就先 `cancel`。

- [ ] **Step 1: 写失败的测试**。断言：
  - 每个新接口的校验（未知组 / 任务 / 目的地 400；Origin / 令牌校验）。
  - `backfill-start` → 轮询到 `ready` → `confirm` → `done`（桩 `wechat-cli`）。
  - `/api/outbox` 有排队数；`outbox-retry` 把搁置的放回。
  - 拉取口：`settings-save` 开 → `/api/state.feed.running`，用 `destination-add pull` 拿到的令牌取得到批次；端口被占 → `feed.error` 有原因、控制台照常。
  - `inbox-send` 不重复发。
  - 测试里起的所有子进程用临时 `XDG_CONFIG_HOME`/`HOME`。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**
- [ ] **Step 4: 跑全部测试**：`test_sources`、`test_outbox`、`test_destinations`、`test_feed`、`test_sender`、`test_backfill`、`test_monitor`、`test_inbox`、`test_settings`、`test_console` → 全部 `FAILS: 0`

---

### Task 9: 页面

**Files:**
- Modify: `web/index.html`、`web/style.css`、`web/js/inbox.js`（组页头按钮、进度行、投递状态）、`web/js/group-editor.js`（「保存并提取历史」、发到哪儿后的排队数）、`web/js/destinations.js`（四种类型、状态、搁置列表）、`web/js/settings.js`（数据接口：拉取口、来源列表）；新建 `web/js/backfill.js`（对话框和轮询）并在 `wechat_cli_web.ASSETS` 和 `tests/test_console.py` 的资源循环里登记（这两行改动归本任务）
- Test: scratchpad 测试页（`check-inbox.cjs`、`check-settings.cjs` 扩展，或新建 `check-backfill.cjs`），mock 照 Task 8 的接口

**Interfaces:**
- Consumes：Task 8 的接口和字段名。

- [ ] **Step 1: 写页面检查**。
  - 组页头有「提取历史…」，「全部」里没有。
  - 对话框：最近 7 天 / 最近 30 天 / 全部 / 自选日期；点「开始扫描」→ 每个会话的条数和合计、前哨的预计分钟数 →「确认推送」→ 组页上一行进度可取消；完成后写 zip 存到哪。
  - 新建组「保存并提取历史」打开对话框且 `then_run: true`。
  - 组设置「发到哪儿」每个目的地后「排队 N · 失败 N」。
  - 设置 → 目的地：类型「Webhook（推）」「前哨链接网关（推）」「WeImporter（推）」「拉取口（拉）」各自的字段；拉取口建好弹一次性令牌；搁置批次有原因、「重试」「丢弃」。
  - 设置 → 数据接口：拉取口开关、地址、非 127.0.0.1 时的提示、可复制的 `curl -H "Authorization: Bearer <令牌>" "http://127.0.0.1:8766/v1/feed/next?after=0&limit=10"`；来源列表「本机微信 · 就绪」。
  - 收件箱投递栏：排队中 / 已发 / 已被取走 / 失败：原因。
  - 页面上所有日期时间按台北时间显示：收件箱的「今天 / 昨天 / 日期」分隔、视频号页的发布日期（`Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Taipei", …})`）；mock 里的浏览器时区设成 `America/Los_Angeles` 跑一遍，分隔照样按台北。
  - 所有来自服务端的字符串走 `textContent`，链接走 `webUrl()`。
- [ ] **Step 2: 跑页面检查确认失败**
- [ ] **Step 3: 实现**
- [ ] **Step 4: 跑页面检查**（浅色 1280、深色 1280、390、820 各跑一次，每次显式写 `--scheme`/`--width`，zsh 循环里 `"$a"` 不分词）→ 全过、`ERRORS: none`；`check-inbox.cjs`、`check-settings.cjs` 原有检查照样过；`node --check` 全部 JS；`tests/test_console.py` `FAILS: 0`

---

### Task 10: 文档和打包

**Files:**
- Create: `docs/protocol.md`
- Modify: `README.md`、`docs/message-json.md`、`scripts/build_bundle.sh`

- [ ] **Step 1**：`docs/protocol.md`
  - 写 spec 第 5 节的全部内容，当作两端共用的合约：
    - 信封、`batch_id` 公式（附一个能复算的例子）；
    - 推的状态码表、拉的两个接口、确认语义、链接批；
    - 第二期 WeImporter 要实现的 `POST /v1/records/batches` 和回执。
  - 写给两个仓库的人看：开头一段说清「发端 WeExporter / 收端 WeImporter」。
- [ ] **Step 2**：`README.md`
  - 标题和开头改成 WeExporter，一段说明收发两个仓库的分工（收端 WeImporter 只管接收发端发来的数据，专为前哨；发端就是本项目）。
  - 加「一键提取历史」「发件流：推和拉」「目的地类型」「时间和时区」四节，更新「目的地」「数据接口」两节。
  - 写明 webhook 正文格式变了（链到 `docs/protocol.md`）。
  - 菜单栏 app 中文名不变。
- [ ] **Step 3**：`docs/message-json.md` 的 webhook 一行改成「记录装在信封里，见 `docs/protocol.md`」；`time` 字段说明改成「台北时间（+08:00）；以 `timestamp` 为准」。
- [ ] **Step 4**：`scripts/build_bundle.sh` 的白名单加 `wechat_sources.py`、`wechat_outbox.py`、`wechat_sender.py`、`wechat_feed.py`、`wechat_backfill.py`、`docs/protocol.md`；`bash -n` 通过；不要真的跑打包（它写到仓库外）。

---

## 收尾（controller）

- 全部测试过后：告诉 Ray，装新版不需要重编 app（只改了 Python 和网页）——控制台要重启才用新代码：先停控制台再退 app 再开。
- 重启后核对：
  - `.local/outbox.db` 是 600；
  - 组补上了 `source_id`；
  - 拉取口默认关；
  - 等一条新消息看是否在收件箱显示「排队中 / 已发」（只看条数和状态，不打印内容）。
- 问 Ray 要不要提交；GitHub 仓库和本地文件夹改名（spec 1.1）另外问。
