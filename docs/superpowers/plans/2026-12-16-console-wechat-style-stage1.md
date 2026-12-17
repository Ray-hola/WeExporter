# 控制台向微信看齐（第一阶段）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 控制台换成微信式的外壳和样式：新左侧栏（记录 / 联系人 / 监控 / 视频号，下面目的地 / 设置）、按会话列出的「记录」页、独立的「监控」页，旧地址全部跳转。

**Architecture:** 后端只在收件箱上加三样：按会话筛、会话汇总、标回未读。前端把 `inbox.js` 拆成「记录」页（列表和数据）与消息流渲染两块，加上三个不碰 DOM、能用 node 单测的小模块（地址改写、时间分隔、看到即已读）；监控组的编辑表单整块搬进新的「监控」页；颜色字号收成 `style.css` 里的一套变量。页面用 Playwright 驱动的测试页检查（假域名、假接口、冻结时间），不起 HTTP 服务。

**Tech Stack:** Python 3.15（项目 `.venv`）、自带 `checks` 测试框架；原生 ES 模块、CSS 变量；node 22（`node --test`）；`playwright-core` 驱动本机 Chrome（`channel: "chrome"`）。

**Spec:** `docs/superpowers/specs/2026-12-16-console-wechat-style-stage1-design.md`

## Global Constraints

- 在独立 worktree 里做，基线 `318ffa3`；把主工作副本的 `.venv` 软链进 worktree。Ray 正在跑的 app 读的是主工作副本的 `web/`，不能让它看到做了一半的界面。
- **不提交**，全部做完、Ray 说了才提交；提交身份 `ray <ruixupeng@gmail.com>`，不加 Claude 署名。
- **绝不运行** `app/build.sh`、`scripts/build_release.sh`，不动 `app/` 里的 Swift。
- 测试只用临时 HOME / XDG_CONFIG_HOME，不碰真的 `.local/`、`~/.config`、`~/.wechat-cli`；不重启、不连 Ray 在 8765 上的控制台。
- 颜色、字号只写在 `style.css` 的 `:root` 变量块（浅色、深色各一）里，别处引用变量；取值照 spec 第 4 节的表。
- 用户可见文字是中文；给人看的时间一律台北时间（`core.js` 的 `taipei()`）。
- 旧地址照 spec 8.1 全部能用；菜单栏 app 发来的 `#inbox`、`#inbox/msg/<id>`、`#inbox/<组>` 不用重编 app 就能到对的地方。
- 后端只加 spec 8.2 列的东西；监控、发送、存储逻辑不动；`/api/inbox` 原有参数和 `view=unread` 都保留（旧前端还在用）。
- `tests/ui/` 只用于开发，不进发行包（`build_bundle.sh` 白名单本来就不带 `tests/`），`node_modules/`、`shots/` 不进 git。

## Review Focus

1. 通知点进来的 `#inbox/msg/<id>`，那条消息不在第一页（更早）或已被清理：要一页页往前读到它再滚过去；读到底都没有就说「这条消息已经清理了」，不能停在空白 → Task 5 的「较早消息」「已清理消息」两条页面检查。
2. 看到即已读遇上轮询重绘（Keyed DOM 复用同一个 `<li>`）、快速滚过、窗口在后台：同一条只报一次，滚过不到 1 秒的不算，后台不标 → Task 7 的单测。
3. 组设置改了没保存时点了通知或旧地址（`#inbox/<组>/settings`）：先问「不保存就离开吗」，取消就留在原处 → Task 8 的页面检查。
4. 会话名空的、很长的、会话所属的组都删了但收件箱里还有它的消息：列表照样显示（名字退到会话 id，长名省略号），组筛选里不出现在任何组下 → Task 1 的单测和 Task 5 的页面检查。
5. 深色 + 窄窗口（390px）同时：列表和内容只显示一个、内容顶栏有「返回」、顶栏不溢出 → Task 3、Task 9 的四种模式截图检查。

---

### Task 1: 后端：按会话筛、会话汇总、标回未读、按会话标已读

**Files:**
- Modify: `wechat_inbox.py`（`SCHEMA` 加索引；`list`、`mark_read` 加参数；新增 `chats`、`mark_unread`）
- Modify: `weexporter_web.py`（`inbox_page` 传 `chat`；`do_GET` 加 `/api/inbox-chats`；`POST_ACTIONS` 加 `inbox-unread`；`inbox_read` 收 `chat`）
- Test: `tests/test_inbox.py`、`tests/test_console.py`

**Interfaces:**
- Produces:
  - `Inbox.list(group_id, view, before, limit, chat_id=None) -> {"items", "has_more"}`：`chat_id` 不为 None 时加 `m.chat_id = ?`。
  - `Inbox.chats(group_id=None, unread_only=False) -> list[dict]`：每个 `{"id": chat_id, "name": str, "kind": str, "groups": [组 id…], "timestamp": int, "unread": int, "last": <同 list 的 item>}`，按 `timestamp` 倒序；`name`、`kind` 取最新一条记录的 `chat.name`、`chat.kind`（名字空就用 chat_id）；`group_id` 只留有消息在这个组的会话；`unread_only` 只留 `unread > 0` 的。
  - `Inbox.mark_read(ids=None, group_id=None, everything=False, chat_id=None)`：`chat_id` 标这个会话全部。
  - `Inbox.mark_unread(ids: list) -> None`。
  - `GET /api/inbox?chat=…`；`GET /api/inbox-chats?group=&unread=1` → `{"chats": [...], "unread": <同 /api/inbox>}`；`POST /api/inbox-unread {"ids": [...]}` → `{"unread": ...}`；`POST /api/inbox-read` 多收 `{"chat": "<会话 id>"}`。
  - 索引：`CREATE INDEX IF NOT EXISTS messages_chat_ts ON messages (chat_id, ts DESC, id DESC)`。

- [ ] **Step 1: 写测试（先红）**
  `tests/test_inbox.py` 末尾加一节（用已有的 `R` 造记录，记录带 `chat: {"id", "name", "kind"}`、`sender: {"name"}`）：
  - `check("按会话筛", [x["id"] for x in box.list(None, "all", None, 50, chat_id="a@chatroom")["items"]] == [a 会话的 id，新的在前])`
  - `check("会话汇总：新的在前，带未读数、所属组、最新一条", [(c["id"], c["unread"], c["groups"]) for c in box.chats()] == [...] and box.chats()[0]["last"]["id"] == <最新一条>)`
  - `check("会话汇总：按组筛", {c["id"] for c in box.chats("g2")} == {只在 g2 有消息的会话})`
  - `check("会话汇总：只看有未读", all(c["unread"] > 0 for c in box.chats(unread_only=True)))`
  - `check("会话汇总：名字空就用会话 id", next(c for c in box.chats() if c["id"] == "x@chatroom")["name"] == "x@chatroom")`
  - `check("组删了消息还在：全部里照样列出、按组筛不出现", ...)`：`y@chatroom` 的一条消息只进组 `gone`、收藏它，再 `box.forget_group("gone")`（删组只留收藏的消息）；断言 `"y@chatroom" in {c["id"] for c in box.chats()}`、它的 `groups == []`、`"y@chatroom" not in {c["id"] for c in box.chats("gone")}`
  - `check("标回未读", (box.mark_unread([id]), next(...)["read"])[1] is False)`
  - `check("按会话标已读", (box.mark_read(chat_id="a@chatroom"), all(x["read"] for x in box.list(None, "all", None, 50, chat_id="a@chatroom")["items"]))[1])`
  - `check("会话索引在", "messages_chat_ts" in {r[0] for r in sqlite3.connect(box_path).execute("SELECT name FROM sqlite_master WHERE type='index'")})`
  `tests/test_console.py` 在现有 `/api/inbox` 那几条后面加：`/api/inbox?chat=`、`/api/inbox-chats`（不带参数、`?group=`、`?unread=1`、带未知参数照常）、`POST /api/inbox-unread`（`ids` 不是列表 → 400）、`POST /api/inbox-read {"chat": …}`，各一条 `check`，断言状态码和返回里的 id 集合 / 未读数。
- [ ] **Step 2: 跑测试，确认失败**
  Run: `.venv/bin/python -u tests/test_inbox.py | grep -E '^FAIL |^FAILS'`
  Expected: 第一条新检查就抛 `TypeError: … unexpected keyword argument 'chat_id'`（缺参数，这就是红）；`test_console.py` 的新检查是 404 / 400
- [ ] **Step 3: 实现** 按 Interfaces 写。`chats` 用一条 `GROUP BY chat_id` 的查询拿 `MAX(ts)`、`SUM(read = 0)`，再按需取每个会话最新一条走 `_items` 组装 `last`；`inbox_read` 的校验和 `ids`、`group` 同一种写法（`chat` 不是字符串 → `ValueError("会话不对。")`）。
- [ ] **Step 4: 跑测试，确认通过**
  Run: `.venv/bin/python -u tests/test_inbox.py | tail -1`；`cd tests && O=$(mktemp) && ../.venv/bin/python -u test_console.py > "$O" 2>&1; grep -cE '^FAIL ' "$O"; tail -1 "$O"`
  Expected: `FAILS: 0`；`0`、`FAILS: 0`
- [ ] **Step 5: 检查点**（不提交）`git diff --stat` 只有这四个文件

---

### Task 2: 页面测试架 `tests/ui/`

**Files:**
- Create: `tests/ui/package.json`（依赖 `"playwright-core": "1.62.1"`）、`tests/ui/.gitignore`（`node_modules/`、`shots/`）
- Create: `tests/ui/mock.js`（假接口）、`tests/ui/check.cjs`（页面检查入口）、`tests/ui/unit/`（node 单测目录，Task 4、6、7 往里放）
- Create: `tests/ui/README.md`（三行：怎么装、怎么跑、四种模式）

**Interfaces:**
- Produces:
  - `node tests/ui/check.cjs [--scheme light|dark] [--width 1280|390] [--only <页名,…>]`：打印每项 `PASS …` / `FAIL …`，最后两行 `CHECKS: x/y`、`ERRORS: none`（或页面报错、控制台报错列表）；任何 FAIL 或错误退出码 1。截图存 `tests/ui/shots/<scheme>-<width>/<名字>.png`。
  - 页面检查按页分模块注册：`check.cjs` 里 `const PAGES = {nav, records, monitor, destinations, settings, contacts}`，每个是 `async (page, t) => {}`，`t(label, ok, got)` 记一条；后面的任务往对应的函数里加检查。
  - 测试页：`playwright-core`（`require(process.env.PLAYWRIGHT_CORE || "playwright-core")`）用 `chromium.launch({channel: "chrome"})`；假域名 `http://harness.test/` 的请求用 `context.route` 从仓库 `web/` 读文件，`/api/*` 交给 `mock.js`；`mock.js` 用 `addInitScript` 注入，改写 `window.fetch` 只接 `/api/` 开头的；时钟冻结在 `2026-12-16T10:00:00+08:00`，时区 `Asia/Taipei`，`colorScheme` 照 `--scheme`。
  - `mock.js` 的假数据（一处定义，所有页共用）：3 个组（一个监控中、一个监控中带单独刷新间隔、一个已暂停）；6 个会话：两个群、一个人、文件传输助手、一个名字为空的、一个所属组已删的；消息覆盖 text、link（有标题、摘要、缩略图、来源，`url` 是 `mp.weixin.qq.com` 长链接）、image、video（有时长）、file、voice、channels、channels_live、miniprogram、note、quote 和一条自己发的（`sender.name === "我"`）；一条投递失败、一条已收藏；一条比第一页更早的消息（给 Review Focus 1）；目的地：webhook（最近成功）、WeImporter（最近失败）、拉取口（`last: null`）。接口返回的 JSON 形状照 `weexporter_web.py` 里对应处理函数的返回值（`/api/state`、`/api/sessions`、`/api/inbox`、`/api/inbox-chats`、`/api/settings`、`/api/outbox`、`/api/media` 和所有 POST 动作）；POST 记进 `window.__calls`（`{path, body}` 数组）供检查断言。

- [ ] **Step 1: 装依赖** Run: `npm install --prefix tests/ui` Expected: `added … packages`；装不上（没网）就设 `PLAYWRIGHT_CORE=/Users/ray/Desktop/Tools/HolaSwitch/node_modules/playwright-core`（版本 1.62.1）。
- [ ] **Step 2: 写 `mock.js` 和 `check.cjs`，先只放一条冒烟检查** `nav`：页面打开、`#console` 不是 hidden、`ERRORS: none`。
- [ ] **Step 3: 跑四种模式** Run: `for s in light dark; do for w in 1280 390; do node tests/ui/check.cjs --scheme $s --width $w; done; done`
  Expected: 每次都是 `CHECKS: 1/1`、`ERRORS: none`（这时测的还是改版前的页面，用来证明测试架本身能用）
- [ ] **Step 4: 检查点**（不提交）`git status --short` 只多了 `tests/ui/` 下的源文件（没有 `node_modules`、`shots`）

---

### Task 3: 公共样式变量

**Files:**
- Modify: `web/style.css`
- Test: `tests/test_console.py`（一条样式守卫）、`tests/ui/check.cjs`（`nav` 里加计算样式检查）

**Interfaces:**
- Produces（后面任务的 CSS 只用这些名字）：`--wx-accent`、`--wx-accent-hover`、`--wx-red`、`--wx-rail-bg`、`--wx-list-bg`、`--wx-pane-bg`、`--wx-card-bg`、`--wx-bubble-self`、`--wx-text`、`--wx-text-2`、`--wx-text-3`、`--wx-line`；尺寸 `--wx-rail-w: 54px`、`--wx-list-w: 250px`、`--wx-row-h: 64px`、`--wx-avatar: 36px`、`--wx-radius: 6px`、`--wx-head-h: 52px`；字号 `--wx-fs-title: 14px`、`--wx-fs-body: 13px`、`--wx-fs-2: 12px`、`--wx-fs-3: 11px`；窄窗口断点 760px。取值照 spec 第 4 节的表，深色写在 `@media (prefers-color-scheme: dark) { :root { … } }`。

- [ ] **Step 1: 写测试（先红）**
  - `tests/test_console.py` 加：去掉两个 `:root { … }` 变量块后，`style.css` 里不再出现 `#` 十六进制颜色和 `rgb(`/`rgba(` 字面量：`check("style.css 的颜色都走变量", not leftovers, leftovers[:5])`（`leftovers` 是匹配到的行）。
  - `check.cjs` 的 `nav` 加：左侧栏宽 `54px`；`#views` 里选中项的图标颜色等于 `--wx-accent` 的计算值；`body` 背景浅色是 `rgb(245, 245, 245)`、深色是 `rgb(28, 28, 28)`；所有字号只有 11/12/13/14px 和标题用的几档（列一个白名单，取 spec 第 4 节的字号加上现有大标题的一档）。
- [ ] **Step 2: 跑，确认失败** Run: `.venv/bin/python -u tests/test_console.py 2>&1 | grep '颜色都走变量'`；`node tests/ui/check.cjs --only nav` Expected: 这几条 FAIL
- [ ] **Step 3: 实现** 先写两个 `:root` 块，再把全文件的颜色、字号、这几处尺寸换成变量；现有组件（列表行、选中态、未读胶囊、开关、分组表单、气泡、卡片）按 spec 第 4 节调；窄窗口规则写在 `@media (max-width: 759px)`：列表和内容二选一，由容器上的 `data-pane="list|detail"` 决定，内容顶栏出 `.wx-back`。
- [ ] **Step 4: 跑，确认通过** Run: 同 Step 2，加四种模式的 `node tests/ui/check.cjs --only nav` Expected: 全 PASS，`ERRORS: none`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 4: 左侧栏、新地址、目的地页

**Files:**
- Create: `web/js/routes.js`、`tests/ui/unit/routes.test.mjs`
- Modify: `web/index.html`（左侧栏六个图标位；`#inbox-view` 改名 `#records-view`，`#history-view` 改名 `#contacts-view`；新加空的 `#monitor-view`（Task 8 填）、`#destinations-view`；`#set-destinations` 整块和 `#set-api` 里拉取口那几行（`s-feed-*`、`feed-state`、`feed-curl`、`feed-copy`）搬进 `#destinations-view`，元素 id 不变；设置导航去掉「目的地」）
- Modify: `web/app.js`（`PAGES`、`route()`、`renderRun()`）、`web/js/settings.js`（`SECTIONS` 去掉 `destinations`；导出 `loadFeedSettings()`）、`web/js/history.js` 等引用旧视图 id 的地方、`weexporter_web.py` 的 `ASSETS`
- Test: `tests/ui/check.cjs`（`nav`、`destinations`、`settings`）

**Interfaces:**
- Produces:
  - `routes.js`：`export function canonical(hash: string): string | null`，旧地址返回新地址，已经是新地址返回 `null`。表（`?` 后面的查询串原样带过去）：`""`、`"#"`、不认识的 → `"#records"`；`#inbox` → `#records`；`#inbox/msg/<id>` → `#records/msg/<id>`；`#inbox/<g>`、`#inbox/<g>/settings` → `#monitor/<g>`；`#history…` → `#contacts…`；`#settings/destinations` → `#destinations`；`#records…`、`#contacts…`、`#monitor…`、`#channels`、`#destinations`、`#settings/…`、`#setup` → `null`。
  - `app.js`：`PAGES = ["records", "contacts", "monitor", "channels", "destinations", "settings"]`；`route()` 先 `const to = canonical(location.hash); if (to) return location.replace(to);`；导航 id `nav-records`、`nav-contacts`、`nav-monitor`、`nav-channels`、`nav-destinations`、`nav-settings`；「记录」角标沿用 `#rail-unread`；目的地红点 `#rail-dest-dot`，亮的条件 `state.view.outbox_error || (state.view.destinations ?? []).some((d) => d.last?.ok === false)`。
  - `settings.js`：`export function loadFeedSettings()`（就是 `loadSettings(true)`），`route()` 进 `destinations` 页时调。
  - 图标位：只有图标、`title` 和 `aria-label` 是名字（记录、联系人、监控、视频号、目的地、设置）；每个图标一对 `wx-svg-outline` / `wx-svg-solid`（同现有写法），选中显示实心。

- [ ] **Step 1: 写测试（先红）**
  - `routes.test.mjs`：上面表里每一行一条 `assert.equal(canonical(旧), 新)`，再加 `canonical("#records/msg/a%40b:1") === null`、`canonical("#history?chat=x&at=5") === "#contacts?chat=x&at=5"`。
  - `check.cjs`：`nav` 里六个图标位按顺序、名字对；旧地址五条（`#inbox`、`#inbox/msg/<id>`、`#inbox/g1`、`#history`、`#settings/destinations`）打开后 `location.hash` 是新地址、对应视图显示；目的地红点在假数据里亮，把 WeImporter 的 `last.ok` 改成 true 后不亮（`--only nav` 的一个子检查里改 mock 状态重载）。`destinations` 里目的地列表和拉取口开关都在、拉取口读到设置（`#s-feed-on` 的勾和 mock 的一致）。`settings` 里设置导航没有「目的地」、`#settings/api` 不再有 `#s-feed-on`。
- [ ] **Step 2: 跑，确认失败** Run: `node --test tests/ui/unit/`；`node tests/ui/check.cjs --only nav,destinations,settings` Expected: `routes.test.mjs` 找不到模块；页面检查 FAIL
- [ ] **Step 3: 实现** 按 Interfaces；`ASSETS` 加 `/js/routes.js`；把所有 `byId("inbox-view")`、`byId("history-view")`、`"#inbox"`、`"#history"` 的引用改到新名字（`git grep` 找全，Task 5 会接着改 `inbox.js` 本身）。
- [ ] **Step 4: 跑，确认通过** Run: `node --test tests/ui/unit/`（`# fail 0`）；四种模式 `node tests/ui/check.cjs --only nav,destinations,settings`；`test_console.py`（页面资源检查要过）
- [ ] **Step 5: 检查点**（不提交）

---

### Task 5: 记录页：按会话的列表

**Files:**
- Rename: `web/js/inbox.js` → `web/js/records.js`（`git mv`），`ASSETS` 跟着改
- Modify: `web/js/records.js`、`web/index.html`（`#records-view` 的左栏：搜索框 + 「全部组 ▾」下拉，列表 `#chat-list`）、`web/app.js`
- Test: `tests/ui/check.cjs`（`records`）

**Interfaces:**
- Consumes: Task 1 的 `/api/inbox-chats`、`/api/inbox?chat=`、`/api/inbox-read {chat}`、`/api/inbox-unread`；Task 4 的 `#records-view`、`canonical()`。
- Produces:
  - `records.js`：`export function routeRecords(rest: string, moveFocus = false)`（`rest` 是 `#records/` 后面那段：空 = 全部，`msg/<id>`，其余是会话 id，URI 编码）、`export function renderRecords()`、`export function init()`；内部状态 `box` 改成 `{chat: "" /* "" = 全部 */, group: "" /* 下拉选的组，"" = 全部组 */, unreadOnly: false, view: "all" | "starred", …}`，`load()` 的请求带 `chat` 和 `group`。
  - 列表行：置顶「全部」+ `/api/inbox-chats` 的每个会话；行的 `data-chat` 是会话 id；选中行加 `aria-current="true"`；未读数 `.wx-unread`（>99 写 99+）。
  - 右键菜单（`contextmenu` 事件，自己画一个浮层，Esc、点外面关）：会话行 →「标为未读」（`inbox-unread`，传 `last.id`）、「标为已读」（`inbox-read {chat}`）、「在监控里打开」（`#monitor/<所属第一个组>`，没有组就不显示这项）、「在联系人里查看」（`#contacts?chat=<id>`）；「全部」行 →「全部标为已读」（`inbox-read {group: "all"}`）。

- [ ] **Step 1: 写测试（先红）** `check.cjs` 的 `records`：
  - 列表第一行是「全部」，其后会话按 mock 的最新时间倒序；未读数和 mock 一致；名字空的会话显示会话 id；长名字单行省略。
  - 下拉选一个组只剩这个组的会话；「只看有未读的」只剩有未读的；所属组已删的会话在「全部组」里有、在任何组下都没有。
  - 点一行 → 地址 `#records/<会话 id>`、行选中（绿底，计算样式等于 `--wx-accent`）、右边只有这个会话的消息。
  - 右键会话 →「标为未读」→ `window.__calls` 最后一条是 `/api/inbox-unread`，`ids` 是这个会话最新一条；「标为已读」发 `inbox-read {chat}`。
  - `#inbox/msg/<更早那条的 id>` → 跳成 `#records/msg/…` 后打开它所在的会话、往前读到它、滚到眼前并高亮；`#inbox/msg/<不存在的 id>` → 提示「这条消息已经清理了」，停在「全部」。
  - 390 宽：默认只见列表，点行只见内容，「返回」回列表。
- [ ] **Step 2: 跑，确认失败** Run: `node tests/ui/check.cjs --only records` Expected: FAIL（还是按组的列表）
- [ ] **Step 3: 实现** 在 `records.js` 里把「组文件夹」那一套（`renderFolders`、`folderRow`、组设置路由、`toggleRun`）去掉——组设置和开关在 Task 8 进监控页——换成会话列表；`refresh()`、`mutate()`、Keyed DOM 那套保留；会话列表跟着每次轮询的 `signal` 一起刷新（同一个 `refresh()` 里多取一次 `/api/inbox-chats`）。
- [ ] **Step 4: 跑，确认通过** 四种模式 `node tests/ui/check.cjs --only records,nav`；`test_console.py`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 6: 记录页：消息流

**Files:**
- Create: `web/js/stream.js`（从 `records.js` 搬出消息渲染：`toBlocks`、`buildBlockRow`、`metaLine`、`partNode`、`linkCard`、`channelsCard`、`yuanbaoNode`、`deliveries`、`actions`、发送对话框），`web/js/stamps.js`、`tests/ui/unit/stamps.test.mjs`；`ASSETS` 加两个
- Modify: `web/js/records.js`、`web/index.html`（`#records-view` 右栏顶栏：会话名 + 小字「组 · 目的地」、「全部 / 收藏」两档单选 `name=records-view`、「全部标为已读」图标按钮 `#records-read-all`）、`web/style.css`
- Test: `tests/ui/check.cjs`（`records`）

**Interfaces:**
- Produces:
  - `stamps.js`：`export const GAP_SEC = 300`；`export function needsStamp(prevTs: number | null, ts: number): boolean`（`prevTs` 为 null 或 `ts - prevTs > 300` 为真）；`export function stampLabel(ts: number, nowTs: number): string`，台北时间：同一天 `"14:12"`；前一天 `"昨天 14:12"`；同一年更早 `"12月14日 14:12"`；不同年 `"2025年12月14日 14:12"`。
  - `stream.js`：`export function renderStream(container: HTMLElement, items: object[], opts: {mixed: boolean, onAction: (kind: "star" | "send" | "open", item) => void})`（`mixed` 为真是「全部」流，每块上方写 `会话名 · 发送人`；否则只写发送人；自己发的不写），Keyed DOM 复用规则照搬原来的。
  - 链接卡片：标题最多两行（`-webkit-line-clamp: 2`）、摘要 + 右侧缩略图、底部来源；不出现原始网址（卡片的可见文字里没有 `http`）；定宽 300px。
  - 每条消息悬停出 `.wx-msg-tools`（收藏、发到…、原文——原文只在有网址时有），右键是同样几项的菜单；收藏过的加 `.wx-starred` 星标；任一投递失败的加 `.wx-failed` 红色感叹号按钮，点开就是现有的「发到…」对话框，对话框顶上写失败原因。
  - 不再有「未读」视图和每条的「已读」按钮（已读交给 Task 7）。

- [ ] **Step 1: 写测试（先红）**
  - `stamps.test.mjs`：`needsStamp(null, 1)`、`needsStamp(1000, 1300)` 为假、`needsStamp(1000, 1301)` 为真；`stampLabel` 四种情况各一条，用 `Date.UTC` 拼出台北时间的时间戳。
  - `check.cjs` 的 `records`：每种消息类型各找到一条且用对了样式类（`.wx-link-card`、`.wx-file-card`、`.wx-voice`…，类名在实现时定，测试跟着改）；链接卡片里没有 `http` 文字、宽 300px；时间分隔条数和 mock 里超过 5 分钟的间隔数一致、文字对；「全部」流里块上方是 `会话名 · 发送人`，单个会话里只有发送人；自己发的在右边、背景是 `--wx-bubble-self`；悬停一条链接消息出工具条三项，图片消息只有两项；收藏的有星；失败的有红感叹号，点开对话框里有失败原因；顶栏只有「全部」「收藏」两档。
- [ ] **Step 2: 跑，确认失败** Run: `node --test tests/ui/unit/`；`node tests/ui/check.cjs --only records`
- [ ] **Step 3: 实现** 先原样搬函数到 `stream.js`、跑一遍 Task 5 的检查确认没搬坏，再改样子。
- [ ] **Step 4: 跑，确认通过** `node --test tests/ui/unit/`；四种模式 `--only records`；`test_console.py`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 7: 看到即已读

**Files:**
- Create: `web/js/seen.js`、`tests/ui/unit/seen.test.mjs`；`ASSETS` 加一个
- Modify: `web/js/records.js`（每画一个消息块就 `observe`，换会话时 `reset`）
- Test: `tests/ui/check.cjs`（`records`）

**Interfaces:**
- Produces:
  - `export function createSeenTracker({dwellMs = 1000, batchMs = 300, isActive, onSeen, setTimer = setTimeout, clearTimer = clearTimeout}) -> {visible(id: string), hidden(id: string), resume(), reset()}`：`visible` 后连续 `dwellMs` 没有 `hidden` 才算看到；到时 `isActive()` 为假就先记着，`resume()` 时再算；看到的 id 攒 `batchMs` 一起 `onSeen(ids)`；同一个 id 在 `reset()` 之前只报一次。
  - `export function watchSeen(root: Element, tracker) -> {observe(el: Element), unobserve(el: Element), disconnect()}`：`IntersectionObserver`（`threshold: 0.5`，`root` 是消息流的滚动容器），`el.dataset.ids` 里空格分开的每个 id 跟着这个元素一起 `visible` / `hidden`；只对 `data-unread="true"` 的元素起作用。
  - `records.js`：`isActive = () => document.visibilityState === "visible" && document.hasFocus()`；`visibilitychange`、`focus` 时调 `tracker.resume()`；`onSeen(ids)` 调 `inbox-read {ids}`（走 `mutate`），回来后本地把这些条标已读、列表未读数跟着减。

- [ ] **Step 1: 写测试（先红）** `seen.test.mjs`（假计时器，自己写一个按时间推进的小调度器）：
  - 露出满 1000ms → `onSeen` 收到这个 id；999ms 就 `hidden` → 不报。
  - 同一个 id `visible` 两次（模拟轮询重绘复用元素）→ 只报一次；`reset()` 后再 `visible` 满 1 秒 → 再报。
  - 三条同时露出 → 一次 `onSeen` 带三个 id。
  - `isActive` 为假时满 1 秒不报，`resume()` 后报。
  `check.cjs` 的 `records`：打开一个有未读的会话，等 1.2 秒，`window.__calls` 里有一条 `inbox-read`，`ids` 是露出来的那几条，列表上这个会话的未读数变成剩下的；`page.evaluate` 把 `document.hasFocus` 换成返回 false 后再开一个会话，1.2 秒内没有新的 `inbox-read`。
- [ ] **Step 2: 跑，确认失败** Run: `node --test tests/ui/unit/` Expected: 找不到 `seen.js`
- [ ] **Step 3: 实现** 按 Interfaces；`watchSeen` 不进 node 单测（要 DOM），由页面检查覆盖。
- [ ] **Step 4: 跑，确认通过** `node --test tests/ui/unit/`；四种模式 `--only records`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 8: 监控页

**Files:**
- Create: `web/js/monitor.js`；`ASSETS` 加一个
- Modify: `web/index.html`（`#group-editor` 整块、提取历史的进度行 `#bf-row-progress` 那块搬进 `#monitor-view` 右栏；左栏组列表 `#group-list`、搜索、`#group-add`；右栏顶栏组名 + 开关 `#monitor-run`（`<input type="checkbox" role="switch">`）；表单分组顺序：会话 / 只转发 / 发到 / 节奏与提醒 / 最近活动（`<details>`，默认收起）；底栏左「删除这个组」`#g-delete`，右「保存并提取历史」`#g-save-backfill`、「保存」`#g-save`，id 不变）
- Modify: `web/js/group-editor.js`（只改它找容器的地方，表单逻辑不动）、`web/js/backfill.js`（同上）、`web/app.js`、`web/style.css`
- Test: `tests/ui/check.cjs`（`monitor`）

**Interfaces:**
- Consumes: `group-editor.js` 的 `openEditor(id, moveFocus)`、`closeEditor()`、`leaveOk()`、`isDirty()`；`backfill.js` 的 `setBackfillGroup(gid)`；`POST /api/group-run`（原来 `inbox.js` 的 `toggleRun` 怎么调就怎么调）。
- Produces: `monitor.js`：`export function routeMonitor(rest: string, moveFocus = false)`（`rest`：空 = 选第一个组，没有组就显示「新建监控组」的引导；`new`；组 id）、`export function renderMonitor()`、`export function init()`。组列表行：组头像（浅色底 + 文件夹图标）、组名、`N 个会话 · 监控中`（绿点）或 `已暂停`。

- [ ] **Step 1: 写测试（先红）** `check.cjs` 的 `monitor`：
  - `#monitor` 选中第一个组、地址变成 `#monitor/g1`；三行状态文字和 mock 一致（监控中两个、已暂停一个）。
  - 开关拨一下 → `window.__calls` 最后一条是 `group-run`，参数和原来 `toggleRun` 发的一样；拨完行上状态跟着变。
  - 表单五块的小标题按顺序；「最近活动」默认收起；底栏三个按钮的位置（删除在左，保存在最右）。
  - 改了组名不保存，去点「记录」→ 出确认框，取消后仍在 `#monitor/g1`、改动还在；`location.hash = "#inbox/g1/settings"` 同样先问。
  - 「+」→ `#monitor/new`，空表单；保存后列表多一行（mock 的 `group-save` 返回新组）。
  - 390 宽：先列表后表单，「返回」回列表。
- [ ] **Step 2: 跑，确认失败** Run: `node tests/ui/check.cjs --only monitor`
- [ ] **Step 3: 实现** 组列表的画法、`toggleRun` 从原 `inbox.js`（现在 `records.js` 里已删掉的那部分，取 `318ffa3` 版本）搬过来；`app.js` 的 `route()` 在 `monitor` 页调 `routeMonitor`，离开时 `closeEditor()`；`renderMonitor` 加进 `onRender` 的重绘列表（放在 `renderEditor` 前面）。
- [ ] **Step 4: 跑，确认通过** 四种模式 `--only monitor,records,nav`；`test_console.py`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 9: 联系人、视频号套样式，收尾

**Files:**
- Modify: `web/style.css`（联系人、视频号、目的地、设置几页用 Task 3 的变量和组件，内部布局不动）、`web/js/history.js`（只改到新视图 id、返回链接指 `#records`）
- Test: `tests/ui/check.cjs`（`contacts`）、全套

- [ ] **Step 1: 写测试（先红）** `check.cjs` 的 `contacts`：`#contacts` 打开、选一个会话出历史；从记录右键「在联系人里查看」进来，顶上有回记录的链接；`#history?chat=…&at=…` 跳成 `#contacts?…` 且定位到那条。
- [ ] **Step 2: 跑，确认失败** Run: `node tests/ui/check.cjs --only contacts`
- [ ] **Step 3: 实现**
- [ ] **Step 4: 收尾闸**
  - Run: `git grep -n -E 'inbox-view|history-view|nav-inbox|nav-history|"#inbox|"#history|js/inbox\.js|routeInbox|renderInbox' -- web weexporter_web.py`
    Expected: 只剩 `web/js/routes.js` 里的旧地址表
  - Run: `node --test tests/ui/unit/` Expected: `# fail 0`
  - Run: `for s in light dark; do for w in 1280 390; do node tests/ui/check.cjs --scheme $s --width $w || echo "FAILED $s $w"; done; done` Expected: 没有 `FAILED`，每次 `ERRORS: none`
  - Run: `for t in tests/test_*.py; do printf '%s ' "$t"; .venv/bin/python -u "$t" 2>&1 | tail -1; done` Expected: 每行 `FAILS: 0`
- [ ] **Step 5: 交给 Ray** 把四种模式下记录页、监控页的截图（`tests/ui/shots/`）发给 Ray；请他在真 app 窗口里和微信并排看一遍（spec 第 10 节最后一条，我看不到真窗口）。等他说提交。
