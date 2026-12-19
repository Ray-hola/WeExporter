# 控制台向微信看齐（第二阶段）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 侧栏改成「会话、联系人、监控、视频号 ｜ 目的地、设置」：会话页用只读消息流，新做通讯录式联系人页，记录并进监控页；认出自己、真头像、图片按真实比例、链接缩略图；用户看得到的「收件箱」改掉；修第一阶段留下的四个小毛病。

**Architecture:**
- **后端**
  - 新加一个只读的 `wechat_contacts.py`，读解开的 `contact.db`、`head_image.db`。库路径和自己的微信号由 `wechat_fastdb` 的进程内读取器给，`wechat_pipeline` 包一层。
  - 建记录时多带图片宽高、链接缩略图地址。
  - 记录库加「收进新消息」计数 `rev` 和组摘要。
- **前端**
  - 消息零件（链接化、媒体、表情）从 `history.js` 搬进 `media.js`；不碰 DOM 的尺寸、令牌算法放 `fit.js`。
  - 消息流加只读模式给会话页（`chats.js`，原 `history.js`）用。
  - `records.js` 留作监控页右边的消息流，`monitor.js` 管左边组列表和右边「消息 / 设置」的切换。
  - 新 `contacts.js` 是通讯录。
  - 列表按 key 对账的函数放 `keyed.js`。

**Tech Stack:** Python 3.15（项目 `.venv`），只用标准库；`tests/checks.py` 测试框架；原生 ES 模块，CSS 变量；node 22（`node --test`）；`playwright-core` 1.62.1 驱动本机 Chrome（`tests/ui/`）。

**Spec:** `docs/superpowers/specs/2026-12-17-console-wechat-style-stage2-design.md`

## Global Constraints

- **在独立 worktree 里做**：把主工作副本的 `.venv` 软链进去。Ray 正在跑的 app 读的是主工作副本的 `web/`，不能让它看到做了一半的界面。
  - 开工前主工作副本的 `wechat_monitor.py`、`tests/test_monitor.py` 有别人没提交的改动，要先请 Ray 提交或者说明怎么处理，基线就是那之后 `main` 的 HEAD。
- **不提交**：全部做完、Ray 说了才提交，身份 `ray <ruixupeng@gmail.com>`，不加 Claude 署名。
- **不跑** `app/build.sh`、`scripts/build_release.sh`。Task 5 改 `app/WechatMonitor.swift` 里一句文案，重编 app 要先问 Ray。
- **测试只用临时目录**：临时 HOME、XDG_CONFIG_HOME，不碰真的 `.local/`、`~/.wechat-cli`，不连 Ray 在 8765 上的控制台。
  - 唯一的例外是 Task 1 的探测：它只读真微信库，只打印列名、取值分布和计数，不打印聊天内容和名字；脚本放 scratchpad，不进仓库。
- **颜色、字号**只用 `style.css` 里现有的 `--wx-*` 变量（`test_console.py` 有守卫）。
- **文案和时间**：用户看得到的文字是中文；给人看的时间是台北时间。
- **旧地址**：照 spec 3.1 全部能用。
- **不改名的东西**：接口路径 `/api/inbox*`、`inbox.db`、Python 模块名。
- **新 JS 模块**登记进 `weexporter_web.py` 的 `ASSETS`（`test_console.py` 的页面资源检查会查）。
- **认不出自己时**（`state.me.id === ""`），谁都不算自己发的。
- `tests/ui/` 只用于开发；`node_modules/`、`shots/` 不进 git。

## Review Focus

1. **认不出自己，空串碰上空串**：`/api/me` 给两个空串，同时系统消息、拍一拍的 `sender.id` 也是空串。不能因为空串相等就把它们画到右边，应该全部在左边。由 Task 6 的「`me-unknown` 变体」检查覆盖。
2. **头像拿不到**：没有 `head_image.db`、这个人没头像、头像数据是坏的，三种情况都应该原样显示字母方块，不出现破图标，头像框还是 36px，行高不变。由 Task 6 的头像检查覆盖：假接口对一部分 id 回 404，对一个回坏数据。
3. **几千个联系人**：打开联系人页、在搜索框打字时，首屏只画一块（≤ 200 行），头像请求只发给露出来的行。由 Task 9 的 `many` 变体覆盖：3000 个好友加 300 个群，首屏之后 `/api/avatar` 请求数 ≤ 40。
4. **「加到监控组」的三种边界**：
   - 会话已经在那个组里：不重复加；
   - 组刚被删了：回 `#monitor` 并提示「这个监控组已经不在了」；
   - 正改着另一个组没保存：先问「放弃修改？」，取消就留在原处。

   由 Task 9 的三条检查覆盖。
5. **XML 里的脏数据**：
   - 宽高缺失、为 0、不是数字、超过 10000：不写宽高，页面按 160px 高兜底；
   - 极端比例（40×1200）：短边 60px、裁切；
   - `thumburl` 是 `javascript:`、`data:` 或别的域：不写 `thumb_url`，卡片显示链接图标。

   由 Task 3 的单测和 Task 6 的页面检查覆盖。

---

### Task 1: 在真库上探测（只读）

**Files:**
- Create（不进仓库）：scratchpad 里的 `probe_stage2.py`
- Modify: spec 的 6.1 节（加「分类规则」小表）和 4.3 节（宽高属性名，探测结果和现在写的不一样时才改）

**Interfaces:**
- Produces（Task 2、3 照这个写）：
  - 一张分类规则表：`kind_of(username, local_type, verify_flag)` 的每个分支，以及系统号 username 的清单；
  - `contact` 表里要用的列名：备注、昵称、自定义微信号、签名、全拼、拼音首字母；
  - `head_image.db` 的表名和列名（微信号、图片数据）；
  - 图片、视频、表情、视频号 XML 里宽高的属性路径；
  - 链接卡片 `thumburl` 的出现比例和域名分布。

- [ ] **Step 1: 写探测脚本**
  - 解库：用 `wechat_fastdb.get_reader()`，先 `reader._refresh()`，再 `reader._cache.get("contact/contact.db")`、`reader._cache.get("head_image/head_image.db")` 拿到解开的库。
  - 联系人库：打印 `PRAGMA table_info(contact)`；按 `local_type`、`verify_flag != 0`、username 形态（`@chatroom`、`gh_`、`@openim`、`wxid_`、其他）分组计数；拼音类列各自非空的比例。
  - 系统号：拿候选清单 `filehelper weixin fmessage medianote floatbottle qmessage qqmail tmessage newsapp qqsafe mphelper notifymessage` 逐个查在不在、`local_type` 是多少。
  - 头像库：打印表名、列名、行数；前 5 行图片数据的前 4 个字节（十六进制）；`@chatroom` 的行有几个。
  - 自己：`reader.self_username()` 这个时候还没有（Task 2 才加），直接调上游 `contacts.get_self_username(reader._db_dir, reader._cache, reader._decrypted_dir)`，只打印它非空没有。
  - 自己的消息：取最近的一个单聊、一个群（`pipeline.list_sessions`），各用 `/api/messages` 背后的同一个调用拿 200 条结构化记录，打印 `sender.id == 自己` 的条数。
  - XML：从 `reader._msg_db_keys` 第一个分片里，`local_type` 为 3、43、47 的各取 50 条，49 的取 200 条，用上游 `messages.decompress_content` 解开。打印各候选属性出现的比例（`img@cdnthumbwidth`、`videomsg@cdnthumbwidth`、`emoji@width`、`finderFeed//media/width`、`appmsg/thumburl`），以及 `thumburl` 的域名计数（只打印域名）。
- [ ] **Step 2: 跑** Run: `.venv/bin/python -I <scratchpad>/probe_stage2.py > <scratchpad>/probe.txt`；Expected: 没有异常，输出里没有人名和消息正文（自己扫一遍）
- [ ] **Step 3: 把结论写回 spec**：6.1 节加「分类规则」小表（每类：判断条件、探测到的个数）；4.3 节的属性名按探测结果改；属性比例很低的类型，在 4.3 写明「这类多半没有宽高，按 160px 兜底」。
- [ ] **Step 4: 检查点**（不提交）：`git status --short` 只有 spec 变了。

---

### Task 2: 后端：联系人、头像、自己

**Files:**
- Create: `wechat_contacts.py`、`tests/wechat_fixtures.py`（造假 `contact.db`、`head_image.db`，两个测试文件共用）、`tests/test_contacts.py`
- Modify: `wechat_fastdb.py`（`WeChatInProcessReader` 加两个方法）、`wechat_pipeline.py`、`weexporter_web.py`（四个 GET）
- Test: `tests/test_contacts.py`、`tests/test_console.py`

**Interfaces:**
- Consumes: Task 1 的分类规则和列名。
- Produces:
  - `wechat_contacts`（只用标准库，不 import 上游）：
    - `KINDS = ("group", "official", "openim", "friend")`，按这个顺序就是列表的分段顺序。
    - `kind_of(username: str, local_type: int, verify_flag: int) -> str | None`：不该列的（陌生人、系统号）返回 `None`。
    - `initial_of(pinyin: str, name: str) -> str`：`pinyin` 首字母是 a–z 就用它的大写；否则 `name` 首字符是 ASCII 字母就用它的大写；都不是给 `"#"`。
    - `load(db_path: str) -> list[dict]`：每项 `{id, name, remark, nick, alias, kind, initial, pinyin, abbr}`。`name` 是备注，没有用昵称，再没有用 id。排序：按 `KINDS` 的顺序、`initial`（`#` 排最后）、`pinyin`、`name`。
    - `detail(db_path: str, username: str) -> dict | None`：`{id, name, remark, nick, alias, kind, signature}`。群另加 `count`（总人数）和 `members`（最多 40 个 `{id, name}`，查法同上游 `get_group_members`）。
    - `avatar(db_path: str, username: str) -> tuple[bytes, str] | None`：MIME 用 `wechat_media.sniff`，认不出就是 `None`。
  - `WeChatInProcessReader.db_path(rel_key: str) -> str | None`：拿锁、`_refresh()`、`self._cache.get(rel_key)`，出任何错都返回 `None`。
  - `WeChatInProcessReader.self_username() -> str`：拿锁、`_refresh()`、上游 `get_self_username`，出错返回 `""`。
  - `pipeline.wechat_db(wechat_cli: str, rel_key: str) -> str | None`、`pipeline.self_username(wechat_cli: str) -> str`：`can_run_inprocess` 为假时分别给 `None`、`""`。
  - `App.me() -> {"id": str, "name": str}`：`name` 取 `load()` 里这个 id 的昵称，认不出两个都是空串。
  - `App.contacts() -> {"contacts": list}`：按 `contact.db` 解开文件的 `(mtime_ns, size)` 缓存。
  - `App.contact(username: str) -> dict | None`。
  - 新 GET 接口：
    - `/api/me`；
    - `/api/contacts`（库拿不到时回 `{"contacts": []}`）；
    - `/api/contact?id=`（找不到回 404 `{"error": "没有这个联系人"}`）；
    - `/api/avatar?u=`：有就用 `media_headers(mime, len)` 回图片；没有就 404 `{"error": "没有头像"}`。
    - `id`、`u` 不合法（空、超过 200 字、有控制字符）回 400 `{"error": "微信号不对。"}`。

- [ ] **Step 1: 写测试（先红）**
  - `tests/wechat_fixtures.py`：
    - `make_contact_db(path)`：建 Task 1 探到的 `contact` 表结构，再加上游 `get_group_members` 用到的 `chat_room`、`chatroom_member` 表，放这些行：
      - 好友：`wxid_a`（备注「阿杰」、昵称 Jay、全拼 ajie）、`wxid_b`（只有昵称 Bob）、`wxid_c`（昵称「张三」、无拼音）；
      - 群：`123@chatroom`，45 个成员；
      - 公众号：`gh_x`；
      - 企业微信：`x@openim`；
      - 陌生人：`wxid_s`；
      - 系统号：`filehelper`；
      - 自己：`wxid_me`（昵称 Ray）。
    - `make_head_db(path)`：`wxid_a` 是一段 JPEG 头（`FF D8 FF` 开头），`wxid_b` 是 PNG 头，`wxid_bad` 是 `b"xxxx"`。
  - `tests/test_contacts.py`：
    - `check("分类", [kind_of(*r) for r in 上面每类一行] == ["friend", "group", "official", "openim", None, None])`；
    - `check("首字母", (initial_of("ajie", "阿杰"), initial_of("", "Bob"), initial_of("", "张三"), initial_of("", "123")) == ("A", "B", "#", "#"))`；
    - `check("列表：分段顺序、# 在最后、备注优先", [(c["id"], c["kind"], c["initial"]) for c in load(C)] == [("123@chatroom", "group", "#"), ("gh_x", "official", "#"), ("x@openim", "openim", "#"), ("wxid_a", "friend", "A"), ("wxid_b", "friend", "B"), ("wxid_me", "friend", "R"), ("wxid_c", "friend", "#")])`，并且 `wxid_a` 的 `name == "阿杰"`。群、公众号、企业微信的名字在假库里都是中文、没有拼音，所以首字母是 `#`；自己 `wxid_me` 照样列在好友里。
    - `check("群名片：总数和前 40 个", (d["count"], len(d["members"])) == (45, 40))`；
    - `check("人名片：签名", detail(C, "wxid_a")["signature"] == "跑长线")`（假库里 `wxid_a` 的签名就写这个）；
    - `check("头像", (avatar(H, "wxid_a")[1], avatar(H, "wxid_b")[1], avatar(H, "nobody"), avatar(H, "wxid_bad")) == ("image/jpeg", "image/png", None, None))`。
  - `tests/test_console.py`：把 `pipeline.wechat_db` 换成按 `rel_key` 给假库路径的 lambda，把 `pipeline.self_username` 换成 `lambda cli: "wxid_me"`，然后：
    - `/api/me` 是 `{"id": "wxid_me", "name": "Ray"}`；换成 `""` 后是两个空串；
    - `/api/contacts` 是 200，`kind` 齐全；
    - `/api/contact?id=123%40chatroom` 的 `count` 是 45，`?id=nobody` 是 404，`?id=` 是 400；
    - `/api/avatar?u=wxid_a` 是 200，`Content-Type: image/jpeg`，带 `Cache-Control: private, max-age=86400`；`?u=nobody` 是 404；
    - `wechat_db` 给 `None` 时，`/api/contacts` 是 `{"contacts": []}`，`/api/avatar` 是 404。
- [ ] **Step 2: 跑，确认失败** Run: `.venv/bin/python -u tests/test_contacts.py | tail -3`；Expected: `ModuleNotFoundError: wechat_contacts`
- [ ] **Step 3: 实现** 按 Interfaces 写。`wechat_contacts` 读库一律用 `sqlite3.connect(f"file:{path}?mode=ro", uri=True)`；列不存在时按空串处理（列名集合取自 `PRAGMA table_info`）。
- [ ] **Step 4: 跑，确认通过** Run: `.venv/bin/python -u tests/test_contacts.py | tail -1`；`cd tests && ../.venv/bin/python -u test_console.py 2>&1 | tail -1`；Expected: 两个都是 `FAILS: 0`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 3: 后端：记录带图片宽高、链接缩略图

**Files:**
- Modify: `wechat_cli_plus.py`（新增 `media_dims`；`build_record` 写宽高；`_card_fields` 写 `thumb_url`）、`weexporter_web.py`（`/api/media` 收 `k=thumb`）、`docs/message-json.md`（`media.width`、`media.height`、`link.thumb_url`）
- Test: `tests/test_sources.py`（`build_record`、`structure`，那里有 `FakeMessages`）、`tests/test_console.py`（媒体接口）

**Interfaces:**
- Consumes: Task 1 的属性路径。
- Produces:
  - `media_dims(base: int, body: str) -> tuple[int, int] | None`：base 3、43、47、49（视频号）按 Task 1 的属性读；两个都是 1–10000 的整数才返回，否则 `None`；`body` 不是安全 XML（`UNSAFE`）也是 `None`。
  - `build_record`：`media` 存在且 `media_dims` 有值时，`record["media"]` 多 `width`、`height`（整数）。`public()` 原样带出。
  - `_card_fields`：kind 3、4、5 和没认出的卡片，`appmsg/thumburl` 去空白后 `wechat_media.sticker_allowed()` 为真才加 `"thumb_url"`。
  - `/api/media?k=thumb&p=<令牌>`：和 `k=sticker` 走同一个 `wechat_media.sticker(p)`。

- [ ] **Step 1: 写测试（先红）**
  - `test_sources.py`：
    - 图片、视频、表情、视频号 XML 各一段，`check("宽高", [plus.media_dims(b, x) for b, x in CASES] == [(300, 200), (720, 1280), (240, 240), (1080, 1920)])`；
    - 缺属性、`"0"`、`"abc"`、`"20000"` 四段，`check("宽高不合法就不要", all(plus.media_dims(3, x) is None for x in BAD))`；
    - 用 `FakeMessages` 跑一条带 `media={"k": "img", "p": "x"}` 的图片，`check("记录带宽高", rec["media"]["width"] == 300 and wr.public(rec)["media"]["height"] == 200)`；
    - 在 `test_sources.py` 里写一段文章卡片 XML，`appmsg` 里带 `<thumburl>https://mmbiz.qpic.cn/mmbiz_jpg/abc/0</thumburl>`，然后 `check("链接缩略图", plus.structure(49, 5, xml)[1]["thumb_url"] == "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0")`；
    - `thumburl` 是 `javascript:alert(1)`、`https://evil.example/a.jpg`、`data:image/png;base64,AA` 时 `"thumb_url" not in detail`。
  - `test_console.py`：`/api/media?k=thumb&p=<evil.example 的令牌>` 是 404（不发网络请求：白名单先拦）。
- [ ] **Step 2: 跑，确认失败** Run: `.venv/bin/python -u tests/test_sources.py | grep -E '^FAIL|FAILS'`；Expected: `AttributeError: … media_dims`
- [ ] **Step 3: 实现** 按 Interfaces 写；在 `docs/message-json.md` 的 `media`、`link` 两张表里加三行，写明「读不到就没有这个字段」。
- [ ] **Step 4: 跑，确认通过** Run: `test_sources.py`、`test_console.py`；Expected: 都是 `FAILS: 0`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 4: 后端：新消息计数、组摘要、标已读回未读数、`/api/messages` 定位

**Files:**
- Modify: `wechat_inbox.py`、`weexporter_web.py`
- Test: `tests/test_inbox.py`、`tests/test_console.py`

**Interfaces:**
- Produces:
  - `Inbox.rev: int`：从 0 起；`add()` 里任一条 `messages` 或 `memberships` 的 `INSERT OR IGNORE` 的 `rowcount == 1`，事务提交后加 1（一次 `add` 最多加 1）。
  - `Inbox.groups_summary(group_ids: list[str]) -> dict`：`{"all": {"last": item | None, "unread": int}, "groups": [{"id", "last", "unread"}]}`，按传入顺序。`last` 和 `chats()` 的 `last` 同形；`unread` 取自 `unread_counts()`。
  - `Inbox.chats_of(ids: list[str]) -> list[str]`：这些消息所在的会话 id，去重。
  - `Inbox.chat_unread(chat_ids: list[str]) -> dict[str, int]`：每个传入的 id 都有，没有未读是 0。
  - `App.versions()` 多 `"inbox_rev": self.inbox.rev`（读不到给 0），`/api/state` 跟着就有。
  - `GET /api/inbox-groups` → `{**inbox.groups_summary([g["id"] for g in monitor.groups()]), "unread": app.unread()}`。
  - `inbox_read`、`inbox_unread` 的回复多 `"chat_unread"`：传 `ids` 的，是 `chat_unread(chats_of(ids))`；传 `chat` 的，是 `{chat: 0}`；传 `group` 的，是 `{}`（页面会整个重读）。
  - `GET /api/messages` 收 `at`（整数，校验交给 `pipeline.query_args`），原样传给 `app.source.query(..., at=at)`。有 `at` 时回复多 `"focus"`：最后一条 `timestamp == at` 的下标，没有就最后一条，空页是 `None`。
  - 删掉 POST `history` 动作（`POST_ACTIONS` 和 `App.action` 里的分支）。`export`、`export-links` 不动。

- [ ] **Step 1: 写测试（先红）**
  - `test_inbox.py`：
    - `check("rev：新消息、已有消息进新组才加", [rev 在 add 新消息、同组重放、进新组、mark_read、mark_unread、star 之后的值] == [1, 1, 2, 2, 2, 2])`；
    - 新开一个库：组 g1 收 `a@chatroom:1`（ts 100），g2 收 `b@chatroom:2`（ts 200），g3 什么也没收；`s = box.groups_summary(["g1", "g2", "g3"])`，然后 `check("组摘要", (s["all"]["last"]["id"], s["all"]["unread"], [(g["id"], g["last"] and g["last"]["id"], g["unread"]) for g in s["groups"]]) == ("b@chatroom:2", 2, [("g1", "a@chatroom:1", 1), ("g2", "b@chatroom:2", 1), ("g3", None, 0)]))`；
    - `check("chats_of 去重、按第一次出现排", box.chats_of(["a@chatroom:1", "b@chatroom:2", "a@chatroom:1"]) == ["a@chatroom", "b@chatroom"])`；
    - `check("chat_unread 每个都给，没有的是 0", box.chat_unread(["a@chatroom", "zzz"]) == {"a@chatroom": 1, "zzz": 0})`。
  - `test_console.py`：
    - `/api/state` 有整数 `inbox_rev`；
    - `/api/inbox-groups` 的 `groups` 和监控组一一对上；
    - `POST /api/inbox-read {"ids": [x]}` 的 `chat_unread` 是 `{x 的会话: 剩下的未读}`；
    - `POST /api/inbox-unread` 同理；
    - `/api/messages?chat=%E7%BE%A4A&at=<某条的时间>` 的 `focus` 指向那条；
    - `POST /api/history` 是 404 或 400（未知动作）。
  - 原来调 `POST /api/history` 的检查，改成对 `GET /api/messages` 的同义检查。
- [ ] **Step 2: 跑，确认失败** Run: `test_inbox.py`、`test_console.py`；Expected: `AttributeError: 'Inbox' object has no attribute 'rev'` 等
- [ ] **Step 3: 实现** 按 Interfaces 写。`groups_summary` 每个组取最新一条的查法同 `chats()` 里的 `latest_cond`（EXISTS，不用 IN）。
- [ ] **Step 4: 跑，确认通过** Expected: 两个文件 `FAILS: 0`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 5: 「收件箱」字样

**Files:**
- Modify: `wechat_inbox.py`、`wechat_monitor.py`、`wechat_sender.py`、`weexporter_web.py`、`app/WechatMonitor.swift`（只改第 711 行那句文案）
- Test: `tests/test_console.py`

**Interfaces:**
- Produces：用户看得到的「收件箱」一律改成「监控记录」，语句顺一下，比如「消息不在收件箱里」改成「这条消息不在监控记录里」。注释、文档字符串、标识符不动。

- [ ] **Step 1: 写测试（先红）** `test_console.py` 加一个函数 `ui_strings_with(word) -> list[str]`：
  - 对仓库根目录下每个 `*.py`：用 `ast` 走所有 `Constant(str)`（包括 f-string 里的片段），去掉文档字符串（Module、ClassDef、FunctionDef、AsyncFunctionDef 的 `body[0]` 是字符串表达式的那个）；
  - 对 `app/*.swift`：用正则 `"([^"\\\n]|\\.)*"` 找双引号字符串，跳过 `//` 开头的行；
  - 返回 `"文件:行号"` 列表。

  然后 `check("用户看得到的字符串里没有「收件箱」", not (hits := ui_strings_with("收件箱")), hits[:8])`。
- [ ] **Step 2: 跑，确认失败** Expected: 这条 FAIL，`got` 里列出 spec 第 9 节那几处
- [ ] **Step 3: 实现** 逐处改。`tests/` 里断言了旧文案的检查跟着改。
- [ ] **Step 4: 跑，确认通过** Run: `for t in tests/test_*.py; do printf '%s ' "$t"; .venv/bin/python -u "$t" 2>&1 | tail -1; done`；Expected: 每行 `FAILS: 0`
- [ ] **Step 5: 检查点**（不提交）：Swift 改了但不重编，记进最后交给 Ray 的清单。

---

### Task 6: 前端公共：消息零件、认出自己、真头像、图片比例、链接缩略图

**Files:**
- Create: `web/js/media.js`、`web/js/fit.js`、`tests/ui/unit/fit.test.mjs`
- Modify:
  - `web/js/history.js`：`linkify`、`highlight`、`mediaNode`、`mediaThumb`、`stickerImage`、`voicePlayer`、`fileLink`、`openMedia`、`linkGlyphSvg`、`EMOJI` 表搬进 `media.js`，这里改成 import；
  - `web/js/stream.js`、`web/js/core.js`、`web/js/sessions.js`、`web/style.css`；
  - `weexporter_web.py` 的 `ASSETS`（加 `/js/media.js`、`/js/fit.js`）。
- Test: `tests/ui/mock.js`、`tests/ui/check.cjs`（这时消息流还在 `#records`，检查加在 `records` 页里）、`tests/test_console.py`（资源检查）

**Interfaces:**
- Consumes: Task 2 的 `/api/me`、`/api/avatar`；Task 3 的 `media.width/height`、`thumb_url`、`k=thumb`。
- Produces:
  - `fit.js`（不碰 DOM）：
    - `fitImage(w: number, h: number) -> {width, height, crop}`：宽 ≥ 高时 `width = 220`、`height = max(60, round(220 * h / w))`；反过来同理。`crop` 是短边被抬到 60 了没有。
    - `fitSticker(w, h) -> {width, height}`：等比缩进 132×120，不放大。
    - `thumbToken(url: string) -> string`：UTF-8 的 base64url，去掉 `=`。
  - `core.js`：
    - `state.me = {id: "", name: ""}`；
    - `export const isSelf = (sender) => state.me.id !== "" && sender?.id === state.me.id`；
    - `avatarNode(name, kind = "", opts = {})` 的 `opts` 多一个 `id`：有 `id`、并且 `kind` 不是 `folder`、`all`、`filehelper` 时，在方块里叠一张 `<img class="wx-avatar-img" alt="" loading="lazy" decoding="async" src="/api/avatar?u=…">`，`error` 时把这张图删掉。
  - `sessions.js`：`loadSessions()` 同时 `api("me")`，结果写进 `state.me`；读失败时保持空串。`forgetSessions()` 把 `state.me` 也清回空串。读完照旧调 `onSessionsLoaded` 的回调。
  - `stream.js`：
    - 「自己发的」改用 `isSelf(m0.sender)`；
    - 头像：自己用 `state.me.id`；群里用 `sender.id`；单聊用 `chat.id`；
    - 缩略图：有 `media.width/height` 的，用 `fitImage` / `fitSticker` 在 `<img>` 上写好 `width`、`height`，`crop` 的加 `object-fit: cover`；
    - 链接卡片：有 `thumb_url` 的，右边放 `<img class="card-thumb">`（48×48，`src` 是 `/api/media?k=thumb&p=${thumbToken(url)}`），出错换回 `linkGlyphSvg()`。
    - 第一阶段 `#inbox-list .media-thumb img` 的 160px 规则只留给没有宽高的图。
  - 别处的 `avatarNode` 调用也传 `id`：`history.js` 的会话列表行（`username`）、`sessions.js` 的「选择会话」对话框行（`username`）、`group-editor.js` 的会话标签（标签存的就是 username）。

- [ ] **Step 1: 改假数据**（`mock.js`、`check.cjs`）
  - `mock.js`：
    - `SENDERS` 里自己改名「Ray」（id 还是 `wxid_me`）；加 `GET me → {id: "wxid_me", name: "Ray"}`；
    - 图片给四条：300×200、200×300、40×1200、没有宽高；视频一条 720×1280；
    - 链接两条：一条带 `thumb_url: "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0"`，一条不带；
    - 加一条 `sender: {id: "", name: ""}` 的系统消息；
    - 变体 `me-unknown`：`me` 给两个空串。
  - `check.cjs` 的 `media()`：`k=thumb` 回一张小 PNG；`/api/avatar?u=` 对 `wxid_zhang3`、`wxid_li4`、`wxid_me`、`123@chatroom` 回 PNG，对 `wxid_bad` 回 `b"xxxx"`（`image/png`），其余 404。
- [ ] **Step 2: 写测试（先红）**
  - `fit.test.mjs`：
    - `fitImage(300, 200)` → `{220, 147, false}`；`fitImage(200, 300)` → `{147, 220, false}`；
    - `fitImage(40, 1200)` → `{60, 220, true}`；`fitImage(1200, 40)` → `{220, 60, true}`；
    - `fitSticker(240, 240)` → `{120, 120}`；`fitSticker(60, 60)` → `{60, 60}`；
    - `thumbToken("https://mmbiz.qpic.cn/a?b=1")` 等于 node `Buffer.from(…).toString("base64url")` 的结果。
  - `check.cjs` 的 `records`：
    - 自己发的那块 `data-side="out"`，背景是 `--wx-bubble-self`，名字行里没有「Ray」；
    - `me-unknown` 变体下没有 `data-side="out"` 的块，系统消息不在右边（Review Focus 1）；
    - 头像：有图的 id 有 `img.wx-avatar-img`，并且 `naturalWidth > 0`；404 和坏数据的那几个没有 `img`，字母方块看得见；所有头像框都是 36×36（Review Focus 2）。在 `contacts` 页（这时还是第一阶段的历史页）检查：会话列表里 `李四` 那行有头像图；在 `monitor` 页打开组设置的「选择会话」对话框，同样检查一行；
    - 图片框：渲染完马上读（不等图加载），四张图分别是 220×147、147×220、60×220（`object-fit: cover`）、高 160；
    - 链接卡片：带 `thumb_url` 的有 48×48 的 `img.card-thumb`；不带的有 `.card-glyph`；变体 `thumb-404` 下带的那张也换成 `.card-glyph`（Review Focus 5）。
- [ ] **Step 3: 跑，确认失败** Run: `node --test tests/ui/unit/`；`node tests/ui/check.cjs --only records`；Expected: `fit.js` 找不到；页面检查 FAIL
- [ ] **Step 4: 实现** 按 Interfaces 写；先原样搬函数进 `media.js`，跑一遍 `--only records,contacts` 确认没搬坏，再改。
- [ ] **Step 5: 跑，确认通过** Run: `node --test tests/ui/unit/`（`# fail 0`）；四种模式 `node tests/ui/check.cjs --scheme <s> --width <w> --only records,contacts`；`test_console.py`
- [ ] **Step 6: 检查点**（不提交）

---

### Task 7: 会话页（原来的「联系人」页）

**Files:**
- Rename: `web/js/history.js` → `web/js/chats.js`（`git mv`），`ASSETS` 跟着改
- Modify:
  - `web/js/chats.js`：删掉解析文本行的那套（`buildHistoryMessageNodes`、`historyRowNode`、`buildHistoryFragment` 和它们用的正则）；改用 `/api/messages` 和只读消息流。
  - `web/js/stream.js`：只读模式。
  - `web/index.html`：`#contacts-view` 改名 `#chats-view`；`#contacts-back` 改名 `#chats-back`；删 `#history-more`；顶上加一行 `.wx-stream-edge`。
  - `web/js/routes.js`、`web/app.js`、`web/style.css`。
- Test: `tests/ui/unit/routes.test.mjs`、`tests/ui/mock.js`（`GET messages`）、`tests/ui/check.cjs`（`contacts` 页的检查改名 `chats`）

**Interfaces:**
- Consumes: Task 4 的 `/api/messages?at=` 和 `focus`；Task 6 的 `media.js`、`isSelf`。
- Produces:
  - `renderStream(container, items, opts)` 的 `opts` 多两个：
    - `readonly: boolean`：不画 `.unread-flag`、星、红感叹号、发送状态。悬停工具条只有「原文」（`blockUrl` 有值才有）；右键菜单是「复制」「原文」。
    - `search: string`：关键词高亮；不为空时，工具条和右键菜单多「看上下文」（`#chats?chat=<chat.id>&at=<timestamp>`）。
  - `chats.js`：
    - `export function openContext(chat: string, at: number)`：同现在，地址里带 `chat` 时由 `app.js` 调。
    - 读数据：`api("messages?" + new URLSearchParams({chat, keyword, start, end, type, offset, limit: "50", ...(at ? {at} : {})}))`。
    - 滚到离顶 200px 以内自动读更早的一页（`offset` 等于已加载的条数），拼在上面，眼前那条不动（`scrollTop = scrollHeight - before`）。
    - 空会话写「没有聊天记录」。
  - `routes.js`：
    - `CURRENT` 里的 `contacts` 换成 `chats`（`contacts` 在 Task 9 加回来）；
    - 带 `chat=` 的 `#contacts?…` → `#chats?…`；`#history…` → `#chats` 带上查询串；空的、不认识的 → `#chats`。
    - `#records…`、`#inbox…` 这时还照第一阶段的表（Task 8 改）。
  - `app.js`：`PAGES` 里 `contacts` 换成 `chats`；`route()` 在 `chats` 页带 `chat` 时调 `openContext`。侧栏原来的 `nav-contacts` 改名 `nav-chats`，`href="#chats"`，名字「会话」，用第一阶段「记录」的气泡图标，挪到第一个。侧栏最终的顺序和图标在 Task 9 定齐。
  - 默认地址：设置向导的「开始使用」（`#setup-start`）和 `app.js` 里写死的默认地址都改成 `#chats`。
  - `stream.js` 的「看上下文」改去 `#chats?chat=…&at=…`。

- [ ] **Step 1: 写测试（先红）**
  - `routes.test.mjs`：
    - `canonical("#contacts?chat=x&at=5") === "#chats?chat=x&at=5"`；
    - `canonical("#history?chat=x") === "#chats?chat=x"`；
    - `canonical("") === "#chats"`；`canonical("#nope") === "#chats"`；
    - `canonical("#chats?chat=x") === null`。
  - `mock.js`：`GET messages`，回复形状照 `weexporter_web.py` 的 `messages()`：`{schema, title, offset, count, has_more, messages}`，带 `at` 时多 `focus`。数据用 `fixture()` 里的会话，再给「产品群·汽车AI」造 120 条历史，够翻三页。
  - `check.cjs` 的 `chats`：
    - `#chats` 打开、点「产品群·汽车AI」，停在最底，自己的消息在右边；
    - 只读：没有 `.unread-flag`、`.wx-starred`、`.wx-failed`；悬停链接那块，工具条只有「原文」；右键菜单是 `["复制", "原文"]`；
    - 滚到顶：`window.__mock.queries.messages.at(-1).offset === 50`，消息数变 100，没有「加载更早」按钮；滚到读完后，顶上那行写「没有更早的了」；
    - 搜「J6P」：每块名字行是「会话名 · 发送人」，有 `mark`，悬停出「看上下文」；
    - `#chats?chat=123%40chatroom&at=<某条>`：那条有 `.focus`，并且在视口里；
    - 没有历史的会话写「没有聊天记录」；
    - `#contacts?chat=…`、`#history` 跳成 `#chats…`。
- [ ] **Step 2: 跑，确认失败** Run: `node --test tests/ui/unit/`；`node tests/ui/check.cjs --only chats`
- [ ] **Step 3: 实现** 按 Interfaces 写。
- [ ] **Step 4: 跑，确认通过** 四种模式 `--only chats,records,nav`；`node --test tests/ui/unit/`；`test_console.py`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 8: 记录并进监控页

**Files:**
- Modify:
  - `web/index.html`：删 `#records-view` 和 `nav-records`。`#rail-unread` 挪进 `nav-monitor`。`#monitor-view` 的右栏放三块：`#monitor-stream`（第一阶段记录页的右栏整块搬来，再改顶栏）、`#group-editor`、`#monitor-empty`。
  - `web/js/records.js`：只留消息流那半，左栏会话列表、「全部组 ▾」、只看有未读这些删掉。
  - `web/js/monitor.js`、`web/js/group-editor.js`、`web/js/routes.js`、`web/app.js`、`web/js/chats.js`（回去的链接）、`web/style.css`。
- Test: `tests/ui/unit/routes.test.mjs`、`tests/ui/mock.js`（`GET inbox-groups`）、`tests/ui/check.cjs`（`records` 页的检查并进 `monitor`，删掉 `records` 页）

**Interfaces:**
- Consumes: Task 4 的 `/api/inbox-groups`；`group-editor.js` 的 `openEditor`、`closeEditor`、`leaveOk`、`isDirty`。
- Produces:
  - `routes.js`（spec 3.1 剩下的几行）：
    - `#inbox`、`#records` → `#monitor`；
    - `#inbox/msg/<id>`、`#records/msg/<id>` → `#monitor/msg/<id>`；
    - `#inbox/<g>` → `#monitor/<g>`；`#inbox/<g>/settings` → `#monitor/<g>/settings`；
    - `#records/<chat>` → `#monitor?chat=<chat>`。
  - `monitor.js`：
    - `routeMonitor(rest: string, query: URLSearchParams, moveFocus = false)`。`rest` 的取值：`""` 是「全部」，`<gid>` 是组的消息，`<gid>/settings` 是组设置，`new` 是新建，`msg/<id>` 是通知；`query` 里的 `chat` 是会话筛选。
    - `export function loadSummaries()`：读 `/api/inbox-groups`，重画左栏。
    - 行的样子和排序、右键菜单照 spec 7.1。
  - `records.js`：
    - `export function showStream({group, chat, msg}, moveFocus = false)`：`group` 为 `""` 是「全部」，`chat` 为 `""` 是不筛；
    - `export function hideStream()`、`renderRecords()`、`init()`；
    - 顶栏元素：`#monitor-title`、`#monitor-sub`、`#monitor-chat-filter`（按钮，写「全部会话 ▾」或会话名）、`#records-view-seg`（全部 / 收藏）、`#records-read-all`、`#monitor-gear`（`href="#monitor/<gid>/settings"`，「全部」时隐藏）；
    - 暂停提示：`#monitor-paused`，里面的按钮 `#monitor-resume` 调 `group-run`；
    - 消息右键菜单多「标为未读」：`inbox-unread {ids: 这块的 id}`；
    - 通知那条找不到时弹「这条消息已经不在监控记录里了」。
  - `group-editor.js`：顶栏左边加 `<a id="g-to-stream">‹ 消息</a>`，指向 `#monitor/<gid>`，新建时隐藏。
  - `app.js`：
    - `PAGES` 去掉 `records`；`renderRun` 的目标照 spec 第 3 节：平时 `#monitor`，组出错 `#monitor/<gid>/settings`；
    - 侧栏「监控」记住上次的地址（不记 `new` 和 `msg/…`）；
    - 会话页的「返回」链接写「返回监控」，指向上次的监控地址。
  - 窄窗口：`#monitor-view` 的 `data-pane` 取 `list | stream | settings`，每层顶栏左边「返回」回上一层。

- [ ] **Step 1: 写测试（先红）**
  - `routes.test.mjs`：上面五行各一条。
  - `mock.js`：`GET inbox-groups`，形状同 Task 4。
  - `check.cjs` 的 `monitor`：
    - 第一阶段 `records` 页的检查全部搬过来，地址改成 `#monitor…`：各类消息、看到即已读、「N 条新消息」、往前读、通知定位、清理了的消息。
    - 左栏：
      - 「全部」置顶；组按最新消息倒序；
      - 暂停的组第二行灰色「已暂停」，出错的组红色写原因，没消息的组写「N 个会话 · 监控中」；
      - 未读胶囊和 mock 一致。
      - 右键组：「暂停监控」发 `group-run {running: false}`，「全部标为已读」发 `inbox-read {group}`，「组设置」去 `#monitor/<gid>/settings`；右键「全部」只有「全部标为已读」，发 `inbox-read {group: "all"}`。
    - 「全部会话 ▾」：列出组里的会话，带头像和未读；选一个，地址加 `?chat=`，`history.length` 不变，名字行只写发送人。
    - 「全部标为已读」：在组里发 `inbox-read {group}`，筛了会话的发 `{chat}`。
    - 消息右键「标为未读」发 `inbox-unread`，带这块的 id。
    - 齿轮去设置，「‹ 消息」回来；改了组名没保存就点「‹ 消息」，先出确认框。
    - 暂停的组有 `#monitor-paused`，点「开始监控」发 `group-run`。
    - 空组写 spec 7.2 的那句。
    - 390 宽：列表 → 消息 → 设置，三层各有「返回」。
- [ ] **Step 2: 跑，确认失败** Run: `node --test tests/ui/unit/`；`node tests/ui/check.cjs --only monitor`
- [ ] **Step 3: 实现** 按 Interfaces 写。组摘要在三个时候读：进页面时、`records.js` 刷新之后、标已读之后。第一阶段的轮询信号先不动，Task 10 再改。
- [ ] **Step 4: 跑，确认通过** 四种模式 `--only monitor,chats,nav`；`node --test tests/ui/unit/`；`test_console.py`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 9: 联系人页（新）和「加到监控组」

**Files:**
- Create: `web/js/contacts.js`；`ASSETS` 加它
- Modify:
  - `web/index.html`：新 `#contacts-view`，左栏 `#contact-search`、`#contact-list`，右栏 `#contact-card`、`#contact-empty`；侧栏照 spec 第 3 节定齐顺序和图标。
  - `web/app.js`、`web/js/routes.js`（`CURRENT` 加回 `contacts`）。
  - `web/js/group-editor.js`、`web/js/monitor.js`：传 `add`。
  - `web/js/chats.js`：会话行加右键菜单。
  - `web/style.css`。
- Test: `tests/ui/mock.js`（`GET contacts`、`GET contact`，变体 `many`）、`tests/ui/check.cjs`（`contacts` 页）

**Interfaces:**
- Consumes: Task 2 的 `/api/contacts`、`/api/contact`、`/api/avatar`；`menu.js` 的 `openMenu`。
- Produces:
  - `contacts.js`：
    - `routeContacts(rest: string, moveFocus = false)`：`rest` 是 URI 编码的微信号，空就是没选；
    - `renderContacts()`、`init()`；
    - `export function openAddToGroup(username: string, x: number, y: number, trigger: Element)`：组里已经有这个会话的打勾、`disabled`。选了组就去 `#monitor/<gid>/settings?add=<enc>`，选「新建监控组…」就去 `#monitor/new?add=<enc>`。
  - 分段收起的状态存 `localStorage["wx-contacts-open"]`，值是 `{"group": bool, "official": bool, "openim": bool}`，读写都包 `try/catch`，读不到当全收起。
  - 搜索匹配 `name`、`remark`、`nick`、`alias`、`pinyin`、`abbr`（都转小写），有字时不分段。
  - 好友列表 200 行一块，到底部再画下一块，和 `chats.js` 的会话列表同一种写法。
  - `group-editor.js`：
    - `openEditor(id, moveFocus = false, add = "")`：填好表单后，`add` 不在 `draft.chats` 里就加进去、重画标签、`setDirty(true)`；
    - 有 `add`、但这个组连续两次轮询都没有：弹「这个监控组已经不在了」，再 `location.replace("#monitor")`。
  - `app.js`：
    - `PAGES` 加回 `contacts`；
    - 地址里有 `add` 时，交给 `routeMonitor` 之后马上 `history.replaceState` 去掉 `add`；
    - 侧栏最终是 `nav-chats`、`nav-contacts`、`nav-monitor`、`nav-channels`、`nav-destinations`、`nav-settings`。
  - `chats.js`：会话行右键出「查看名片」（`#contacts/<username>`）和「加到监控组…」（`openAddToGroup`）；「全部会话」行没有右键菜单。

- [ ] **Step 1: 写测试（先红）**
  - `mock.js`：
    - 40 个联系人，覆盖各类别和 `#`，其中 `123@chatroom` 在组 g1 里；
    - `contact` 详情：一个群 45 人；
    - 变体 `many`：3000 个好友加 300 个群。
  - `check.cjs` 的 `contacts`：
    - 分段顺序：群聊、公众号、企业微信、A…Z、#。前三段默认收起；展开「群聊」后重载，还是展开的。
    - 字母小标题吸顶：滚动后 `getBoundingClientRect().top` 等于列表顶。
    - 搜「ajie」「aj」「阿杰」都找到 `wxid_a`。
    - 三种名片的字段和 spec 6.2 一致；群成员墙 40 个，写「还有 5 人」。
    - `123@chatroom` 的名片写「监控中 · 情报群」，组名是 `#monitor/g1` 的链接。
    - 「看聊天记录」去 `#chats?chat=…`。
    - 「加到监控组…」：
      - 选 g2：到 `#monitor/g2/settings`，`add` 已经从地址里去掉，会话标签里多了这个会话，`#g-save-state` 写「有改动未保存」；重载后标签里没有它。
      - 选已经有的 g1：菜单里那项是 `disabled`。
      - 选「新建监控组…」：新表单里已经有这个会话。
    - （Review Focus 4）
      - 选一个 mock 里刚删掉的组：弹提示、回到 `#monitor`。
      - 先在 g1 设置里改组名不保存，再去联系人页点「加到监控组…」选 g2：先出确认框，取消后还在联系人页。
    - 会话页右键会话行出这两项，「全部会话」行没有。
    - `many` 变体（Review Focus 3）：首屏 `#contact-list > li` ≤ 220，`window.__avatarHits ≤ 40`（`check.cjs` 在 `/api/avatar` 路由里计数），输入搜索词 300ms 内出结果。
    - 390 宽：列表和名片二选一，有「返回」。
- [ ] **Step 2: 跑，确认失败** Run: `node tests/ui/check.cjs --only contacts`
- [ ] **Step 3: 实现** 按 Interfaces 写。
- [ ] **Step 4: 跑，确认通过** 四种模式 `--only contacts,chats,monitor,nav`；`test_console.py`
- [ ] **Step 5: 检查点**（不提交）

---

### Task 10: 第一阶段留下的四个小毛病

**Files:**
- Create: `web/js/keyed.js`
- Modify: `web/js/stream.js`（`reconcileChildren` 搬去 `keyed.js` 再 import 回来）、`web/js/chats.js`、`web/js/contacts.js`、`web/js/monitor.js`、`web/js/records.js`、`web/index.html`、`web/style.css`；`ASSETS` 加 `/js/keyed.js`
- Test: `tests/ui/check.cjs`（`monitor`、`contacts`、`chats`）、`tests/ui/mock.js`（变体 `read-fails`）

**Interfaces:**
- Consumes: Task 4 的 `inbox_rev`、`chat_unread`。
- Produces:
  - `keyed.js`：
    - `export function reconcileChildren(container, desired)`：从 `stream.js` 原样搬来。
    - `export function keyedRows(container, items, keyOf, build, update)`：按 `keyOf(item)` 复用旧行；`build(item)` 造新行，`update(row, item)` 就地改旧行。重排前记下焦点在哪一行：那行还在就留着焦点；被删了就把焦点移到它下面一行，没有下面就移到上面一行。
  - 用 `keyedRows` 的地方：会话页列表、联系人列表、监控组列表。
  - `records.js`：
    - 轮询信号改成 `[state.view.inbox_rev, state.view.unread]`，加每 5 次轮询兜底一次。
    - `mark()` 回来后不再重读会话汇总和组摘要：按回复里的 `unread`、`chat_unread` 就地改左栏和下拉里的数；回复里 `chat_unread` 是 `{}`（按组标的）时才重读一次。
    - 看到即已读：连续 3 次标失败（`box.seenFails >= 3`）就停止自动标，显示 `#monitor-seen-paused`（「标已读失败，已暂停自动标记」加按钮 `#monitor-seen-retry`）。点重试、手动标成功一次、或者换了组或会话，`seenFails` 清零、恢复。
  - `style.css`：`#monitor-stream .wx-chat-head` 设 `container: monitor-head / inline-size`。宽度小于 480px 时藏 `#monitor-sub`；小于 420px 时 `#records-view-seg` 藏起来，出现「⋯」按钮 `#monitor-more`，点开的菜单里是「全部」「收藏」；组名一直单行省略。

- [ ] **Step 1: 写测试（先红）** `check.cjs`：
  - 焦点：
    - 键盘聚焦监控组列表第二行，让 mock 改它的未读数并触发一次轮询，`document.activeElement` 还是那行（`data-group` 相同）；
    - mock 删掉这个组，焦点落到原来的第三行；
    - 联系人列表、会话列表各一条同类检查。
  - 请求量：
    - 打开一个有 3 条未读的组，等到至少 1 次 `inbox-read`；之后 `__mock.gets["inbox-groups"]` 和 `gets["inbox-chats"]` 都没有增加；
    - mock 收进一条新消息（`inbox_rev + 1`），两次轮询内 `gets["inbox-groups"]` 正好加 1。
  - 失败上限：变体 `read-fails` 让 `inbox-read` 回 500。
    - 3 次失败后出 `#monitor-seen-paused`，之后 3 秒内没有新的 `inbox-read`；
    - 点重试，马上有 1 次。
  - 顶栏：窗口宽 500、515、530、780 时，`#monitor-stream .wx-chat-head` 的 `scrollWidth <= clientWidth`，每个工具按钮的矩形都在顶栏里；500 时 `#monitor-more` 看得见，`#records-view-seg` 看不见。
- [ ] **Step 2: 跑，确认失败** Run: `node tests/ui/check.cjs --only monitor,contacts,chats`
- [ ] **Step 3: 实现** 按 Interfaces 写。
- [ ] **Step 4: 跑，确认通过** 四种模式全部页面
- [ ] **Step 5: 检查点**（不提交）

---

### Task 11: 文案收尾、README、总闸、交给 Ray

**Files:**
- Modify: `web/index.html`、`web/js/*.js`（spec 第 8 节说的「记录」文案）、`README.md`（页面说明、侧栏；`wechat_inbox.py` 那行改成「监控记录」）
- Test: 全套

- [ ] **Step 1: 改文案** 用 `git grep -n '记录' -- web` 逐处过：说的是旧记录页的照 spec 第 8 节改，「下载记录」「转发记录」「结构化记录」这类留着。组没有目的地时写「不转发」。
- [ ] **Step 2: 总闸**
  - Run: `git grep -n -E 'records-view|nav-records|js/history\.js|"#records|"#inbox|"#history|routeRecords|收进「记录」|记录未读数|仅记录' -- web weexporter_web.py`；Expected: 只剩 `web/js/routes.js` 里的旧地址表
  - Run: `node --test tests/ui/unit/`；Expected: `# fail 0`
  - Run: `for s in light dark; do for w in 1280 390; do node tests/ui/check.cjs --scheme $s --width $w || echo "FAILED $s $w"; done; done`；Expected: 没有 `FAILED`，每次都是 `ERRORS: none`
  - Run: `for t in tests/test_*.py; do printf '%s ' "$t"; .venv/bin/python -u "$t" 2>&1 | tail -1; done`；Expected: 每行 `FAILS: 0`
- [ ] **Step 3: 交给 Ray**
  - 把四种模式下会话、联系人、监控三页的截图（`tests/ui/shots/`）发给他。
  - 请他在真 app 窗口里和微信并排看一遍：会话对「聊天」、联系人对「通讯录」，再看自己的消息、真头像、图片比例、链接缩略图。我看不到真窗口。
  - 告诉他 `app/WechatMonitor.swift` 改了一句文案，要重编 app 才生效，问他要不要跑 `app/build.sh`。
  - 等他说提交。
