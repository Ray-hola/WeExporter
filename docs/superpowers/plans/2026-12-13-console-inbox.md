# 控制台改版：以收件箱为中心 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 首页变成各监控组抓到的消息（收件箱），监控组是它的文件夹；补上刷新间隔、提醒、免打扰、存放位置、保留多久、开机启动。

**Architecture:** 新增两个后端单元：全局设置 `wechat_settings.Settings`（JSON 文件）和收件箱 `wechat_inbox.Inbox`（SQLite）。
监控引擎按组的间隔调度，把过了过滤的消息、投递结果、提醒事件写进收件箱；控制台给页面和菜单栏 app 各开接口。
页面拆成 ES 模块重排成四页；菜单栏 app 拉事件弹通知、显示未读数、按设置管开机启动。

**Tech Stack:** Python 3（标准库：sqlite3、json、threading、http.server），原生 HTML/CSS/ES 模块，Swift（AppKit、WebKit、UserNotifications、ServiceManagement）。

**Spec:** `docs/superpowers/specs/2026-12-13-console-inbox-design.md`

## Global Constraints

- 不加任何第三方依赖（Python 只用标准库；页面不引外部脚本）。
- `.local/` 下新文件（`settings.json`、`inbox.db`）权限 600，原子写（先写临时文件再 `os.replace`）；SQLite 文件建好后 `chmod 600`。
- 刷新间隔只能是 `10, 30, 60, 120, 300, 600, 1800` 秒；全局默认 30。保留多久只能是 `7, 30, 90, 365, 0` 天（0 = 一直留），默认 30。
- 设置默认值逐字照抄：`{"poll_sec": 30, "retention_days": 30, "archive_dir": "~/Downloads/微信消息", "channels_dir": "~/Downloads/视频号", "quiet": {"on": false, "from": "23:00", "to": "08:00"}, "badge": true, "notify_errors": true, "launch_at_login": false}`
- 监控线程每 5 秒醒一次（`TICK_SEC = 5`），到点的组才查。
- 页面文案中文；四页同一网格：左栏 300px、`--pad` 贴边行、表单标签列 7em、控件 36px（小按钮 30px）——沿用现有 `web/style.css` 的规则。
- 页面路由：`#inbox`（默认）、`#inbox/<组id>`、`#inbox/<组id>/settings`、`#inbox/msg/<消息id>`、`#history?chat=…&at=…`、`#channels`、`#settings/<栏目>`；栏目 id：`general`、`alerts`、`destinations`、`account`、`wechat`、`api`。
- 清理只删「组文件夹 / `YYYY-MM-DD.jsonl`」和「组文件夹 / `YYYY-MM-DD/`」，组文件夹只认现有监控组对应的；收藏的消息永不自动删。
- **不提交**：Ray 的规矩是他开口才 commit。每个任务结尾的检查点是「全部测试通过」，不是 commit。
- 测试沿用项目风格：脚本里用 `check(label, ok, got)`，跑 `.venv/bin/python tests/<file>.py`，最后一行 `FAILS: 0` 算过。新测试文件从 `tests/checks.py` 导入 `check`、`raises`、`tmpdir`、`write_json`、`summary`。

## Review Focus

1. **存放位置选了一个本来就有别的文件的文件夹**（比如直接选「下载」）：清理只动现有监控组的组文件夹里符合日期命名的东西，文件夹外同样是日期命名的文件也不碰。→ Task 3 测试 `清理：组文件夹外的日期文件不碰`
2. **把组的间隔从 30 分钟改成 10 秒**：下一次 5 秒醒来就按新间隔算（上次查的时间 + 新间隔），不用等完旧的 30 分钟。→ Task 3 测试 `间隔改短，下一轮就按新的算`
3. **免打扰跨午夜**（23:00–08:00）：23:30、07:59 在免打扰里，08:00、12:00 不在；起止相同或关着就不算免打扰。→ Task 1 测试 `免打扰跨午夜`
4. **菜单栏 app 关了很久再打开**：第一次拉事件只拿到当前游标、不补发积压的通知。→ Task 2 测试 `事件：没有游标时只给最新游标`、Task 9 首次拉取不弹
5. **删掉一个组**：只在这个组里、没收藏的消息从收件箱消失；也在别的组里的、收藏了的留着。→ Task 2 测试 `删组：只删孤儿且没收藏的`

---

### Task 1: 全局设置

**Files:**
- Create: `wechat_settings.py`
- Create: `tests/checks.py`（`check`、`raises(fn, exc, text)`、`tmpdir`、`write_json(obj) -> Path`、`summary()`（打印 `FAILS: n` 并按失败数退出），照 `tests/test_console.py` 开头那几个函数）
- Create: `tests/test_settings.py`
- Modify: `wechat_records.py`（`group_dir(group, root)` 改成显式传根目录）、`wechat_cli_web.py`（建 `Settings`；`GET /api/settings`；`POST settings-save`；`/api/state` 带 `settings`；Archive 根目录、视频号下载目录取自设置）、`wechat_yuanbao.py`（`Jobs.out_dir` 可改）
- Test: `tests/test_settings.py`，`tests/test_console.py`（改 `group_dir` 调用处）

**Interfaces:**
- Produces:
  - `wechat_settings.DEFAULTS: dict`、`POLL_CHOICES: tuple`、`RETENTION_CHOICES: tuple`
  - `class Settings(path: Path)`：`get() -> dict`（默认值合并后的完整设置）、`save(data: dict) -> dict`（整体校验，不合法抛 `ValueError`，消息点名哪一项）、`archive_dir() -> Path`、`channels_dir() -> Path`（展开 `~`）、`in_quiet(now: datetime) -> bool`
  - `wechat_records.group_dir(group: dict, root: Path) -> Path`
  - 接口：`GET /api/settings` → `Settings.get()`；`POST /api/settings-save` → 保存后的设置

- [ ] **Step 1: 写失败的测试** `tests/test_settings.py`

```python
s = Settings(tmpdir() / "settings.json")
check("没有文件时给默认值", s.get() == DEFAULTS)
saved = s.save({**DEFAULTS, "poll_sec": 60, "quiet": {"on": True, "from": "23:00", "to": "08:00"}})
check("保存后读回、权限 600", Settings(s.path).get()["poll_sec"] == 60 and oct(s.path.stat().st_mode & 0o777) == "0o600")
check("间隔不在可选里报错，点名刷新间隔", raises(lambda: s.save({**DEFAULTS, "poll_sec": 7}), ValueError, "刷新间隔"))
check("保留天数不在可选里报错", raises(lambda: s.save({**DEFAULTS, "retention_days": 14}), ValueError, "保留"))
check("免打扰时间格式不对报错", raises(lambda: s.save({**DEFAULTS, "quiet": {"on": True, "from": "25:00", "to": "08:00"}}), ValueError, "免打扰"))
check("存放位置要绝对路径或 ~ 开头", raises(lambda: s.save({**DEFAULTS, "archive_dir": "foo"}), ValueError, "存放位置"))
check("缺的项补默认值", Settings(write_json({"poll_sec": 10})).get() == {**DEFAULTS, "poll_sec": 10})
q = lambda hm: s.in_quiet(datetime(2026, 12, 13, *hm))
check("免打扰跨午夜", q((23, 30)) and q((7, 59)) and not q((8, 0)) and not q((12, 0)))
off = Settings(write_json({**DEFAULTS, "quiet": {"on": False, "from": "23:00", "to": "08:00"}}))
same = Settings(write_json({**DEFAULTS, "quiet": {"on": True, "from": "08:00", "to": "08:00"}}))
check("免打扰关着、起止相同都不算", not off.in_quiet(datetime(2026, 12, 13, 23, 30)) and not same.in_quiet(datetime(2026, 12, 13, 8, 0)))
```


- [ ] **Step 2: 跑测试确认失败** — Run: `.venv/bin/python tests/test_settings.py` → `ModuleNotFoundError: wechat_settings`

- [ ] **Step 3: 实现 `wechat_settings.py`**：`save` 先合并默认值再逐项校验，存放位置要能 `mkdir(parents=True, exist_ok=True)`（失败报「存放位置建不了：<路径>」）；`in_quiet`：`on` 为假或 `from == to` 返回假；`from < to` 判 `from <= 现在 < to`，否则（跨午夜）判 `现在 >= from or 现在 < to`。

- [ ] **Step 4: 控制台接上设置**：`App.settings = Settings(config_path.with_name("settings.json"))`；`archive_for` 用 `group_dir(g, settings.archive_dir())`；`Jobs` 用 `settings.channels_dir()`，`settings-save` 后更新 `channels.out_dir`；`archive-reveal`、`/api/state` 的 `archive_dir` 都取设置。在 `tests/test_console.py` 加：`settings-save` 经 handler 保存成功、不合法 400、`/api/state` 带 `settings`。

- [ ] **Step 5: 跑测试** — `.venv/bin/python tests/test_settings.py` 和 `.venv/bin/python tests/test_console.py` → 都是 `FAILS: 0`

- [ ] **Step 6: 检查点**：两个测试文件都过，不提交。

---

### Task 2: 收件箱存储

**Files:**
- Create: `wechat_inbox.py`
- Create: `tests/test_inbox.py`

**Interfaces:**
- Consumes: 记录格式见 `docs/message-json.md`（调用方传对外记录，`wechat_records.public(r, media_url=True)` 的结果）
- Produces: `class Inbox(path: Path)`：
  - `add(group_id: str, records: list[dict]) -> list[str]`：返回这次新进来的消息 id；已有的只补组
  - `get(msg_id: str) -> dict | None`：对外记录
  - `record_delivery(msg_ids: list[str], group_id: str, results: list[dict]) -> None`：`results` 是 `DestinationStore.deliver_to` 的返回（`id, name, ok, detail, time`）；同一条同一目的地只留最新
  - `list(group_id: str | None, view: str, before: int | None, limit: int) -> dict`：`{"items": [...], "has_more": bool}`；`view` ∈ `unread / all / starred`；`group_id=None` 是「全部」（去重）；按 `ts` 倒序、同 `ts` 按 `id` 倒序；`before` 取 `ts < before`；每项 = 记录 + `read`、`starred`、`groups`（组 id 列表）、`deliveries`（列表）
  - `mark_read(ids: list[str] | None = None, group_id: str | None = None, everything: bool = False) -> None`
  - `star(msg_id: str, on: bool) -> None`：消息不存在抛 `ValueError("消息不在收件箱里")`
  - `unread_counts() -> dict`：`{"all": n, "<组id>": n, ...}`
  - `add_event(kind: str, text: str, group_id: str = "", msg_id: str = "", quiet: bool = False) -> int`
  - `events_after(seq: int | None) -> dict`：`{"seq": 最新游标, "events": [{"seq","kind","group_id","msg_id","text","time","quiet"}]}`；`seq=None` 时 `events` 为空
  - `purge(retention_days: int, now: float) -> int`：删 `ts < now - 天数*86400` 且没收藏的消息（连同组关系、投递结果），`0` 天不删；事件只留 7 天
  - `forget_group(group_id: str) -> None`：删这个组的关系；不属于任何组、也没收藏的消息一起删

- [ ] **Step 1: 写失败的测试** `tests/test_inbox.py`

```python
box = Inbox(tmpdir() / "inbox.db")
R = lambda i, ts, **kw: {"id": f"g@chatroom:{i}", "timestamp": ts, "type": "text", "text": f"第{i}条", **kw}
check("新进来的才返回", box.add("g1", [R(1, 100), R(2, 200)]) == ["g@chatroom:1", "g@chatroom:2"] and box.add("g1", [R(2, 200)]) == [])
box.add("g2", [R(2, 200)])
items = box.list(None, "all", None, 50)["items"]
check("「全部」去重，标上两个组，新的在前", [x["id"] for x in items] == ["g@chatroom:2", "g@chatroom:1"] and items[0]["groups"] == ["g1", "g2"])
box.mark_read(ids=["g@chatroom:2"]); box.star("g@chatroom:1", True)
check("已读、收藏跟着消息走", box.list("g2", "unread", None, 50)["items"] == [] and box.list("g1", "starred", None, 50)["items"][0]["id"] == "g@chatroom:1")
check("未读数", box.unread_counts() == {"all": 1, "g1": 1, "g2": 0})
check("分页：before 取更早的", [x["id"] for x in box.list("g1", "all", 200, 50)["items"]] == ["g@chatroom:1"])
box.record_delivery(["g@chatroom:2"], "g1", [{"id": "d1", "name": "前哨", "ok": False, "detail": "连接失败", "time": "t1"}])
box.record_delivery(["g@chatroom:2"], "g1", [{"id": "d1", "name": "前哨", "ok": True, "detail": "已上传 1 条", "time": "t2"}])
dl = next(x for x in box.list("g1", "all", None, 50)["items"] if x["id"] == "g@chatroom:2")["deliveries"]
check("投递结果同一目的地只留最新", [(d["ok"], d["time"]) for d in dl] == [(True, "t2")])
check("事件：没有游标时只给最新游标", box.events_after(None)["events"] == [])
seq = box.events_after(None)["seq"]; box.add_event("message", "算力观察 · 赵六：H20", "g1", "g@chatroom:2", quiet=True)
check("事件：游标之后的才给，带 quiet", [(e["kind"], e["quiet"]) for e in box.events_after(seq)["events"]] == [("message", True)])
check("清理：过期的删、收藏的留、0 天不删", box.purge(0, 10**10) == 0 and box.purge(30, 100 + 31 * 86400) == 1 and box.get("g@chatroom:1"))
box.add("g3", [R(9, 900)]); box.add("g1", [R(8, 800)]); box.add("g3", [R(8, 800)])
box.forget_group("g3")
check("删组：只删孤儿且没收藏的", box.get("g@chatroom:9") is None and box.get("g@chatroom:8") is not None)
check("数据库文件权限 600", oct(box.path.stat().st_mode & 0o777) == "0o600")
```

- [ ] **Step 2: 跑测试确认失败** — `.venv/bin/python tests/test_inbox.py` → `ModuleNotFoundError: wechat_inbox`

- [ ] **Step 3: 实现 `wechat_inbox.py`**：表结构照 spec 6.2；每次操作新开连接（`sqlite3.connect(path, timeout=5)`，`PRAGMA journal_mode=WAL`），一把 `threading.Lock` 包写操作；建库后 `os.chmod(path, 0o600)`。

- [ ] **Step 4: 跑测试** → `FAILS: 0`

- [ ] **Step 5: 检查点**：`tests/test_inbox.py` 过。

---

### Task 3: 监控引擎接上收件箱、间隔、提醒、清理

**Files:**
- Modify: `wechat_monitor.py`
- Test: `tests/test_console.py`（monitor 那节）

**Interfaces:**
- Consumes: `Settings.get()`、`Settings.in_quiet`、`Settings.archive_dir`（Task 1）；`Inbox.add / record_delivery / add_event / purge / forget_group`（Task 2）；`wechat_records.group_dir(group, root)`、`public(record, media_url=True)`
- Produces:
  - `Monitor(cli_bin, destinations, state_path, archive_for=None, channels=None, inbox=None, settings=None)`
  - `Monitor.last_run: dict[str, float]`（组 id → 上次查的时间）
  - 组多两个字段：`poll_sec: int | None`（`None` = 跟随全局）、`notify: bool`（默认 `False`）；`save_group` 校验 `poll_sec` 在 `POLL_CHOICES` 或为 `None`；旧组读出来补这两个默认值
  - `TICK_SEC = 5`；`Monitor._tick(now: float | None = None)`；`Monitor.due(group: dict, now: float) -> bool`
  - `Monitor.cleanup(now: float) -> None`；后台线程启动时跑一次，之后每 24 小时一次
  - `status()` 里每个组多 `poll_sec_effective`（实际间隔秒数）

- [ ] **Step 1: 写失败的测试**（加在 monitor 节）

```python
# 设置用临时文件，全局间隔 30 秒；g 是已有的组（poll_sec 为 None）
check("没查过的组到点", m.due(g, 1000))
m.last_run[g["id"]] = 1000
check("全局 30 秒：20 秒时不查、30 秒时查", not m.due(g, 1020) and m.due(g, 1030))
g = m.save_group({**g, "poll_sec": 1800}); m.last_run[g["id"]] = 1000
g = m.save_group({**g, "poll_sec": 10})
check("间隔改短，下一轮就按新的算", m.due(g, 1010))
check("间隔不在可选里报错", raises(lambda: m.save_group({**g, "poll_sec": 7}), ValueError, "间隔"))
# 用 stub 喂 5 条新消息：g2 只要链接、开了提醒；其中 1 条带链接
check("收件箱只进过了过滤的", [x["id"] for x in inbox.list(g2["id"], "all", None, 50)["items"]] == ["a@chatroom:50"])
# 同一轮 5 条都过了过滤、开了提醒的组：事件 3 条逐条 + 1 条汇总
check("提醒事件封顶 3 条加汇总", [e["text"].startswith("另有 2 条") for e in five_events] == [False, False, False, True])
check("免打扰时事件标 quiet", all(e["quiet"] for e in quiet_events))
# 把 inbox.path 换成一个目录（写不进去），再喂一条新消息
check("收件箱写不进去，转发照常", rec.calls[-1][1] == ["收件箱坏了也要发"] and any(a["kind"] == "error" for a in m.activity))
# 清理
root = tmpdir(); gd = root / "情报"; (gd / "2026-10-01").mkdir(parents=True); (gd / "2026-10-01.jsonl").write_text("x")
(gd / "2026-12-12.jsonl").write_text("x"); (gd / "笔记.txt").write_text("x"); (root / "2026-10-01.jsonl").write_text("x")
m.cleanup(datetime(2026, 12, 13).timestamp())  # 保留 30 天
check("清理：过期的日期文件和文件夹删掉", not (gd / "2026-10-01.jsonl").exists() and not (gd / "2026-10-01").exists() and (gd / "2026-12-12.jsonl").exists())
check("清理：组文件夹外的日期文件不碰", (gd / "笔记.txt").exists() and (root / "2026-10-01.jsonl").exists())
check("删组时收件箱一起忘掉这个组", forgot == [g2["id"]])  # 用一个记录 forget_group 调用的假 inbox
```

- [ ] **Step 2: 跑测试确认失败** — `.venv/bin/python tests/test_console.py` → 上面这些 FAIL

- [ ] **Step 3: 实现**：`_tick` 只查 `due` 的组，查完记 `last_run[组id] = now`；`due` = 没查过，或 `now - last_run >= (组 poll_sec 或 全局 poll_sec)`。`_drain` 里过滤后：`inbox.add(组id, [public(r, media_url=True) …])`；`notify` 开时按新 id 记事件（正文「会话 · 发送者：正文前 60 字」，最多 3 条，其余合成「另有 N 条新消息」），`quiet = settings.in_quiet(now)`；投递后 `record_delivery`；有失败记一条 `error` 事件。收件箱的 `sqlite3.Error / OSError` 只记活动和日志，不打断转发、存 JSON。线程里 `PipelineError` 也记 `error` 事件，同样的字 10 分钟内只记一次。`delete_group` 调 `inbox.forget_group`。`cleanup` 照 Global Constraints 的命名规则删，任何 `OSError` 跳过这次。

- [ ] **Step 4: 跑测试** → `FAILS: 0`

- [ ] **Step 5: 检查点**：`tests/test_console.py`、`tests/test_inbox.py`、`tests/test_settings.py` 全过。

---

### Task 4: 控制台接口

**Files:**
- Modify: `wechat_cli_web.py`、`wechat_pipeline.py`（`query_args` 支持 `at`）
- Test: `tests/test_console.py`（HTTP 节）

**Interfaces:**
- Consumes: Task 1–3 的全部
- Produces（页面和 app 用）：
  - `GET /api/inbox?group=<id|空>&view=unread|all|starred&before=<ts>&limit=<1–200，默认 50>` → `{"items", "has_more", "unread"}`；每项多 `channels_state`：`已下载 / 下载中 / 排队 / 失败 / 要登录 / ""`（按记录里 `kind: "channels"` 的分享链接短码对 `Jobs.status()` 和 `downloads()`）
  - `POST /api/inbox-read {ids?: [...], group?: "<id>" | "all"}` → `{"unread": {...}}`
  - `POST /api/inbox-star {id, on}` → `{"ok": true}`
  - `POST /api/inbox-send {id, dest}` → 投递结果（`ok, detail, name`）；结果也记进这条的投递，组 id 记 `"manual"`
  - `GET /api/events?after=<seq>` → `Inbox.events_after`（不带 `after` 时只给最新游标）
  - `/api/state` 多 `unread`（`unread_counts()["all"]`）
  - `POST /api/history` 多一个可选 `at`（Unix 秒）：用 `--end-time "%Y-%m-%d %H:%M:%S"` 取到这一秒为止的一页，返回多 `focus`（这一秒那条的行号，前端高亮）
  - `pipeline.query_args(start, end, msg_type, at=None) -> list`

- [ ] **Step 1: 写失败的测试**：`/api/inbox` 默认未读、`view` 不对 400、`limit=0` 400、别的 Host 403；`inbox-read` 按组标读后未读数变；`inbox-star` 不存在的 id 400；`inbox-send` 走假的目的地、成功和失败两种结果都记进投递、失败时返回 `ok: false` 和原因；`/api/events` 不带 after 时 `events == []`；`/api/state` 带 `unread`；`history` 带 `at` 时 argv 里有 `"--end-time", "2026-12-01 09:10:00"`、返回 `focus`。

- [ ] **Step 2: 跑测试确认失败**

- [ ] **Step 3: 实现**：`App.inbox = Inbox(config_path.with_name("inbox.db"))`，传给 `Monitor`；新 POST 动作加进 `POST_ACTIONS`；GET 和现有 `/api/messages` 一样只认本机 Host。

- [ ] **Step 4: 跑测试** → `FAILS: 0`

- [ ] **Step 5: 检查点**：三个测试文件全过。

---

### Task 5: 页面拆成模块（行为不变）

**Files:**
- Create: `web/js/core.js`（`byId, el, toast, api, changed, painted, poll 注册、setupFlags`）、`web/js/history.js`、`web/js/channels.js`、`web/js/destinations.js`（目的地列表 + 添加对话框 + secret 对话框）、`web/js/sessions.js`（会话列表加载 + 选会话对话框）
- Modify: `web/app.js`（只剩入口：导入各模块、路由、启动轮询）、`wechat_cli_web.py`（`ASSETS` 加 `/js/<名字>.js`，`text/javascript`）
- Test: 测试页（scratchpad `ui/`：把 `web/` 复制进去、用 `python -m http.server` 起、`mock.js` 先于 `app.js` 加载）

**Interfaces:**
- Produces: `core.js` 导出 `byId, el, toast, api, changed, painted, state`（`state.view`、`state.connected`、`state.sessions`），`onRender(fn)` 注册重绘函数，`startPolling()`；其余模块各导出 `init()` 和需要的 `render…()`。

- [ ] **Step 1**：按现有 `web/app.js` 的段落切开，不改行为；`ASSETS` 加文件；`tests/test_console.py` 的静态资源测试循环加上 `/js/core.js` 等。
- [ ] **Step 2**：`node --check` 每个文件；`.venv/bin/python tests/test_console.py` → `FAILS: 0`
- [ ] **Step 3**：测试页四页截图和改前一致、控制台无报错（Playwright 脚本输出 `ERRORS: none`）
- [ ] **Step 4: 检查点**

---

### Task 6: 收件箱页 + 组设置（就地编辑）

**Files:**
- Create: `web/js/inbox.js`、`web/js/group-editor.js`（从现在的组编辑代码搬过来，加「多久查一次」「提醒」两项）
- Modify: `web/index.html`（第 3、4 节的结构；顶栏四页：收件箱、查询历史、视频号、设置）、`web/style.css`（消息行、未读点、投递结果、视图切换、发到…对话框）、`web/app.js`（路由 `#inbox…`）
- Test: 测试页 + `mock.js`（加 `/api/inbox`、`inbox-read`、`inbox-star`、`inbox-send`）

**Interfaces:**
- Consumes: Task 4 的接口；`core.js`、`sessions.js`、`destinations.js`
- Produces: `group-editor.js` 导出 `openEditor(groupId | "new")`、`closeEditor()`；`inbox.js` 导出 `renderInbox()`

- [ ] **Step 1: 写页面检查脚本**（测试页 Playwright，先跑一遍看它失败）：顶栏状态出错时变红写原因、点它跳到对应的组或设置栏目；默认落在 `#inbox`、左栏「全部」+ 各组带未读数；「全部标为已读」后未读数归零；没有分享链接的视频号卡片写「卡片没有分享链接，下载不了」、有链接的显示 `channels_state`；元宝回复显示总结、可展开；点组只显示这个组；未读 / 全部 / 收藏切换；点一条变已读、未读数减一；收藏后在「收藏」里；「发到…」选目的地后显示结果；「看上下文」跳到 `#history?chat=…&at=…` 并高亮那条；「组设置」换成编辑页、「返回消息」回来；新建组按钮是「保存并开始」、保存后回到这个组的消息且在监控；改了没保存离开会问；同一人连着发的合成一块。
- [ ] **Step 2: 实现** `inbox.js`、`group-editor.js`、HTML、CSS。「多久查一次」下拉：跟随全局（显示当前全局值）+ `POLL_CHOICES`；「提醒」开关。
- [ ] **Step 3: 跑页面检查** → 全部符合、`ERRORS: none`；浅色、深色、390 宽截图，对照第 2 节网格规则看对齐。
- [ ] **Step 4: 检查点**：三个测试文件仍全过。

---

### Task 7: 设置页

**Files:**
- Create: `web/js/settings.js`
- Modify: `web/index.html`（设置页左栏栏目、右栏内容，照 spec 第 5 节）、`web/style.css`、`web/js/channels.js`（元宝登录挪走）
- Test: 测试页 + `mock.js`（加 `/api/settings`、`settings-save`）

**Interfaces:**
- Consumes: `GET /api/settings`、`POST settings-save`、`archive-reveal`、目的地和元宝相关接口；app 通道 `window.webkit.messageHandlers.wechatMonitor`：发 `{action: "pick-folder", key: "archive_dir" | "channels_dir"}`，收 `window` 事件 `folder-picked`（`detail: {key, path}`）
- Produces: `settings.js` 导出 `renderSettings(section)`

- [ ] **Step 1: 写页面检查**：`#settings/general` 默认；改刷新间隔保存后读回；保留多久选项照 Global Constraints；免打扰开关和起止；存放位置在没有 app 通道时是输入框、有通道时是「更改…」按钮；开机自动启动开关存进设置；提醒栏里各组开关和组设置里的「提醒」是同一个值；目的地、账号（元宝登录、手动 Cookie）、微信数据、数据接口各栏内容都在；不合法时提示点名哪项。
- [ ] **Step 2: 实现**。存放位置改了的提示：「只影响以后的新文件，已有的不搬」。
- [ ] **Step 3: 跑页面检查** → 通过、`ERRORS: none`，三种外观截图。
- [ ] **Step 4: 检查点**

---

### Task 8: 视频号页显示元宝总结

**Files:**
- Modify: `wechat_inbox.py`（`yuanbao_answers(limit: int = 500) -> list[dict]`：带 `yuanbao` 字段的记录，新的在前）、`wechat_cli_web.py`（`/api/channels` 每个下载项多 `summary`）、`web/js/channels.js`
- Test: `tests/test_inbox.py`、`tests/test_console.py`

**Interfaces:**
- Produces: `/api/channels` 的 `items[i].summary: str`（没有为空串）

- [ ] **Step 1: 写失败的测试**：收件箱里有一条 `yuanbao.channels[0] = {author: "作者乙", description: "讲推理芯片…"}`、`yuanbao.answer = "要点…"` 的记录，下载记录 `author == "作者乙"` 且文案前 20 个字相同 → `summary == "要点…"`；作者不同 → 空串。
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**：按作者全等 + 文案去空白后前 20 个字相等配对，取最新的一条。页面在视频下面显示总结（可展开）。
- [ ] **Step 4: 跑测试** → `FAILS: 0`；测试页截图。
- [ ] **Step 5: 检查点**

---

### Task 9: 菜单栏 app

**Files:**
- Modify: `app/WechatMonitor.swift`
- Test: `app/build.sh` 编译安装；`~/Library/Logs/微信监控转发.log`

**Interfaces:**
- Consumes: `/api/state`（`unread`、`settings.badge`、`settings.notify_errors`、`settings.launch_at_login`）、`/api/events?after=`、`POST settings-save`（菜单里改开机启动时写回）
- Produces: 通道动作 `pick-folder`；通知点开打开窗口到 `#inbox/msg/<id>`

- [ ] **Step 1**：状态解析加 `unread`、`badge`、`notifyErrors`、`launchAtLogin`；菜单栏按钮标题在 `badge` 开且 `unread > 0` 时显示数字。
- [ ] **Step 2**：轮询时拉 `/api/events`：第一次不带 `after`，只记游标不弹；之后 `message` 事件弹通知（标题组名、正文事件文字），`error` 事件在 `notifyErrors` 开时弹，`quiet` 的不弹；同一轮超过 3 条合成一条。第一次需要时 `UNUserNotificationCenter.requestAuthorization`。点通知打开窗口并 `location.hash = "#inbox/msg/<id>"`。日志写「事件游标 N」「弹通知 N 条」。
- [ ] **Step 3**：开机自动启动跟 `settings.launch_at_login` 对齐（不一致时调 SMAppService 注册 / 注销，失败写日志）；菜单里的开关改成发 `settings-save`。
- [ ] **Step 4**：`pick-folder` → `NSOpenPanel`（只选文件夹、可新建）→ `window.dispatchEvent(new CustomEvent('folder-picked', {detail: {key, path}}))`。
- [ ] **Step 5**：`app/build.sh` 编译安装；日志里看到「事件游标」；告诉 Ray 要重新给完全磁盘访问权限、第一次通知要点允许。
- [ ] **Step 6: 检查点**：编译过，app 起来后日志正常。

---

### Task 10: 文档、迁移和真机检查

**Files:**
- Modify: `README.md`（第 2–5 节对应的说明）、`docs/message-json.md`（收件箱不进 JSON 的说明一句）
- Test: 全部测试文件、测试页、真实控制台

- [ ] **Step 1**：更新 README：四页说明、刷新间隔默认 30 秒（原来 5 秒）、提醒和免打扰、保留多久和清理规则、存放位置、开机启动、app 重编后要重新给权限。
- [ ] **Step 2**：跑 `tests/test_settings.py`、`tests/test_inbox.py`、`tests/test_console.py` → 都是 `FAILS: 0`
- [ ] **Step 3**：重启真实控制台（先停控制台再退 app 再开）；确认 `.local/monitor-state.json` 的组补上了 `poll_sec: null, notify: false`，`.local/settings.json` 是默认值，`inbox.db` 权限 600，日志「监控中」；等一条新消息进收件箱（只看条数，不打印内容）。
- [ ] **Step 4: 检查点**：把结果、没验证到的（窗口样子、通知要 Ray 看）告诉 Ray，问要不要提交。
