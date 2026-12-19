// 控制台页面检查（只用于开发，不进发行包）：playwright-core 驱动本机 Chrome 打开测试页，逐页看样子和行为。
//
// 用法：node tests/ui/check.cjs [--scheme light|dark] [--width 1280|390] [--only 页名,…]
// 输出：每项一行 PASS / FAIL，报错一条一行 ERROR；最后两行 CHECKS: 通过/总数、ERRORS: none（有报错写条数）。
// 有 FAIL 或报错退出码 1。截图存 tests/ui/shots/<scheme>-<width>/<名字>.png。
//
// 测试页不起 HTTP 服务（沙箱连不上本机回环）：假域名 http://harness.test/ 的请求用 context.route 从仓库 web/ 读文件，
// 回应头和真控制台一样（带同一条 CSP）；/api/* 由 mock.js 接（addInitScript 注入，改写 window.fetch），
// <img>、<audio> 这类不走 fetch 的 /api/media、/api/avatar 在这里给假图、假语音、假头像。别的域名一律拦下、记成报错（控制台不该连外网）。
// 时钟冻结在台北 2026-12-16 10:00:00（Date 不走，定时器照走），时区 Asia/Taipei，colorScheme 照 --scheme。
//
// 加检查：写进 PAGES 里对应页的函数。每页是 async (page, t) => {}，在一个新标签页里跑；t(说明, 是否通过, 实际看到的) 记一条。
// 先 await go(page, "#地址") 载入；要换一份假数据就 go(page, "#地址", "变体名,…")（见 mock.js 的 VARIANTS）。
// 页面里的假数据、POST 记录：page.evaluate(() => window.__mock.db)、calls(page)。
const fs = require("fs");
const path = require("path");
const zlib = require("zlib");
const {chromium} = require(process.env.PLAYWRIGHT_CORE || "playwright-core");

const WEB = path.resolve(__dirname, "../../web");
const ORIGIN = "http://harness.test";
const NOW = "2026-12-16T10:00:00+08:00";  // mock.js 的 T0 也是这一刻

const opts = {scheme: "light", width: "1280", only: ""};
for (let i = 2; i < process.argv.length; i += 2) {
  const key = process.argv[i].replace(/^--/, "");
  if (!(key in opts) || process.argv[i + 1] === undefined) usage(`不认识的参数：${process.argv[i]}`);
  opts[key] = process.argv[i + 1];
}
if (!["light", "dark"].includes(opts.scheme)) usage("--scheme 只能是 light 或 dark");
const width = Number(opts.width);
if (!Number.isInteger(width) || width < 320) usage("--width 要写像素宽，如 1280、390");
const height = width < 760 ? 844 : 800;
const SHOTS = path.join(__dirname, "shots", `${opts.scheme}-${width}`);

function usage(why) {
  console.error(`${why}\n用法：node tests/ui/check.cjs [--scheme light|dark] [--width 1280|390] [--only 页名,…]`);
  process.exit(2);
}

/* ---------- 给页面检查用的小工具 ---------- */
// 每次都真的重新载入（只换 # 后面的 goto 不会重载，假接口的状态会留着）；等第一次 /api/state 回来、页面安静下来
async function go(page, hash = "", state = "") {
  await page.goto("about:blank");
  await page.goto(`${ORIGIN}/${state ? "?state=" + encodeURIComponent(state) : ""}${hash}`);
  // 最多等 3 秒：假接口没装上时不在这里抛，让后面的检查照实 FAIL、ERRORS 里列出原因
  await page.waitForFunction(() => window.__mock?.gets.state > 0, null, {timeout: 3000}).catch(() => {});
  await settle(page);
}

// 等页面安静：连着两帧没有没回来的假接口请求（第一轮重绘带出来的会话列表、收件箱……），字体就绪，图片都解码完
// （<img src=/api/media…> 不走 fetch，要单独等）。懒加载的只等露在眼前的：不在眼前的不会开始加载，decode() 会一直挂着
function settle(page) {
  return page.evaluate(async () => {
    const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
    for (let calm = 0, n = 0; calm < 2; n++) {
      if (n > 300) throw new Error("假接口的请求 5 秒还没停下来");
      await frame();
      calm = window.__mock?.pending ? 0 : calm + 1;
    }
    await document.fonts.ready;
    const inView = (img) => new Promise((resolve) => {
      const io = new IntersectionObserver(([entry]) => { io.disconnect(); resolve(entry.isIntersecting); });
      io.observe(img);
    });
    await Promise.all([...document.images].map(async (img) => {
      if (img.loading !== "lazy" || img.complete || await inView(img)) await img.decode().catch(() => {});
    }));
  });
}
const shot = (page, name) => page.screenshot({path: path.join(SHOTS, name + ".png")});
const calls = (page) => page.evaluate(() => window.__calls);

/* ---------- 各页的检查（后面的任务往对应的函数里加） ---------- */
// 页检查共用：在已载入的页里换地址（不重载；等 hashchange 处理完、假接口的请求回来、页面安静）、看现在在哪一页（地址、高亮的图标位、显示着的视图）、
// 等第一轮状态画完（记录上的未读角标出来了：和 renderRun、renderDestinations、renderSettingsLive 同一轮重绘）
const hop = async (page, hash) => {
  await page.evaluate((h) => new Promise((resolve) => {
    if (location.hash === h) return resolve();
    setTimeout(resolve, 2000);  // 没等到 hashchange 也别卡住，后面的检查照实 FAIL
    addEventListener("hashchange", () => setTimeout(resolve), {once: true});
    location.hash = h;
  }), hash);
  await settle(page);
};
const rendered = (page) => page.waitForFunction(() => !document.getElementById("rail-unread").hidden, null, {timeout: 3000}).catch(() => {});
// 窗口在不在前台：document.hasFocus 读 window.__focus（没设就用真的），每次载入前按最后一次 focusOn() 设好（监控页的看到即已读要分开测）
const focusOn = (page, on) => page.addInitScript((on) => { window.__focus = on; }, on);
const where = (page) => page.evaluate(() => ({
  hash: location.hash,
  current: [...document.querySelectorAll("#views > a")].filter((a) => a.getAttribute("aria-current") === "page").map((a) => a.id),
  shown: [...document.querySelectorAll("#console > [id$='-view']")].filter((v) => !v.hidden).map((v) => v.id),
}));
// 监控页的三段检查（PAGES.monitor 在同一个标签页里依次跑）：左栏和顶栏、消息流（第一阶段记录页的检查搬来）、组设置（第一阶段监控页的检查）
const MONITOR = {
  // 左栏：置顶「全部」+ 每个监控组一行（/api/inbox-groups：最新一条、未读数），右键菜单、搜索；右边消息流的顶栏（组名、小字、「全部会话 ▾」、全部标为已读、齿轮）、
  // 暂停提示、空组；齿轮去组设置、「‹ 消息」回来；侧栏「监控」记住上次的地址；窄窗口三层（列表 → 消息 → 设置）
  async list(page, t) {
    const narrow = width < 760;
    const enc = encodeURIComponent;
    // 左栏现在的样子：每行的组 id（「全部」是空串）、名字、时间、第二行的字和语气（paused 灰、error 红）、行尾未读数、是不是选中
    const rows = () => page.$$eval("#group-list .row-button", (links) => links.map((a) => ({gid: a.dataset.group, name: a.querySelector(".row-name")?.textContent,
      time: a.querySelector(".wx-row-time")?.textContent ?? "", sub: a.querySelector(".row-sub")?.textContent ?? "", tone: a.querySelector(".row-sub")?.dataset.tone ?? "",
      unread: a.querySelector(".wx-unread")?.textContent ?? "", current: a.getAttribute("aria-current") === "true"})));
    const byGid = (list) => Object.fromEntries(list.map((r) => [r.gid, r]));
    const listed = () => page.waitForFunction(() => document.querySelectorAll("#group-list .row-button").length > 1, null, {timeout: 3000}).catch(() => {});
    const menu = () => page.$$eval(".wx-menu [role^=menuitem]", (items) => items.map((b) => b.textContent.trim()));
    const pick = async (role, name) => {
      await page.locator(".wx-menu").getByRole(role, {name, exact: true}).click();
      await settle(page);
    };
    const lastCall = async (p) => {
      await page.waitForFunction((x) => window.__calls.at(-1)?.path === x, p, {timeout: 3000}).catch(() => {});
      await settle(page);
      return (await calls(page)).at(-1);
    };
    const landed = async (hash) => {
      await page.waitForFunction((h) => location.hash === h, hash, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    const row = (gid) => `#group-list [data-group="${gid}"]`;
    const paint = (prop, value) => page.evaluate(([p, v]) => {
      const probe = document.createElement("i");
      probe.style[p] = v;
      document.body.append(probe);
      const got = getComputedStyle(probe)[p];
      probe.remove();
      return got;
    }, [prop, value]);
    // 右边现在显示哪层、各块有多宽（0 = 藏着）；窄窗口的「返回」、组设置的「‹ 消息」
    const panes = () => page.evaluate(() => {
      const w = (node) => (node ? node.getBoundingClientRect().width : 0);
      return {pane: document.getElementById("monitor-view").dataset.pane, list: w(document.querySelector("#monitor-view > .wx-list-col")),
        stream: w(document.getElementById("monitor-stream")), editor: w(document.getElementById("group-editor")), back: w(document.getElementById("monitor-back")),
        gBack: w(document.getElementById("g-back")), toStream: w(document.getElementById("g-to-stream"))};
    });
    // 消息流顶栏：标题、小字、「全部会话 ▾」上的字、齿轮（看得见才给地址）、暂停提示
    const head = () => page.evaluate(() => {
      const shown = (id) => document.getElementById(id)?.checkVisibility() ?? false;
      return {title: document.getElementById("monitor-title").textContent, sub: document.getElementById("monitor-sub").textContent, subShown: shown("monitor-sub"),
        filter: document.getElementById("monitor-chat-filter").textContent.trim(), gear: shown("monitor-gear") ? document.getElementById("monitor-gear").getAttribute("href") : null,
        paused: shown("monitor-paused") ? document.getElementById("monitor-paused").textContent.replace(/\s+/g, " ").trim() : ""};
    });
    // 照假数据自己算左栏：「全部」置顶；组按最新一条倒序，没收过消息的按建组先后排在最后；未读数（> 99 写 99+，没有不出）
    const want = () => page.evaluate(() => {
      const {db} = window.__mock;
      const newest = (g) => Math.max(-Infinity, ...db.messages.filter((m) => m.groups.includes(g)).map((m) => m.timestamp));
      const count = (g) => db.messages.filter((m) => !m.read && (!g || m.groups.includes(g))).length;
      const cap = (n) => (n > 99 ? "99+" : n ? String(n) : "");
      const order = db.groups.map((g, i) => ({g, i, ts: newest(g.id)})).sort((a, b) => b.ts - a.ts || a.i - b.i);
      return [{gid: "", name: "全部", unread: cap(count(""))}, ...order.map(({g}) => ({gid: g.id, name: g.name, unread: cap(count(g.id))}))];
    });
    const same = (list, exp) => JSON.stringify(list.map(({gid, name, unread}) => ({gid, name, unread}))) === JSON.stringify(exp);
    const subColor = (gid) => page.$eval(row(gid) + " .row-sub", (n) => getComputedStyle(n).color);

    /* 打开 #monitor：「全部」置顶、选中；组按最新一条倒序；右边（宽窗口）是「全部」的消息 */
    await go(page, "#monitor");
    await rendered(page);
    await listed();
    const [gray, red, accent] = [await paint("color", "var(--wx-text-3)"), await paint("color", "var(--wx-red)"), await paint("backgroundColor", "var(--wx-accent)")];
    let list = await rows();
    let exp = await want();
    t("左栏第一行是「全部」，其后每个监控组一行，按最新一条倒序（情报群、供应链、随手记，不是配置里的顺序）；行尾未读数和假数据一致",
      same(list, exp) && list.map((r) => r.gid).join() === ",g1,g3,g2", {got: list, want: exp});
    const at = await where(page);
    const p0 = await panes();
    t(narrow ? "#monitor（窄窗口）：只有「监控」高亮，只见列表，「全部」那行选中" : "#monitor（宽窗口）：只有「监控」高亮，「全部」那行选中，右边是「全部」的消息（不再自动选第一个组）",
      at.hash === "#monitor" && at.current.join() === "nav-monitor" && at.shown.join() === "monitor-view" && list[0]?.current && list.slice(1).every((r) => !r.current)
      && (narrow ? p0.pane === "list" && p0.stream === 0 : p0.stream > 0 && p0.editor === 0 && (await head()).title === "全部"), {at, p0, list});
    let by = byGid(list);
    t("第二行：「全部」和组写最新一条「会话名：内容」（名字空的会话写会话 id），暂停的组（供应链）写「已暂停」",
      by[""]?.sub === "产品群·汽车AI：这篇讲端到端的值得看 https://mp.weixin.qq.com/s/abcDEF123" && by.g1?.sub === by[""].sub && by.g1.tone === ""
      && by.g2?.sub === "456@chatroom：群名没设，消息照常收" && by.g3?.sub === "已暂停" && by.g3.tone === "paused", by);
    const pausedInk = await subColor("g3");
    t("「已暂停」是灰字（--wx-text-3）", pausedInk === gray, {pausedInk, gray});
    t("时间（台北）：今天写时分（全部、情报群 09:59，供应链 09:00，随手记 08:30）", by[""]?.time === "09:59" && by.g1?.time === "09:59" && by.g3?.time === "09:00" && by.g2?.time === "08:30", by);
    const look = await page.evaluate(() => {
      const face = (gid) => document.querySelector(`#group-list [data-group="${gid}"] .wx-avatar`);
      return {all: {folder: face("").classList.contains("folder"), hue: face("").dataset.hue, img: Boolean(face("").querySelector("img"))},
        groups: [...document.querySelectorAll('#group-list [data-group]:not([data-group=""]) .wx-avatar')].map((a) => a.classList.contains("folder") && !a.querySelector("img")),
        onAvatar: document.querySelectorAll("#group-list .wx-avatar-badge").length, capsules: document.querySelectorAll("#group-list .wx-unread").length,
        atEnd: [...document.querySelectorAll("#group-list .wx-unread")].every((u) => u.parentElement.matches(".wx-row-bottom")
          && u.closest(".row-button").getBoundingClientRect().right - u.getBoundingClientRect().right < 16)};
    });
    t("头像：「全部」是绿底文件夹图标（同第一阶段），组是浅色底文件夹，都不取真头像；未读数只在行尾（.wx-unread），头像上没有角标",
      !look.all.folder && look.all.hue === "0" && !look.all.img && look.groups.length === 3 && look.groups.every(Boolean) && look.onAvatar === 0 && look.capsules === 4 && look.atEnd, look);
    // 整页的 id 不重复（重了 byId 只拿到第一个，另一处的脚本就接到别人的元素上）
    const dupIds = await page.evaluate(() => {
      const seen = new Set(), dup = new Set();
      for (const node of document.querySelectorAll("[id]")) (seen.has(node.id) ? dup : seen).add(node.id);
      return [...dup];
    });
    t("整页没有重复的 id", dupIds.length === 0, dupIds);
    const runTo = await page.getAttribute("#run-state", "href");
    t("侧栏状态点平时去 #monitor（第一阶段是 #records）", runTo === "#monitor", runTo);
    await shot(page, "monitor-groups");

    /* 「全部」和各组的顶栏 */
    if (narrow) {
      await page.click(row(""));
      await settle(page);
    }
    let h = await head();
    t("「全部」的顶栏：标题「全部」、小字「5 个会话 · 发到 我的机器人、研究库、本机拉取」（所有组合起来）、按钮「全部会话」、没有齿轮、没有暂停提示",
      h.title === "全部" && h.sub === "5 个会话 · 发到 我的机器人、研究库、本机拉取" && (narrow || h.subShown) && h.filter === "全部会话" && h.gear === null && !h.paused, h);
    // 点一行：地址、选中（绿底）、右边只有这个组的消息
    if (narrow) {
      await page.click("#monitor-back");
      await settle(page);
    }
    await page.click(row("g1"));
    await landed("#monitor/g1");
    const picked = await page.evaluate((sel) => ({current: [...document.querySelectorAll('#group-list [aria-current="true"]')].map((a) => a.dataset.group),
      bg: getComputedStyle(document.querySelector(sel)).backgroundColor, ids: [...document.querySelectorAll("#inbox-list li.msg")].flatMap((li) => li.dataset.ids.split(" "))}), row("g1"));
    const inG1 = await page.evaluate(() => window.__mock.db.messages.filter((m) => m.groups.includes("g1")).map((m) => m.id));
    h = await head();
    t("点「情报群」：地址 #monitor/g1，只有这一行选中、整行绿底（--wx-accent），右边只有这个组的消息",
      picked.current.join() === "g1" && picked.bg === accent && picked.ids.length > 0 && picked.ids.every((id) => inG1.includes(id)), {picked, accent});
    t("组的顶栏：标题是组名，小字「3 个会话 · 发到 我的机器人、研究库」，按钮「全部会话」，齿轮去 #monitor/g1/settings，没有暂停提示",
      h.title === "情报群" && h.sub === "3 个会话 · 发到 我的机器人、研究库" && (narrow || h.subShown) && h.filter === "全部会话" && h.gear === "#monitor/g1/settings" && !h.paused, h);
    const tools = await page.$$eval("#monitor-stream .wx-head-tools > *", (nodes) => nodes.filter((n) => n.checkVisibility()).map((n) => n.id));
    // 窄窗口（390）顶栏不到 420px：「全部 / 收藏」收进「⋯」（spec 10.4）
    t(narrow ? "顶栏右边依次是「全部会话 ▾」、「⋯」（「全部 / 收藏」收在里面）、「全部标为已读」、齿轮" : "顶栏右边依次是「全部会话 ▾」、「全部 / 收藏」、「全部标为已读」、齿轮",
      JSON.stringify(tools) === JSON.stringify(["monitor-chat-filter", narrow ? "monitor-more" : "records-view-seg", "records-read-all", "monitor-gear"]), tools);
    const names = await page.evaluate(() => {
      const li = document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1019"]');
      return li?.querySelector(".wx-msg-name")?.textContent ?? null;
    });
    t("组里的名字行写「会话名 · 发送人」", names === "产品群·汽车AI · 李四", names);
    await hop(page, "#monitor/g2");
    h = await head();
    t("随手记的小字：「2 个会话 · 发到 本机拉取」", h.title === "随手记" && h.sub === "2 个会话 · 发到 本机拉取", h);

    /* 暂停的组（供应链）：顶栏下面一条细提示，点「开始监控」发 group-run；不转发的组小字写「不转发」 */
    await hop(page, "#monitor/g3");
    h = await head();
    t("暂停的组（供应链）：消息流顶上「这个组已暂停，新消息不会收进来」和「开始监控」；没有目的地，小字写「1 个会话 · 不转发」",
      h.paused === "这个组已暂停，新消息不会收进来 开始监控" && h.sub === "1 个会话 · 不转发", h);
    await shot(page, "monitor-paused");
    await page.click("#monitor-resume");
    let call = await lastCall("/api/group-run");
    await page.waitForFunction(() => !document.getElementById("monitor-paused").checkVisibility(), null, {timeout: 3000}).catch(() => {});
    by = byGid(await rows());
    t("点「开始监控」：发 group-run {id: g3, running: true}，提示收起，左栏这一行不再写「已暂停」",
      JSON.stringify(call?.body) === JSON.stringify({id: "g3", running: true}) && !(await head()).paused && by.g3?.sub === "李四：[文件] Q3 财报.pdf（1.5 MB）" && by.g3.tone === "", {call, row: by.g3});

    /* 「全部会话 ▾」：打开时才读这个组的会话，带头像和未读；选一个只看这个会话（地址加 ?chat=，不进历史） */
    await go(page, "#monitor/g1");
    await rendered(page);
    const chatsRead = () => page.evaluate(() => (window.__mock.queries["inbox-chats"] ?? []).map((q) => q.group ?? null));
    const before = await chatsRead();
    await page.click("#monitor-chat-filter");
    await page.waitForFunction(() => document.querySelector(".wx-menu [data-key]"), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const items = () => page.$$eval(".wx-menu [role=menuitemradio]", (bs) => bs.map((b) => ({key: b.dataset.key, name: b.querySelector(".wx-menu-text")?.textContent,
      on: b.getAttribute("aria-checked") === "true", unread: b.querySelector(".wx-unread")?.textContent ?? "", face: Boolean(b.querySelector(".wx-avatar")),
      img: b.querySelector(".wx-avatar-img")?.getAttribute("src") ?? null})));
    let opts = await items();
    const after = await chatsRead();
    t("「全部会话 ▾」：打开之前没读过会话（GET inbox-chats 0 次），打开时读一次 inbox-chats?group=g1",
      before.length === 0 && JSON.stringify(after) === JSON.stringify(["g1"]), {before, after});
    t("下拉第一项「全部会话」（选中），其后是这个组的会话（按最新一条倒序），每项有头像、有未读的写未读数；李四有真头像，「全部会话」没有",
      JSON.stringify(opts.map((o) => [o.key, o.name, o.on, o.unread])) === JSON.stringify([["", "全部会话", true, ""], ["123@chatroom", "产品群·汽车AI", false, "4"],
        ["789@chatroom", "算力观察", false, "2"], ["wxid_li4", "李四", false, "2"]]) && opts.every((o) => o.face) && opts[0].img === null
      && opts[3].img === "/api/avatar?u=wxid_li4", opts);
    await shot(page, "monitor-chat-filter");
    const depth = await page.evaluate(() => history.length);
    await page.click('.wx-menu [data-key="123@chatroom"]');
    await landed("#monitor/g1?chat=" + enc("123@chatroom"));
    const solo = await page.evaluate(() => ({depth: history.length, filter: document.getElementById("monitor-chat-filter").textContent.trim(),
      title: document.getElementById("monitor-title").textContent, blocks: [...document.querySelectorAll("#inbox-list li.msg")].map((li) => ({ids: li.dataset.ids,
        name: li.querySelector(".wx-msg-name")?.textContent ?? null}))}));
    const mocked = await page.evaluate(() => Object.fromEntries(window.__mock.db.messages.map((m) => [m.id, {chat: m.chat.id, sender: m.sender.name, self: m.sender.id === window.__mock.db.me.id}])));
    t("选「产品群·汽车AI」：地址 #monitor/g1?chat=123%40chatroom（history.length 不变），按钮写会话名、标题还是组名，只剩这个会话的消息",
      solo.depth === depth && solo.filter === "产品群·汽车AI" && solo.title === "情报群" && solo.blocks.length === 6 && solo.blocks.every((b) => mocked[b.ids]?.chat === "123@chatroom"), solo);
    t("筛到一个会话：名字行只写发送人，自己发的不写", solo.blocks.every((b) => b.name === (mocked[b.ids].self ? null : mocked[b.ids].sender)), solo.blocks);
    // 「全部标为已读」：筛了会话的只标这个会话
    await page.click("#records-read-all");
    call = await lastCall("/api/inbox-read");
    t("筛着会话点「全部标为已读」：发 inbox-read {chat}", JSON.stringify(call?.body) === JSON.stringify({chat: "123@chatroom"}), call);
    await page.click("#monitor-chat-filter");
    await page.waitForFunction(() => document.querySelector(".wx-menu [data-key]"), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    opts = await items();
    t("再打开：选中的是「产品群·汽车AI」，它的未读数没了", opts.find((o) => o.on)?.key === "123@chatroom" && opts.find((o) => o.key === "123@chatroom")?.unread === "", opts);
    await page.click('.wx-menu [data-key=""]');
    await landed("#monitor/g1");
    const whole = await page.evaluate(() => ({depth: history.length, filter: document.getElementById("monitor-chat-filter").textContent.trim()}));
    t("选「全部会话」：回到 #monitor/g1（history.length 还是不变），按钮写「全部会话」", whole.depth === depth && whole.filter === "全部会话", whole);
    await page.click("#records-read-all");
    call = await lastCall("/api/inbox-read");
    by = byGid(await rows());
    t("组里点「全部标为已读」：发 inbox-read {group: \"g1\"}，左栏情报群没有未读数了", JSON.stringify(call?.body) === JSON.stringify({group: "g1"}) && by.g1?.unread === "", {call, row: by.g1});

    /* 消息右键「标为未读」：发 inbox-unread {ids: 这块的 id}，这块回到未读，左栏的数跟着 +1；还没读的块没有这一项 */
    await page.click('#inbox-list li.msg[data-ids~="123@chatroom:1019"] .wx-msg-name', {button: "right"});
    const readMenu = await menu();
    await pick("menuitem", "标为未读");
    call = await lastCall("/api/inbox-unread");
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .wx-unread')?.textContent === "1", null, {timeout: 3000}).catch(() => {});
    const flagged = await page.evaluate(() => document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1019"]')?.dataset.unread);
    by = byGid(await rows());
    t("消息右键（读过的那块）：菜单最后一项「标为未读」，点了发 inbox-unread {ids: [\"123@chatroom:1019\"]}，这块 data-unread 变 true，左栏情报群写 1",
      readMenu.at(-1) === "标为未读" && JSON.stringify(call?.body) === JSON.stringify({ids: ["123@chatroom:1019"]}) && flagged === "true" && by.g1?.unread === "1", {readMenu, call, flagged, row: by.g1});
    await page.click('#inbox-list li.msg[data-ids~="123@chatroom:1019"] .wx-msg-name', {button: "right"});
    const unreadMenu = await menu();
    await page.keyboard.press("Escape");
    t("还没读的块右键：没有「标为未读」", unreadMenu.length > 0 && !unreadMenu.includes("标为未读"), unreadMenu);

    /* 「全部」里筛着会话（通知点进来就落在这个地址），在「全部会话 ▾」里选回「全部会话」：还留在「全部」的消息里（窄窗口不回列表） */
    await go(page, "#monitor?chat=" + enc("123@chatroom"));
    await rendered(page);
    await page.click("#monitor-chat-filter");
    await page.waitForFunction(() => document.querySelector(".wx-menu [data-key]"), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    await page.click('.wx-menu [data-key=""]');
    await landed("#monitor");
    const cleared = {...await panes(), ...await head(), hash: (await where(page)).hash};
    t("「全部」里筛着会话，选回「全部会话」：地址 #monitor，还在「全部」的消息里" + (narrow ? "（窄窗口 data-pane=stream，不回列表）" : ""),
      cleared.hash === "#monitor" && cleared.stream > 0 && cleared.title === "全部" && cleared.filter === "全部会话" && (!narrow || (cleared.pane === "stream" && cleared.list === 0)), cleared);

    /* 会话多的「全部会话 ▾」（many-chats：47 项，比窗口高得多）：菜单不出窗口、自己滚；按 End 焦点到最后一项，它在菜单看得见的地方 */
    await go(page, "#monitor", "many-chats");
    await rendered(page);
    if (narrow) {
      await page.click(row(""));
      await settle(page);
    }
    await page.click("#monitor-chat-filter");
    await page.waitForFunction(() => document.querySelector(".wx-menu [data-key]"), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    // 菜单的框、能不能滚，焦点在哪一项、它在不在菜单看得见的那一截里（菜单和窗口重叠的那段）
    const tall = () => page.evaluate(() => {
      const node = document.querySelector(".wx-menu"), r = node.getBoundingClientRect(), item = document.activeElement, f = item?.getBoundingClientRect();
      return {items: node.querySelectorAll("[role=menuitemradio]").length, top: Math.round(r.top), bottom: Math.round(r.bottom), viewport: innerHeight,
        scrolls: node.scrollHeight > node.clientHeight + 1 && ["auto", "scroll"].includes(getComputedStyle(node).overflowY),
        focus: item?.dataset.key ?? null, last: [...node.querySelectorAll("[data-key]")].at(-1)?.dataset.key,
        inView: Boolean(f) && node.contains(item) && f.top >= Math.max(0, r.top) - 0.5 && f.bottom <= Math.min(innerHeight, r.bottom) + 0.5};
    });
    const opened = await tall();
    t("会话多的「全部会话 ▾」（47 项）：菜单整个在窗口里（上沿 ≥ 0、下沿 ≤ 窗口高），比窗口高的部分在菜单里滚",
      opened.items === 47 && opened.top >= 0 && opened.bottom <= opened.viewport && opened.scrolls, opened);
    await page.keyboard.press("End");
    const atEnd = await tall();
    await page.keyboard.press("Home");
    const atHome = await tall();
    t("  按 End：焦点到最后一项（5039@chatroom），它滚进了菜单看得见的地方；按 Home 回到第一项，也看得见",
      atEnd.focus === atEnd.last && atEnd.last === "5039@chatroom" && atEnd.inView && atHome.focus === "" && atHome.inView, {atEnd, atHome});
    await shot(page, "monitor-chat-filter-many");
    await page.keyboard.press("Escape");
    await go(page, "#monitor/g1");
    await rendered(page);

    /* 齿轮去组设置，「‹ 消息」回来（窄窗口是「返回」）；改了没保存就点，先问 */
    const stub = (answer) => page.evaluate((a) => { window.__confirms = []; window.confirm = (m) => { window.__confirms.push(m); return a; }; }, answer);
    const toStream = narrow ? "#g-back" : "#g-to-stream";
    await page.click("#monitor-gear");
    await landed("#monitor/g1/settings");
    let p = await panes();
    const gear = {title: await page.locator("#g-title").textContent(), to: await page.getAttribute("#g-to-stream", "href"), ...p};
    t("点齿轮：去 #monitor/g1/settings，右边换成这个组的设置（消息流收起）；" + (narrow ? "顶栏左边是「返回」" : "顶栏左边「‹ 消息」指回 #monitor/g1"),
      gear.title === "情报群" && p.editor > 0 && p.stream === 0 && (narrow ? p.pane === "settings" && p.gBack > 0 && p.toStream === 0 : p.toStream > 0 && gear.to === "#monitor/g1" && p.gBack === 0), gear);
    await page.click(toStream);
    await landed("#monitor/g1");
    p = await panes();
    t(`点「${narrow ? "返回" : "‹ 消息"}」：回到 #monitor/g1，右边是消息`, p.stream > 0 && p.editor === 0, p);
    await page.click("#monitor-gear");
    await landed("#monitor/g1/settings");
    await stub(false);
    const pill = () => page.evaluate(() => {
      const s = document.getElementById("g-status"), r = s.getBoundingClientRect();
      return {text: s.textContent.trim(), w: r.width, h: r.height};
    });
    const cleanHead = await pill();
    await page.fill("#g-name", "情报群改");
    const dirtyHead = await pill();
    await page.click(toStream);
    await settle(page);
    const kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms}));
    t("改了组名：组名旁写「未保存」，看得见" + (narrow ? "（窄窗口平时不写「监控中 · 每 N 秒」，「未保存」照写）" : "") + "；没保存就点回消息，先出确认框，取消后还在设置、改动还在",
      dirtyHead.text === "未保存" && dirtyHead.w > 0 && dirtyHead.h > 0 && (narrow ? cleanHead.w === 0 : cleanHead.w > 0 && cleanHead.text.startsWith("监控中"))
      && kept.confirms.length === 1 && kept.confirms[0].includes("还没保存") && kept.hash === "#monitor/g1/settings" && kept.name === "情报群改", {cleanHead, dirtyHead, kept});
    await stub(true);
    await page.click(toStream);
    await landed("#monitor/g1");
    t("确认放弃修改：回到消息", (await panes()).stream > 0, await where(page));
    await hop(page, "#monitor/new");
    p = await panes();
    t("新建（#monitor/new）：没有「‹ 消息」" + (narrow ? "，「返回」回列表" : ""), p.toStream === 0 && (!narrow || p.gBack > 0), p);
    if (narrow) {
      await page.click("#g-back");
      await landed("#monitor");
      t("窄窗口：新建的「返回」回到列表 #monitor", (await panes()).pane === "list", await panes());
    }

    /* 右键组：全部标为已读、暂停监控 / 开始监控、组设置；右键「全部」只有全部标为已读。键盘、Esc、点外面 */
    await go(page, "#monitor");
    await rendered(page);
    await listed();
    await page.click(row("g1"), {button: "right"});
    t("右键在监控的组（情报群）：全部标为已读、暂停监控、组设置", JSON.stringify(await menu()) === JSON.stringify(["全部标为已读", "暂停监控", "组设置"]), await menu());
    await shot(page, "monitor-group-menu");
    const focused = () => page.evaluate(() => (document.activeElement?.closest(".wx-menu") ? document.activeElement.textContent
      : document.activeElement?.dataset?.group ?? document.activeElement?.tagName));
    const walk = [await focused()];
    for (const key of ["ArrowDown", "End", "ArrowDown", "ArrowUp", "Home"]) {
      await page.keyboard.press(key);
      walk.push(await focused());
    }
    t("菜单键盘：打开时在第一项；↓ 下一项、End 最后一项、最后一项再 ↓ 绕回第一项、第一项 ↑ 绕到最后一项、Home 第一项",
      JSON.stringify(walk) === JSON.stringify(["全部标为已读", "暂停监控", "组设置", "全部标为已读", "组设置", "全部标为已读"]), walk);
    await page.keyboard.press("Escape");
    const escaped = {open: (await menu()).length, focus: await focused()};
    t("菜单键盘：Esc 关掉菜单，焦点回到右键的那一行", escaped.open === 0 && escaped.focus === "g1", escaped);
    await page.click(row("g3"), {button: "right"});
    t("右键暂停的组（供应链）：第二项是「开始监控」", JSON.stringify(await menu()) === JSON.stringify(["全部标为已读", "开始监控", "组设置"]), await menu());
    await page.mouse.click(5, 5);
    t("点菜单外面，菜单关掉", (await menu()).length === 0, await menu());
    await page.click(row("g1"), {button: "right"});
    await pick("menuitem", "暂停监控");
    call = await lastCall("/api/group-run");
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .row-sub')?.textContent === "已暂停", null, {timeout: 3000}).catch(() => {});
    by = byGid(await rows());
    t("右键情报群「暂停监控」：发 group-run {id: g1, running: false}，这一行写「已暂停」", JSON.stringify(call?.body) === JSON.stringify({id: "g1", running: false})
      && by.g1?.sub === "已暂停" && by.g1.tone === "paused", {call, row: by.g1});
    await page.click(row("g2"), {button: "right"});
    await pick("menuitem", "全部标为已读");
    call = await lastCall("/api/inbox-read");
    list = await rows();
    by = byGid(list);
    t("右键随手记「全部标为已读」：发 inbox-read {group: \"g2\"}，只清这个组（随手记没有数了，情报群还有）",
      JSON.stringify(call?.body) === JSON.stringify({group: "g2"}) && by.g2?.unread === "" && by.g1?.unread !== "" && same(list, await want()), {call, list});
    await page.click(row(""), {button: "right"});
    t("右键「全部」：只有「全部标为已读」", JSON.stringify(await menu()) === JSON.stringify(["全部标为已读"]), await menu());
    await pick("menuitem", "全部标为已读");
    call = await lastCall("/api/inbox-read");
    list = await rows();
    t("「全部」→「全部标为已读」：发 inbox-read {group: \"all\"}，左栏没有未读数了", JSON.stringify(call?.body) === JSON.stringify({group: "all"}) && list.every((r) => r.unread === ""), {call, list});
    await page.click(row("g3"), {button: "right"});
    await pick("menuitem", "组设置");
    await landed("#monitor/g3/settings");
    t("右键「组设置」：去 #monitor/g3/settings", (await where(page)).hash === "#monitor/g3/settings" && (await page.locator("#g-title").textContent()) === "供应链", await where(page));

    /* 列表重画不丢键盘焦点（spec 10.1，按 key 对账）：焦点在第二行（情报群），别处读掉一条、轮询后左栏重画，焦点还在那一行（同一个元素）；
       这个组被删掉，焦点落到原来的第三行（供应链） */
    await go(page, "#monitor");
    await rendered(page);
    await listed();
    await page.focus(row("g1"));
    const rowHeld = await page.evaluate(() => {
      window.__row = document.activeElement;
      return {focus: document.activeElement?.dataset?.group, second: document.querySelectorAll("#group-list .row-button")[1]?.dataset.group,
        third: document.querySelectorAll("#group-list .row-button")[2]?.dataset.group};
    });
    await page.evaluate(() => { window.__mock.db.messages.find((m) => m.id === "123@chatroom:1031").read = true; });
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .wx-unread')?.textContent === "7", null, {timeout: 6000}).catch(() => {});
    const rowKept = await page.evaluate(() => ({focus: document.activeElement?.dataset?.group ?? document.activeElement?.tagName, same: document.activeElement === window.__row,
      unread: document.querySelector('#group-list [data-group="g1"] .wx-unread')?.textContent ?? ""}));
    t("键盘焦点在第二行（情报群），别处读掉一条、轮询后左栏重画：情报群写 7，焦点还在这一行（同一个元素，没有被换掉）",
      rowHeld.focus === "g1" && rowHeld.second === "g1" && rowKept.unread === "7" && rowKept.focus === "g1" && rowKept.same, {rowHeld, rowKept});
    await page.evaluate(() => { window.__mock.db.groups = window.__mock.db.groups.filter((g) => g.id !== "g1"); });
    await page.waitForFunction(() => !document.querySelector('#group-list [data-group="g1"]'), null, {timeout: 6000}).catch(() => {});
    const rowMoved = await page.evaluate(() => ({focus: document.activeElement?.dataset?.group ?? document.activeElement?.tagName,
      rows: [...document.querySelectorAll("#group-list .row-button")].map((a) => a.dataset.group)}));
    t("情报群被删掉：焦点落到原来的第三行（供应链）", rowHeld.third === "g3" && rowMoved.focus === "g3" && !rowMoved.rows.includes("g1"), {rowHeld, rowMoved});

    /* 搜索框：按组名筛（「全部」不含这几个字也藏起来） */
    await go(page, "#monitor");
    await listed();
    await page.fill("#group-search", "供应");
    await page.waitForFunction(() => document.querySelectorAll("#group-list .row-button").length === 1, null, {timeout: 3000}).catch(() => {});
    const searched = (await rows()).map((r) => r.gid);
    await page.fill("#group-search", "");
    await page.waitForFunction(() => document.querySelectorAll("#group-list .row-button").length === 4, null, {timeout: 3000}).catch(() => {});
    t("搜索「供应」：只剩「供应链」；清空后都回来", JSON.stringify(searched) === JSON.stringify(["g3"]) && (await rows()).length === 4, searched);

    /* 没收过消息的组：排在最后、按建组先后；在监控的写「N 个会话 · 监控中」；点进去写 spec 7.2 那句 */
    await go(page, "#monitor", "empty-group");
    await rendered(page);
    await listed();
    list = await rows();
    exp = await want();
    by = byGid(list);
    t("没收过消息的组排在最后、按建组先后（新闻源、备用）；在监控的写「2 个会话 · 监控中」，暂停的写「已暂停」，都没有时间、没有未读数",
      same(list, exp) && list.slice(-2).map((r) => r.gid).join() === "g4,g5" && by.g4?.sub === "2 个会话 · 监控中" && by.g4.tone === "" && !by.g4.time && !by.g4.unread
      && by.g5?.sub === "已暂停" && by.g5.tone === "paused" && !by.g5.time, list);
    await hop(page, "#monitor/g4");
    const blank = await page.evaluate(() => {
      const e = document.getElementById("inbox-empty");
      return {text: e.checkVisibility() ? e.textContent : "", blocks: document.querySelectorAll("#inbox-list li.msg").length};
    });
    t("还没收进消息的组（新闻源）：消息流写「还没收进消息。要以前的，到组设置里『提取历史』。」", blank.text === "还没收进消息。要以前的，到组设置里『提取历史』。" && blank.blocks === 0, blank);

    /* 一个组都没有，点「全部」行（地址没变）：窄窗口留在列表上（右边那层是引导，没有「返回」），焦点在看得见的「全部」行；宽窗口右边是引导 */
    await go(page, "#monitor", "no-groups");
    await rendered(page);
    await page.click(row(""));
    await settle(page);
    const lone = {...await panes(), guide: await page.evaluate(() => document.getElementById("monitor-empty").getBoundingClientRect().width),
      focus: await page.evaluate(() => {
        const a = document.activeElement, r = a?.getBoundingClientRect();
        return {group: a?.dataset?.group ?? null, w: r?.width ?? 0, h: r?.height ?? 0};
      })};
    t(narrow ? "没有监控组、点「全部」：窄窗口留在列表（data-pane=list，没进没有「返回」的引导那一层），焦点在看得见的「全部」行上"
      : "没有监控组、点「全部」：右边是引导，焦点在看得见的「全部」行上",
      lone.focus.group === "" && lone.focus.w > 0 && lone.focus.h > 0 && (narrow ? lone.pane === "list" && lone.list > 0 && lone.guide === 0 : lone.guide > 0), lone);

    /* 出错的组：第二行红字写侧栏状态点那句；消息流顶上写原因；侧栏状态点去这个组的设置 */
    await go(page, "#monitor", "chat-error");
    await rendered(page);
    await listed();
    by = byGid(await rows());
    const errInk = await subColor("g1");
    t("出错的组（情报群，最新一条活动是它的错误）：第二行红字（--wx-red）写侧栏状态点那句「情报群 · 1 → 研究库：连接失败：对方没有回应」",
      by.g1?.sub === "情报群 · 1 → 研究库：连接失败：对方没有回应" && by.g1.tone === "error" && errInk === red, {row: by.g1, errInk, red});
    const errTo = await page.getAttribute("#run-state", "href");
    t("侧栏状态点：组出错时去这个组的设置 #monitor/g1/settings", errTo === "#monitor/g1/settings", errTo);
    const alertOf = () => page.evaluate(() => {
      const a = document.getElementById("inbox-alert");
      return {shown: a.checkVisibility(), text: a.textContent};
    });
    const allAlert = await alertOf();
    await hop(page, "#monitor/g1");
    const groupAlert = await alertOf();
    await hop(page, "#monitor/g1?chat=" + enc("123@chatroom"));
    const chatAlert = await alertOf();
    await hop(page, "#monitor/g1?chat=" + enc("789@chatroom"));
    const otherAlert = await alertOf();
    t("出错提示：打开情报群、或筛到出错的会话（产品群）时，消息流顶上写「出错了（时间）：会话 · 原因」；「全部」、筛到别的会话（算力观察）不写",
      groupAlert.shown && groupAlert.text === "出错了（09:59:55）：产品群·汽车AI · 1 → 研究库：连接失败：对方没有回应" && chatAlert.shown && chatAlert.text === groupAlert.text
      && !allAlert.shown && !otherAlert.shown, {allAlert, groupAlert, chatAlert, otherAlert});

    /* 时间、预览、99+、长名字 */
    await go(page, "#monitor", "row-variety,group-times");
    await listed();
    by = byGid(await rows());
    t("时间：昨天写「昨天」（供应链：李四那两条在昨天），更早写「月/日」（旧闻 12/14）", by.g3?.time === "昨天" && by.g4?.time === "12/14", by);
    t("预览：最新一条是链接的写「[链接] 标题」（全部：产品群·汽车AI：[链接] …），一对一写「会话名：内容」（旧闻：王五：…）",
      by[""]?.sub === "产品群·汽车AI：[链接] 地平线 2026 Q3 财报解读：J6 系列出货创新高" && by.g4?.sub === "王五：这份名单先别外传，周五一起过", by);
    await go(page, "#monitor", "flood");
    await listed();
    by = byGid(await rows());
    t("未读超过 99 写 99+（「全部」和随手记）", by[""]?.unread === "99+" && by.g2?.unread === "99+" && by.g1?.unread === "8", by);
    await go(page, "#monitor", "long-group-name");
    await listed();
    const long = await page.evaluate((sel) => {
      const n = document.querySelector(sel + " .row-name");
      const cs = getComputedStyle(n);
      return {nowrap: cs.whiteSpace, ellipsis: cs.textOverflow, cut: n.scrollWidth > n.clientWidth, h: n.getBoundingClientRect().height, lh: parseFloat(cs.lineHeight)};
    }, row("g1"));
    t("长组名单行，放不下用省略号", long.nowrap === "nowrap" && long.ellipsis === "ellipsis" && long.cut && long.h < long.lh * 1.5, long);

    /* 侧栏「监控」记住上次的地址（不记新建、不记通知地址本身，记它换成的那个） */
    await go(page, "#monitor/g2");
    await hop(page, "#monitor/new");
    await hop(page, "#chats");
    const remembered = await page.getAttribute("#nav-monitor", "href");
    await hop(page, "#monitor/msg/" + enc("123@chatroom:1031"));
    await hop(page, "#chats");
    const fromMsg = await page.getAttribute("#nav-monitor", "href");
    t("侧栏「监控」记住上次看的：#monitor/g2 → 新建 → 会话页，「监控」指 #monitor/g2；通知地址进来换成 #monitor?chat=… 之后记的是它",
      remembered === "#monitor/g2" && fromMsg === "#monitor?chat=" + enc("123@chatroom"), {remembered, fromMsg});

    /* 窄窗口：列表 → 消息 → 设置，三层各有「返回」回上一层 */
    await go(page, "#monitor");
    await listed();
    if (narrow) {
      await page.click(row("g1"));
      await landed("#monitor/g1");
      const layer2 = {...await panes(), focus: await page.evaluate(() => document.activeElement?.id)};
      await shot(page, "monitor-layers");
      await page.click("#monitor-gear");
      await landed("#monitor/g1/settings");
      const layer3 = await panes();
      await page.click("#g-back");
      await landed("#monitor/g1");
      const up2 = await panes();
      await page.click("#monitor-back");
      await settle(page);
      const up1 = {...await panes(), focus: await page.evaluate(() => document.activeElement?.dataset?.group)};
      t("窄窗口：点组 → 只见消息（data-pane=stream），顶栏左边「返回」，焦点在标题", layer2.pane === "stream" && layer2.list === 0 && layer2.stream > 0 && layer2.back > 0
        && layer2.focus === "monitor-title", layer2);
      t("窄窗口：点齿轮 → 只见设置（data-pane=settings），顶栏左边「返回」", layer3.pane === "settings" && layer3.list === 0 && layer3.stream === 0 && layer3.editor > 0 && layer3.gBack > 0, layer3);
      t("窄窗口：设置的「返回」回到这个组的消息 #monitor/g1", up2.pane === "stream" && up2.stream > 0 && up2.editor === 0, up2);
      t("窄窗口：消息的「返回」回到列表，焦点回到刚才那一行", up1.pane === "list" && up1.list > 0 && up1.stream === 0 && up1.focus === "g1", up1);
      await page.click(row(""));
      await settle(page);
      const all = {...await panes(), hash: (await where(page)).hash, title: (await head()).title};
      t("窄窗口：从列表点「全部」行，只见「全部」的消息", all.hash === "#monitor" && all.pane === "stream" && all.stream > 0 && all.title === "全部", all);
    } else {
      const both = await panes();
      t("宽窗口：列表和消息并排，没有「返回」", both.list > 0 && both.stream > 0 && both.back === 0, both);
    }

    /* 消息流顶栏按自己的宽度收（spec 10.4，容器查询）：窗口 500、515、530、780 宽时，工具不换行、不溢出（长组名、筛着会话）；
       组名单行省略；500 时「全部 / 收藏」收进「⋯」，点开的菜单里是「全部」「收藏」 */
    const fits = [];
    for (const w of [500, 515, 530, 780]) {
      await page.setViewportSize({width: w, height});
      await go(page, "#monitor/g1?chat=" + enc("123@chatroom"), "long-group-name");
      await rendered(page);
      fits.push(await page.evaluate(() => {
        const shown = (id) => Boolean(document.getElementById(id)?.checkVisibility());
        const head = document.querySelector("#monitor-stream .wx-chat-head"), r = head.getBoundingClientRect();
        const title = document.getElementById("monitor-title"), cs = getComputedStyle(title);
        const tools = [...head.querySelectorAll(".wx-head-tools > *")].filter((n) => n.checkVisibility()).map((n) => {
          const b = n.getBoundingClientRect();
          return {id: n.id, inside: b.left >= r.left - 0.5 && b.right <= r.right + 0.5 && b.top >= r.top - 0.5 && b.bottom <= r.bottom + 0.5, top: Math.round(b.top + b.height / 2)};
        });
        return {w: innerWidth, scroll: head.scrollWidth, client: head.clientWidth, height: Math.round(r.height), tools,
          oneRow: tools.every((x) => Math.abs(x.top - tools[0].top) <= 2), more: shown("monitor-more"), seg: shown("records-view-seg"), sub: shown("monitor-sub"),
          title: {cut: title.scrollWidth > title.clientWidth, nowrap: cs.whiteSpace === "nowrap", ellipsis: cs.textOverflow === "ellipsis",
            oneLine: title.getBoundingClientRect().height < parseFloat(cs.lineHeight) * 1.5}};
      }));
    }
    t("窗口 500、515、530、780 宽：消息流顶栏不溢出（scrollWidth ≤ clientWidth），每个工具按钮都在顶栏里、排在一行，顶栏没变高",
      fits.every((f) => f.scroll <= f.client && f.tools.length >= 4 && f.tools.every((x) => x.inside) && f.oneRow && f.height <= 53), fits);
    t("  组名单行，放不下用省略号（长组名）", fits.every((f) => f.title.nowrap && f.title.ellipsis && f.title.oneLine && f.title.cut), fits.map((f) => ({w: f.w, ...f.title})));
    t("  500 宽：「全部 / 收藏」藏起来，换成「⋯」，小字不写", fits[0].more && !fits[0].seg && !fits[0].sub, fits[0]);
    await page.setViewportSize({width: 500, height});
    await go(page, "#monitor/g1");
    await rendered(page);
    await page.click("#monitor-more");
    const moreMenu = await page.$$eval(".wx-menu [role=menuitemradio]", (bs) => bs.map((b) => `${b.textContent.trim()}:${b.getAttribute("aria-checked")}`));
    await pick("menuitemradio", "收藏");
    await page.waitForFunction(() => window.__mock.queries.inbox?.at(-1)?.view === "starred", null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const starredView = await page.evaluate(() => ({view: window.__mock.queries.inbox?.at(-1)?.view, radio: document.querySelector("input[name=records-view]:checked")?.value,
      blocks: [...document.querySelectorAll("#inbox-list li.msg")].map((li) => li.dataset.ids)}));
    await page.click("#monitor-more");
    const moreAgain = await page.$$eval(".wx-menu [role=menuitemradio]", (bs) => bs.map((b) => `${b.textContent.trim()}:${b.getAttribute("aria-checked")}`));
    await page.keyboard.press("Escape");
    t("  点「⋯」：菜单里是「全部」（选着）「收藏」；选「收藏」就只看收藏（读 view=starred，没有收藏的组写空），再打开「收藏」选着",
      JSON.stringify(moreMenu) === JSON.stringify(["全部:true", "收藏:false"]) && starredView.view === "starred" && starredView.radio === "starred"
      && JSON.stringify(moreAgain) === JSON.stringify(["全部:false", "收藏:true"]), {moreMenu, starredView, moreAgain});
    await page.setViewportSize({width, height});
  },
  // 右边的消息流（第一阶段记录页的消息流整块搬来）：各类消息的样子、悬停工具条和右键、星标和红感叹号、「看上下文」、微信顺序下的滚动、
  // 「N 条新消息」、往前读、看到即已读；通知地址定位、清理了的消息；认出自己、真头像、图片框、链接缩略图
  async stream(page, t) {
    const narrow = width < 760;
    const enc = encodeURIComponent;
    const setFocus = (on) => focusOn(page, on);
    // 左栏现在的样子：每行的组 id（「全部」是空串）、行尾未读数、是不是选中
    const rows = () => page.$$eval("#group-list .row-button", (links) => links.map((a) => ({gid: a.dataset.group,
      unread: a.querySelector(".wx-unread")?.textContent ?? "", current: a.getAttribute("aria-current") === "true"})));
    // 照假数据自己算左栏的未读数：「全部」+ 各组，组按最新一条倒序（没收过消息的按建组先后）
    const want = () => page.evaluate(() => {
      const {db} = window.__mock;
      const newest = (g) => Math.max(-Infinity, ...db.messages.filter((m) => m.groups.includes(g)).map((m) => m.timestamp));
      const count = (g) => db.messages.filter((m) => !m.read && (!g || m.groups.includes(g))).length;
      const cap = (n) => (n > 99 ? "99+" : n ? String(n) : "");
      const order = db.groups.map((g, i) => ({g, i, ts: newest(g.id)})).sort((a, b) => b.ts - a.ts || a.i - b.i);
      return [{gid: "", unread: cap(count(""))}, ...order.map(({g}) => ({gid: g.id, unread: cap(count(g.id))}))];
    });
    const listOf = (list) => JSON.stringify(list.map(({gid, unread}) => ({gid, unread})));
    // 浮层菜单：现在显示的各项；按名字点一项（点完等页面安静）
    const menu = () => page.$$eval(".wx-menu [role^=menuitem]", (items) => items.map((b) => b.textContent.trim()));
    const pick = async (role, name) => {
      await page.locator(".wx-menu").getByRole(role, {name, exact: true}).click();
      await settle(page);
    };
    const lastCall = async (p) => {
      await page.waitForFunction((x) => window.__calls.at(-1)?.path === x, p, {timeout: 3000}).catch(() => {});
      await settle(page);
      return (await calls(page)).at(-1);
    };
    const row = (gid) => `#group-list [data-group="${gid}"]`;
    let call;

    /* ---------- 通知地址：#inbox/msg/<id>、#monitor/msg/<id> 打开「全部」、筛到它所在的会话，往前读到它、滚到眼前并高亮 ---------- */
    await setFocus(false);
    const old = "789@chatroom:300";
    await go(page, "#inbox/msg/" + enc(old));
    await page.waitForFunction((id) => [...document.querySelectorAll("#inbox-list li.focus")].some((li) => li.dataset.ids.split(" ").includes(id)), old, {timeout: 3000}).catch(() => {});
    await settle(page);
    const found = await page.evaluate((id) => {
      const li = [...document.querySelectorAll("#inbox-list li.msg")].find((x) => x.dataset.ids.split(" ").includes(id));
      const box = document.getElementById("inbox-scroll").getBoundingClientRect(), r = li?.getBoundingClientRect();
      return {hash: location.hash, focus: li?.classList.contains("focus") ?? false, inView: Boolean(r && r.height && r.top >= box.top && r.bottom <= box.bottom),
        current: document.querySelector('#group-list [aria-current="true"]')?.dataset.group, pages: window.__mock.gets.inbox,
        title: document.getElementById("monitor-title").textContent, filter: document.getElementById("monitor-chat-filter").textContent.trim(),
        chats: [...new Set([...document.querySelectorAll("#inbox-list li.msg")].flatMap((x) => x.dataset.ids.split(" ").map((i) => i.slice(0, i.lastIndexOf(":")))))]};
    }, old);
    t("#inbox/msg/<更早那条> → 打开「全部」、筛到它所在的会话（地址 #monitor?chat=<会话 id>，左栏「全部」选中，按钮写会话名），右边只有这个会话的消息",
      found.hash === "#monitor?chat=" + enc("789@chatroom") && found.current === "" && found.title === "全部" && found.filter === "算力观察" && found.chats.join() === "789@chatroom", found);
    t("往前读到它（多读了一页），滚到眼前并高亮", found.pages >= 2 && found.focus && found.inView, found);
    await shot(page, "monitor-focus");
    // 第一页之外、上面还有好几块的那条（算力观察昨天的第 50 条）：往上拼一页读到它，滚到视口中间、高亮
    const mid = "789@chatroom:410";
    await go(page, "#monitor/msg/" + enc(mid));
    await page.waitForFunction((id) => [...document.querySelectorAll("#inbox-list li.focus")].some((li) => li.dataset.ids.split(" ").includes(id)), mid, {timeout: 3000}).catch(() => {});
    await settle(page);
    const centered = await page.evaluate((id) => {
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      const li = lis.find((x) => x.dataset.ids.split(" ").includes(id));
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect(), b = li?.getBoundingClientRect();
      return {focus: li?.classList.contains("focus") ?? false, above: lis.indexOf(li), older: window.__mock.queries.inbox.filter((q) => "before" in q).length,
        off: b ? Math.round((b.top + b.height / 2) - (r.top + box.clientHeight / 2)) : null};
    }, mid);
    t("#monitor/msg/<第一页之外的那条> → 往前读一页（带 before）拼在上面，它滚到视口中间（误差 ≤ 2px）、高亮",
      centered.older >= 1 && centered.focus && centered.above >= 5 && Math.abs(centered.off) <= 2, centered);
    // 看着一个组时点通知：一条消息可能同时在好几个组里，回「全部」筛到它的会话
    await go(page, "#monitor/g2");
    await hop(page, "#monitor/msg/" + enc("123@chatroom:1031"));
    const fromGroup = await page.evaluate(() => ({hash: location.hash, current: document.querySelector('#group-list [aria-current="true"]')?.dataset.group,
      title: document.getElementById("monitor-title").textContent}));
    t("看着随手记时打开 #monitor/msg/<产品群那条>：回到「全部」、筛到产品群（#monitor?chat=123%40chatroom）",
      fromGroup.hash === "#monitor?chat=" + enc("123@chatroom") && fromGroup.current === "" && fromGroup.title === "全部", fromGroup);
    await go(page, "#inbox/msg/" + enc("123@chatroom:9999"));
    await page.waitForFunction(() => !document.getElementById("toast").hidden, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const gone = await page.evaluate(() => {
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect(), last = [...document.querySelectorAll("#inbox-list li.msg")].at(-1);
      return {hash: location.hash, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent,
        current: document.querySelector('#group-list [aria-current="true"]')?.dataset.group, title: document.getElementById("monitor-title").textContent,
        filter: document.getElementById("monitor-chat-filter").textContent.trim(), focus: document.querySelectorAll("#inbox-list li.focus").length,
        last: last?.dataset.ids, lastIn: Boolean(last && last.getBoundingClientRect().bottom <= r.bottom + 1 && last.getBoundingClientRect().top >= r.top)};
    });
    t("#inbox/msg/<不存在的 id> → 提示「这条消息已经不在监控记录里了」，停在这个会话最新处（#monitor?chat=…，最新一条在眼前、没有高亮）",
      gone.toast === "这条消息已经不在监控记录里了" && gone.hash === "#monitor?chat=" + enc("123@chatroom") && gone.current === "" && gone.title === "全部"
      && gone.filter === "产品群·汽车AI" && gone.focus === 0 && gone.last === "123@chatroom:1031" && gone.lastIn, gone);

    // 通知点进来、还在往前找（往前那一页慢 600 毫秒）的时候走开去别的组：不跳回来、不标已读、不说「不在了」
    for (const [id, what] of [["789@chatroom:300", "找得到的"], ["789@chatroom:1", "找不到的"]]) {
      await page.goto("about:blank");
      await page.goto(`${ORIGIN}/?state=slow-older#inbox/msg/${enc(id)}`);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      await page.evaluate(() => { location.hash = "#monitor/g2"; });
      await page.waitForFunction(() => window.__mock.gets.inbox >= 3, null, {timeout: 3000}).catch(() => {});
      await settle(page);
      const stay = await page.evaluate((x) => ({hash: location.hash, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent,
        read: window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes(x)), older: window.__mock.gets.inbox,
        title: document.getElementById("monitor-title").textContent}), id);
      t(`往前找${what}那条时走开去随手记：地址留在 #monitor/g2，没有标已读、没有「不在了」的提示`,
        stay.hash === "#monitor/g2" && stay.title === "随手记" && !stay.read && stay.toast !== "这条消息已经不在监控记录里了" && stay.older >= 3, stay);
    }

    /* ---------- 右边的消息流：时间条、名字行、左右气泡、各类型的样子、悬停工具条和右键、星标和红感叹号 ---------- */
    // 打开一个流、等消息画出来；「全部」在窄窗口里要从列表点「全部」行才看得到
    const stream = async (hash = "#monitor", variant = "") => {
      await go(page, hash, variant);
      await rendered(page);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      if (narrow && hash === "#monitor") {
        await page.click(row(""));
        await settle(page);
      }
    };
    // 流里现在的样子，按显示的先后：时间条写了什么；每块的 id、左右、名字行、有没有星和红感叹号
    const flow = () => page.$$eval("#inbox-list > li", (lis) => lis.map((li) => (li.classList.contains("wx-stamp") ? {stamp: li.textContent}
      : {ids: li.dataset.ids, side: li.dataset.side, name: li.querySelector(".wx-msg-name")?.textContent ?? null,
        star: Boolean(li.querySelector(".wx-starred")), failed: Boolean(li.querySelector(".wx-failed"))})));
    const block = (id) => `#inbox-list li.msg[data-ids~="${id}"]`;
    // self：自己发的（同 core.js 的 isSelf：GET me 的 id 不为空、和发送人的 id 一样）
    const mocked = await page.evaluate(() => Object.fromEntries(window.__mock.db.messages.map((m) => [m.id,
      {ts: m.timestamp, chat: m.chat.name || m.chat.id, sender: m.sender.name, self: window.__mock.db.me.id !== "" && m.sender.id === window.__mock.db.me.id}])));
    // 时间条该写的（台北）：今天「时:分」，昨天「昨天 时:分」，今年更早「M月D日 时:分」
    const stampOf = (ts) => {
      const day = (s) => new Date(s * 1000).toLocaleDateString("sv-SE", {timeZone: "Asia/Taipei"});
      const now = Date.parse(NOW) / 1000;
      const hm = new Date(ts * 1000).toLocaleTimeString("en-GB", {timeZone: "Asia/Taipei", hour: "2-digit", minute: "2-digit", hour12: false});
      if (day(ts) === day(now)) return hm;
      if (day(ts) === day(now - 86400)) return "昨天 " + hm;
      const [, mo, d] = day(ts).split("-").map(Number);
      return `${mo}月${d}日 ${hm}`;
    };
    // 照块的时间自己排一遍（旧的在上）：第一块、和上面那块（更早的）最后一条隔了超过 5 分钟的块，上方各一条时间条，写这一块最早那条（这一串最早一条）的时间
    const spansOf = (list) => list.filter((x) => x.ids).map((b) => b.ids.split(" ").map((id) => mocked[id].ts));
    const stampsOf = (list) => {
      const out = [];
      let prev = null;
      for (const ts of spansOf(list)) {
        if (prev === null || Math.min(...ts) - prev > 300) out.push({stamp: stampOf(Math.min(...ts))});
        out.push("块");
        prev = Math.max(...ts);
      }
      return out;
    };
    const shape = (list) => list.map((x) => (x.ids ? "块" : x));
    const gapsOf = (list) => {
      const spans = spansOf(list);
      return spans.slice(1).filter((ts, i) => Math.min(...ts) - Math.max(...spans[i]) > 300).length;
    };
    // 流里的先后和停的位置：块按时间升序（按块里最新那条排：这块最新一条不早于上面那块最新一条）；滚动容器在最底；最后一块整块在眼前，含这个流里最新的那条。
    // 隔两帧再量（图片刚解码完那一帧还没贴回最底，见下面的 geo）
    const order = (chat = "") => page.evaluate(async (chat) => {
      for (let n = 0; n < 2; n++) await new Promise((resolve) => requestAnimationFrame(resolve));
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect();
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      const ts = lis.map((li) => li.dataset.ids.split(" ").map((id) => window.__mock.db.messages.find((m) => m.id === id).timestamp));
      const last = lis.at(-1)?.getBoundingClientRect();
      const newest = window.__mock.db.messages.filter((m) => !chat || m.chat.id === chat).sort((a, b) => b.timestamp - a.timestamp)[0].id;
      return {blocks: lis.length, ascending: ts.every((t, i) => i === 0 || Math.max(...t) >= Math.max(...ts[i - 1])),
        bottom: box.scrollTop + box.clientHeight >= box.scrollHeight - 2, gap: Math.round(box.scrollHeight - box.scrollTop - box.clientHeight),
        lastIn: Boolean(last && last.height && last.top >= r.top && last.bottom <= r.bottom), last: lis.at(-1)?.dataset.ids, newest};
    }, chat);
    const ordered = (o) => o.blocks > 1 && o.ascending && o.bottom && o.lastIn && o.last.split(" ").includes(o.newest);

    // 「全部」流：每种消息都在第一页里
    await stream();
    await shot(page, "monitor-stream");
    let seen = await flow();
    const allOrder = await order();
    t("「全部」：块按时间升序（旧的在上、新的在下），打开就停在最底，最新一条整条在眼前", ordered(allOrder), allOrder);
    const STYLE = {text: ".wx-bubble:not(.bare) > .body", link: ".wx-link-card", image: '.media-thumb[data-kind="img"]', video: '.media-thumb[data-kind="video"] .wx-video-len',
      file: ".wx-file-card", voice: ".wx-bubble:not(.bare) .wx-voice", channels: ".channels-card", channels_live: ".channels-card", miniprogram: ".wx-link-card",
      note: ".wx-link-card", quote: ".wx-bubble + .wx-quote"};
    const kinds = await page.evaluate((style) => Object.fromEntries(Object.entries(style).map(([type, sel]) => {
      const part = document.querySelector(`#inbox-list .part[data-type="${type}"]`);
      return [type, part ? Boolean(part.querySelector(sel)) : "没有这一类"];
    })), STYLE);
    t("每种消息各一条、用对了样式：文字气泡、链接/小程序/笔记卡片、图片和视频缩略图、文件卡片、语音气泡、视频号和直播卡片、引用灰条",
      Object.values(kinds).every((v) => v === true), kinds);
    const details = await page.evaluate(() => ({voice: document.querySelector('#inbox-list .part[data-type="voice"] .wx-voice')?.textContent.trim(),
      video: document.querySelector('#inbox-list .part[data-type="video"] .wx-video-len')?.textContent,
      live: document.querySelector('#inbox-list .part[data-type="channels_live"] .card-source')?.textContent,
      audio: document.querySelectorAll("#inbox-list audio[controls]").length}));
    t("语音是气泡写秒数（4\"，不再是播放条），视频缩略图写时长（0:15），直播卡片写「视频号直播」",
      details.voice === '4"' && details.audio === 0 && details.video === "0:15" && details.live === "视频号直播", details);
    // 记录里没有图片尺寸的（旧记录）：缩略图先占好固定高度，晚到只变宽，往上翻历史时不把眼前挤走（图片 360×240 原来按比例是 147 高）。有宽高的见后面「图片框」
    const thumbs = await page.$$eval("#inbox-list .media-thumb img:not([width])", (imgs) => imgs.map((i) => ({card: Boolean(i.closest(".channels-card")),
      h: Math.round(i.getBoundingClientRect().height), w: Math.round(i.getBoundingClientRect().width)})));
    t("没有宽高的缩略图占好固定高度：图片 160px 高（宽不超过 220px），视频号封面 90px 高", thumbs.length >= 2
      && thumbs.some((x) => !x.card) && thumbs.every((x) => x.h === (x.card ? 90 : 160) && x.w <= 220), thumbs);
    // 点语音气泡：这时才去取声音（/api/media?k=voice），放起来；没出「放不了」的说明
    await page.click('#inbox-list .part[data-type="voice"] .wx-voice');
    await page.waitForFunction(() => {
      const audio = document.querySelector('#inbox-list .part[data-type="voice"] .wx-voice audio');
      return audio && (audio.currentTime > 0 || audio.ended);
    }, null, {timeout: 3000}).catch(() => {});
    const voice = await page.evaluate(() => {
      const audio = document.querySelector('#inbox-list .part[data-type="voice"] .wx-voice audio');
      return {src: audio?.getAttribute("src") ?? "", played: Boolean(audio && (audio.currentTime > 0 || audio.ended)),
        note: document.querySelector('#inbox-list .part[data-type="voice"] .media-note')?.textContent ?? ""};
    });
    t("点语音气泡：这时才取声音（k=voice）、放了出来，没出「放不了」", voice.src.startsWith("/api/media?k=voice&p=") && voice.played && !voice.note, voice);
    const card = await page.evaluate(() => {
      const c = document.querySelector('#inbox-list .part[data-id="123@chatroom:1030"] .wx-link-card');
      if (!c) return null;
      const r = c.getBoundingClientRect(), box = document.getElementById("inbox-scroll").getBoundingClientRect();
      return {text: c.innerText, width: r.width, inside: r.right <= box.right, clamp: getComputedStyle(c.querySelector(".card-title")).webkitLineClamp,
        desc: c.querySelector(".card-desc")?.textContent, thumb: Boolean(c.querySelector(".card-glyph")), source: c.querySelector(".card-source")?.textContent};
    });
    t("链接卡片：可见文字里没有网址（没有 http）、标题最多两行、摘要 + 右边缩略图位、底部写来源（汽车之心）",
      Boolean(card) && !/http/i.test(card.text) && card.clamp === "2" && Boolean(card.desc) && card.thumb && card.source === "汽车之心", card);
    t(narrow ? "链接卡片：窄窗口里不超出消息区（不宽于 300px）" : "链接卡片定宽 300px", Boolean(card) && (narrow ? card.width <= 300 && card.inside : card.width === 300), card);
    t("时间条：条数 = 第一块 + 相隔超过 5 分钟的间隔数（恰好 5 分钟不算）", seen.filter((x) => x.stamp !== undefined).length === gapsOf(seen) + 1,
      {stamps: seen.filter((x) => x.stamp !== undefined).length, gaps: gapsOf(seen)});
    t("时间条：放在和上面那块相隔超过 5 分钟的块上方，写这块（这一串最早那条）的台北时间（今天「时:分」、昨天「昨天 时:分」）", JSON.stringify(shape(seen)) === JSON.stringify(stampsOf(seen)),
      {got: shape(seen).slice(-24), want: stampsOf(seen).slice(-24)});
    const named = seen.filter((x) => x.ids).map((b) => {
      const m = mocked[b.ids.split(" ")[0]];
      return {id: b.ids, got: b.name, want: m.self || !m.sender || m.sender === m.chat ? m.chat : `${m.chat} · ${m.sender}`};
    });
    t("「全部」里每块上方写「会话名 · 发送人」（一对一名字只写一次），自己发的、没有发送人的（系统消息）只写会话名", named.some((x) => mocked[x.id].self)
      && named.some((x) => !mocked[x.id].sender) && named.every((x) => x.got === x.want), named.filter((x) => x.got !== x.want));
    t("自己发的在右边（data-side=out），别人发的在左边", seen.filter((x) => x.ids).every((b) => b.side === (mocked[b.ids.split(" ")[0]].self ? "out" : "in")),
      seen.filter((x) => x.ids).map((b) => [b.ids, b.side]));
    t("发送失败的那块（产品群 1030 发到研究库失败）旁边有红感叹号，别的块没有", JSON.stringify(seen.filter((x) => x.failed).map((x) => x.ids)) === JSON.stringify(["123@chatroom:1030"]),
      seen.filter((x) => x.failed));
    // 悬停：工具条从看不见到出现；链接消息四项，图片消息三项（没有网址就没有「原文」）
    const tools = async (id) => {
      const before = await page.$eval(block(id), (li) => getComputedStyle(li.querySelector(".wx-msg-tools") ?? li).opacity).catch(() => null);
      await page.hover(block(id));
      await page.waitForFunction((sel) => getComputedStyle(document.querySelector(sel + " .wx-msg-tools") ?? document.body).opacity === "1", block(id), {timeout: 2000}).catch(() => {});
      const after = await page.$eval(block(id), (li) => {
        const bar = li.querySelector(".wx-msg-tools");
        return {opacity: bar ? getComputedStyle(bar).opacity : null, items: bar ? [...bar.children].map((b) => b.getAttribute("aria-label")) : []};
      });
      return {before, ...after};
    };
    const linkTools = await tools("123@chatroom:1030");
    await shot(page, "monitor-stream-hover");
    t("悬停链接消息：出工具条（收藏、发到…、原文、看上下文），没悬停时看不见", linkTools.before === "0" && linkTools.opacity === "1"
      && JSON.stringify(linkTools.items) === JSON.stringify(["收藏", "发到…", "原文", "看上下文"]), linkTools);
    const imageTools = await tools("123@chatroom:1025");
    t("悬停图片消息：工具条没有「原文」（收藏、发到…、看上下文）", imageTools.opacity === "1"
      && JSON.stringify(imageTools.items) === JSON.stringify(["收藏", "发到…", "看上下文"]), imageTools);
    // 右键（点在名字行上，不在链接、图片上）：「复制」+ 工具条的几项
    await page.click(block("123@chatroom:1030") + " .wx-msg-name", {button: "right"});
    t("右键链接消息：菜单是「复制」+ 工具条那四项", JSON.stringify(await menu()) === JSON.stringify(["复制", "收藏", "发到…", "原文", "看上下文"]), await menu());
    await page.keyboard.press("Escape");
    await page.click(block("123@chatroom:1025") + " .wx-msg-name", {button: "right"});
    t("右键图片消息：菜单没有「原文」", JSON.stringify(await menu()) === JSON.stringify(["复制", "收藏", "发到…", "看上下文"]), await menu());
    await page.keyboard.press("Escape");
    // 选着字、或者右键在链接和图片上：不出我们的菜单，让浏览器自己的菜单出来（拷贝、拷贝链接、拷贝图片）
    const picked = await page.evaluate((sel) => {
      getSelection().selectAllChildren(document.querySelector(sel));
      return getSelection().toString();
    }, block("123@chatroom:1019") + " .wx-bubble .body");
    await page.click(block("123@chatroom:1019") + " .wx-bubble .body", {button: "right"});
    const withSelection = {menu: await menu(), still: await page.evaluate(() => getSelection().toString())};
    await page.evaluate(() => getSelection().removeAllRanges());
    t("选着字时右键：不出我们的菜单（浏览器的「拷贝」在），选中的字还在", withSelection.menu.length === 0 && picked !== "" && withSelection.still === picked, {picked, ...withSelection});
    await page.click(block("123@chatroom:1030") + " .wx-link-card", {button: "right"});
    const onLink = await menu();
    await page.mouse.click(5, 5);
    await page.click(block("123@chatroom:1025") + " .media-thumb img", {button: "right"});
    const onImage = await menu();
    await page.mouse.click(5, 5);
    t("右键在链接卡片、图片上：不出我们的菜单（浏览器的「拷贝链接」「拷贝图片」在）", onLink.length === 0 && onImage.length === 0, {onLink, onImage});
    // 「复制」：链接卡片拷标题 + 链接，文字消息拷正文；提示「已复制」（navigator.clipboard 换成记录下来的假的）
    await page.evaluate(() => {
      window.__copied = [];
      Object.defineProperty(navigator, "clipboard", {configurable: true, value: {writeText: async (text) => { window.__copied.push(text); }}});
    });
    const copy = async (id) => {
      await page.click(block(id) + " .wx-msg-name", {button: "right"});
      await pick("menuitem", "复制");
      return page.evaluate(() => ({text: window.__copied.at(-1) ?? null, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent}));
    };
    const copyWant = await page.evaluate(() => {
      const [link, text] = ["123@chatroom:1030", "123@chatroom:1031"].map((id) => window.__mock.db.messages.find((m) => m.id === id));
      return {link: `${link.link.title}\n${link.links.find((l) => l.from === "card").url}`, text: text.text};
    });
    const copied = {link: await copy("123@chatroom:1030"), text: await copy("123@chatroom:1031")};
    t("右键「复制」：链接卡片拷「标题 + 换行 + 链接」，文字消息拷正文，都提示「已复制」",
      copied.link.text === copyWant.link && copied.text.text === copyWant.text && copied.link.toast === "已复制" && copied.text.toast === "已复制", {copied, copyWant});
    // 工具条点「收藏」：发 inbox-star，这块旁边出星，工具条那一项变「取消收藏」
    await page.hover(block("123@chatroom:1031"));
    await page.click(block("123@chatroom:1031") + ' .wx-msg-tools [aria-label="收藏"]');
    await page.waitForFunction(() => window.__calls.some((c) => c.path === "/api/inbox-star"), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    call = (await calls(page)).find((c) => c.path === "/api/inbox-star");
    const starred = await page.$eval(block("123@chatroom:1031"), (li) => ({star: Boolean(li.querySelector(".wx-starred")),
      tool: li.querySelector(".wx-msg-tools [data-act=star]")?.getAttribute("aria-label")}));
    t("工具条点「收藏」：发 inbox-star，这块旁边出星，那一项变成「取消收藏」",
      JSON.stringify(call?.body) === JSON.stringify({id: "123@chatroom:1031", on: true}) && starred.star && starred.tool === "取消收藏", {call, starred});
    // 红感叹号点开就是「发到…」对话框，顶上写失败原因，选好失败的那个目的地
    await page.click(block("123@chatroom:1030") + " .wx-failed");
    await settle(page);
    await shot(page, "monitor-send-failed");
    const failed = await page.evaluate(() => ({open: document.getElementById("send-dialog").open, reason: document.getElementById("send-failed")?.textContent ?? "",
      shown: !document.getElementById("send-failed")?.hidden, picked: document.querySelector("input[name=send-dest]:checked")?.value}));
    t("点红感叹号：打开「发到…」对话框，顶上写失败原因（研究库：连接失败：对方没有回应），选好了研究库",
      failed.open && failed.shown && failed.reason.includes("研究库") && failed.reason.includes("连接失败：对方没有回应") && failed.picked === "imp1", failed);
    await page.click("#send-close");
    await page.hover(block("123@chatroom:1025"));
    await page.click(block("123@chatroom:1025") + ' .wx-msg-tools [aria-label="发到…"]');
    await settle(page);
    const plain = await page.evaluate(() => ({open: document.getElementById("send-dialog").open, shown: !document.getElementById("send-failed")?.hidden}));
    t("没失败过的消息点「发到…」：对话框顶上不写失败原因", plain.open && !plain.shown, plain);
    await page.click("#send-close");

    // 「收藏」视图：只有收藏的那条（王五，三天前那页之外的），旁边有星；时间条写「12月14日 10:00」
    await stream();
    if (narrow) {  // 窄窗口顶栏不到 420px：「全部 / 收藏」收在「⋯」里（spec 10.4）
      await page.click("#monitor-more");
      await pick("menuitemradio", "收藏");
    } else {
      await page.click('label:has(> input[name="records-view"][value="starred"])');
    }
    await settle(page);
    seen = await flow();
    t("「收藏」视图：只有收藏过的那条，旁边有星，时间条写「12月14日 10:00」",
      JSON.stringify(seen) === JSON.stringify([{stamp: "12月14日 10:00"}, {ids: "wxid_wang5:5", side: "in", name: "王五", star: true, failed: false}]), seen);
    const starInk = await page.evaluate(() => {
      const probe = document.createElement("i");
      probe.style.color = "var(--wx-text-2)";
      document.body.append(probe);
      const want = getComputedStyle(probe).color;
      probe.remove();
      return {want, star: getComputedStyle(document.querySelector("#inbox-list .wx-starred") ?? document.body).color};
    });
    t("星是中性色（--wx-text-2），全页只有绿一个强调色", starInk.star === starInk.want, starInk);

    // 单个会话（情报群里筛到产品群）：名字行只写发送人，时间条 3 条；自己发的绿气泡在右边
    await stream("#monitor/g1?chat=" + enc("123@chatroom"));
    await shot(page, "monitor-stream-chat");
    seen = await flow();
    const solo = seen.filter((x) => x.ids).map((b) => ({id: b.ids, got: b.name, want: mocked[b.ids].self ? null : mocked[b.ids].sender}));
    t("单个会话：块上方只写发送人，自己发的不写", solo.length === 6 && solo.every((x) => x.got === x.want), solo);
    t("单个会话：时间条在相隔超过 5 分钟的块上方（产品群 3 条）", JSON.stringify(shape(seen)) === JSON.stringify(stampsOf(seen))
      && seen.filter((x) => x.stamp !== undefined).length === 3, shape(seen));
    const soloOrder = await order("123@chatroom");
    t("单个会话：块按时间升序（旧的在上），打开就停在最底，最新一条整条在眼前", ordered(soloOrder), soloOrder);
    const mine = await page.evaluate(() => {
      const li = document.querySelector('#inbox-list li.msg[data-side="out"]');
      const bubble = li?.querySelector(".wx-bubble:not(.bare)");
      if (!bubble) return null;
      const probe = document.createElement("i");
      probe.style.backgroundColor = "var(--wx-bubble-self)";
      document.body.append(probe);
      const want = getComputedStyle(probe).backgroundColor;
      probe.remove();
      const b = bubble.getBoundingClientRect(), a = li.querySelector(".wx-avatar").getBoundingClientRect(), box = document.getElementById("inbox-scroll").getBoundingClientRect();
      return {bg: getComputedStyle(bubble).backgroundColor, want, avatarAtRight: box.right - a.right < 40, bubbleLeftOfAvatar: b.right <= a.left,
        leansRight: box.right - b.right < b.left - box.left};
    });
    t("自己发的：靠右（头像贴着右边、气泡在头像左边、离右边比离左边近），背景是 --wx-bubble-self",
      Boolean(mine) && mine.bg === mine.want && mine.avatarAtRight && mine.bubbleLeftOfAvatar && mine.leansRight, mine);
    // 顶栏：组名 + 小字「N 个会话 · 发到 目的地」，「全部会话 ▾」写筛到的会话名，「全部 / 收藏」两档，「全部标为已读」是图标按钮
    const head = await page.evaluate(() => {
      const title = document.getElementById("monitor-title"), read = document.getElementById("records-read-all"), sub = document.getElementById("monitor-sub");
      return {radios: [...document.querySelectorAll("#monitor-stream input[type=radio]")].map((r) => `${r.name}:${r.value}`), old: Boolean(document.getElementById("inbox-read-all")),
        read: read && {label: read.getAttribute("aria-label"), text: read.textContent.trim(), icon: Boolean(read.querySelector("svg"))},
        title: title.textContent, cut: title.scrollWidth > title.clientWidth, sub: sub?.textContent ?? null, subShown: Boolean(sub?.checkVisibility()),
        filter: document.getElementById("monitor-chat-filter").textContent.trim()};
    });
    t("顶栏只有「全部」「收藏」两档（name=records-view）；「全部标为已读」是图标按钮 #records-read-all（没有字，aria-label 写明）",
      JSON.stringify(head.radios) === JSON.stringify(["records-view:all", "records-view:starred"]) && !head.old && head.read?.label === "全部标为已读" && head.read.text === "" && head.read.icon, head);
    t("顶栏组名写全了（没被挤成省略号），「全部会话 ▾」写筛到的会话名", head.title === "情报群" && !head.cut && head.filter === "产品群·汽车AI", head);
    if (!narrow) t("顶栏组名后面小字写会话数和目的地（3 个会话 · 发到 我的机器人、研究库）", head.sub === "3 个会话 · 发到 我的机器人、研究库" && head.subShown, head);
    await page.click("#records-read-all");
    call = await lastCall("/api/inbox-read");
    t("点「全部标为已读」图标：发 inbox-read {chat}", JSON.stringify(call?.body) === JSON.stringify({chat: "123@chatroom"}), call);

    // 「看上下文」：去会话页看这个会话、定位到这一条（at 是它的时间）；那边顶上「返回监控」回到刚才的地址
    const context = async () => {
      await page.waitForFunction(() => location.hash.startsWith("#chats") && document.querySelectorAll("#history-list .wx-msg.focus").length > 0, null, {timeout: 3000}).catch(() => {});
      await settle(page);
      return page.evaluate(() => ({hash: location.hash, shown: [...document.querySelectorAll("#console > [id$='-view']")].filter((v) => !v.hidden).map((v) => v.id),
        title: document.getElementById("history-title").textContent, focus: document.querySelector("#history-list .wx-msg.focus")?.textContent ?? ""}));
    };
    await page.click(block("123@chatroom:1025") + " .wx-msg-name", {button: "right"});
    await pick("menuitem", "看上下文");
    let ctx = await context();
    t("右键「看上下文」：去 #chats?chat=<会话 id>&at=<这条的时间>，会话页打开产品群、高亮这一条（图片）",
      ctx.hash === `#chats?chat=${enc("123@chatroom")}&at=${mocked["123@chatroom:1025"].ts}` && ctx.shown.join() === "chats-view"
      && ctx.title === "产品群·汽车AI" && ctx.focus.includes("[图片]"), ctx);
    const backLink = await page.evaluate(() => {
      const a = document.getElementById("history-back");
      return {shown: !a.hidden && a.getBoundingClientRect().width > 0, href: a.getAttribute("href"), text: a.textContent.trim()};
    });
    t("会话页顶上「返回监控」，指回刚才的地址（#monitor/g1?chat=…）", backLink.shown && backLink.text === "‹返回监控" && backLink.href === "#monitor/g1?chat=" + enc("123@chatroom"), backLink);
    await page.click("#history-back");
    await settle(page);
    const home = await where(page);
    t("点「返回监控」回到监控页、刚才看的那个组和会话（#monitor/g1?chat=<会话 id>）",
      home.hash === "#monitor/g1?chat=" + enc("123@chatroom") && home.shown.join() === "monitor-view" && home.current.join() === "nav-monitor", home);
    await stream("#monitor?chat=" + enc("123@chatroom"));
    await page.hover(block("123@chatroom:1019"));
    await page.click(block("123@chatroom:1019") + ' .wx-msg-tools [aria-label="看上下文"]');
    ctx = await context();
    t("工具条「看上下文」：同样去会话页、定位到这一条（引用回复）",
      ctx.hash === `#chats?chat=${enc("123@chatroom")}&at=${mocked["123@chatroom:1019"].ts}` && ctx.focus.includes("这个数字靠谱吗"), ctx);

    /* ---------- 微信顺序下的滚动：停在最底跟着新消息、往上翻着时「N 条新消息」、滚到顶往前读一页 ---------- */
    // 假数据里推新消息（产品群最新一条之后 secs 秒各一条，没读的，id 从 123@chatroom:<from> 起），推一次轮询
    const push = (secs, from = 1032) => page.evaluate(([secs, from]) => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "123@chatroom:1031");
      secs.forEach((s, i) => db.messages.push({...structuredClone(base), id: `123@chatroom:${from + i}`, timestamp: base.timestamp + s, text: `刚来的第 ${i + 1} 条`,
        links: [], read: false, deliveries: []}));
      db.inbox_ver++;
    }, [secs, from]);
    const pill = () => page.evaluate(async () => {
      for (let n = 0; n < 2; n++) await new Promise((resolve) => requestAnimationFrame(resolve));
      const b = document.getElementById("records-new"), box = document.getElementById("inbox-scroll");
      return {shown: Boolean(b && !b.hidden && b.checkVisibility()), text: b?.textContent.trim() ?? null, bottom: box.scrollTop + box.clientHeight >= box.scrollHeight - 2};
    });
    // 眼前第一块（底边在消息区上沿下面的第一块）离消息区上沿多远；remember 时记下它，之后按同一个元素量。页面里的 __first 可以和滚动放在同一次 evaluate 里
    await page.addInitScript(() => {
      window.__first = (remember) => {
        const r = document.getElementById("inbox-scroll").getBoundingClientRect();
        const li = remember ? [...document.querySelectorAll("#inbox-list li.msg")].find((x) => x.getBoundingClientRect().bottom > r.top) : window.__anchor;
        if (remember) window.__anchor = li;
        return {ids: li?.dataset.ids, top: li ? li.getBoundingClientRect().top - r.top : null};
      };
    });
    const firstInView = (remember) => page.evaluate((remember) => window.__first(remember), remember);

    // 停在最底时来了一条比最下面新 1 分钟的：跟着到底、它整条在眼前、没有「新消息」提示；
    // 原来的块原地不动、不整排挪（还是同一个元素），键盘焦点和选中的字都还在
    await stream();
    const picks = await page.evaluate(() => {
      const last = document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1031"]');
      const link = document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1030"]');
      window.__kept = {last, link, tool: link.querySelector(".wx-tool[data-act=send]")};
      window.__kept.tool.focus();
      getSelection().selectAllChildren(last.querySelector(".body"));
      return {focus: document.activeElement === window.__kept.tool, selected: getSelection().toString()};
    });
    await push([60]);
    await page.waitForFunction(() => document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1032"]'), null, {timeout: 8000}).catch(() => {});
    await settle(page);
    const steady = await page.evaluate(async () => {
      for (let n = 0; n < 2; n++) await new Promise((resolve) => requestAnimationFrame(resolve));
      const r = document.getElementById("inbox-scroll").getBoundingClientRect(), b = document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1032"]')?.getBoundingClientRect();
      return {tail: [...document.querySelectorAll("#inbox-list > li")].slice(-3).map((li) => (li.classList.contains("wx-stamp") ? li.textContent : li.dataset.ids)),
        newIn: Boolean(b && b.top >= r.top && b.bottom <= r.bottom),
        sameLast: document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1031"]') === window.__kept.last,
        sameLink: document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1030"]') === window.__kept.link,
        focus: document.activeElement === window.__kept.tool, selected: !getSelection().isCollapsed && window.__kept.last.contains(getSelection().anchorNode)};
    });
    const follow = await pill();
    t("停在最底时来了一条新消息：画在最下面（隔 1 分钟不加时间条），跟着到底、它整条在眼前，没有「新消息」提示",
      JSON.stringify(steady.tail) === JSON.stringify(["123@chatroom:1030", "123@chatroom:1031", "123@chatroom:1032"]) && steady.newIn && follow.bottom && !follow.shown, {steady, follow});
    t("新来一条时原来的块还是同一个元素，键盘焦点、选中的字都还在",
      picks.focus && picks.selected !== "" && steady.sameLast && steady.sameLink && steady.focus && steady.selected, {picks, steady});
    await page.evaluate(() => getSelection().removeAllRanges());

    // 往上翻着的时候来了两条：眼前那块不动（≤ 2px），底部出「2 条新消息」（绿底胶囊、消息区底部居中、读屏会念）；点它回到最底、提示消失
    await stream();
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop -= 400; });
    await settle(page);
    const before4 = await firstInView(true);
    await push([30, 40]);
    await page.waitForFunction(() => !document.getElementById("records-new")?.hidden, null, {timeout: 8000}).catch(() => {});
    await settle(page);
    const after4 = await firstInView(false);
    const up = await pill();
    const look4 = await page.evaluate(() => {
      const b = document.getElementById("records-new"), box = document.getElementById("inbox-scroll");
      const probe = document.createElement("i");
      probe.style.backgroundColor = "var(--wx-accent)";
      document.body.append(probe);
      const accent = getComputedStyle(probe).backgroundColor;
      probe.remove();
      const p = b.getBoundingClientRect(), r = box.getBoundingClientRect();
      return {bg: getComputedStyle(b).backgroundColor, accent, tag: b.tagName, live: b.closest("[aria-live]")?.getAttribute("aria-live") ?? null,
        center: Math.round((p.left + p.width / 2) - (r.left + r.width / 2)), lift: Math.round(r.bottom - p.bottom), inside: p.top > r.top + r.height / 2,
        added: ["123@chatroom:1032", "123@chatroom:1033"].every((id) => document.querySelector(`#inbox-list li.msg[data-ids~="${id}"]`))};
    });
    await shot(page, "monitor-new-pill");
    t("往上翻着时来了两条：不跳（眼前第一块还在原处，误差 ≤ 2px），不在最底，底部出「2 条新消息」",
      before4.ids && after4.ids === before4.ids && Math.abs(after4.top - before4.top) <= 2 && look4.added && !up.bottom && up.shown && up.text === "2 条新消息",
      {before4, after4, up, polls: await page.evaluate(() => ({state: window.__mock.gets.state, inbox: window.__mock.queries.inbox?.length}))});
    t("「N 条新消息」是按钮（能用键盘点），在 aria-live=polite 里；绿底（--wx-accent）胶囊，在消息区底部居中",
      look4.tag === "BUTTON" && look4.live === "polite" && look4.bg === look4.accent && Math.abs(look4.center) <= 2 && look4.lift >= 0 && look4.lift <= 48 && look4.inside, look4);
    await page.click("#records-new");
    await page.waitForFunction(() => {
      const box = document.getElementById("inbox-scroll");
      return box.scrollTop + box.clientHeight >= box.scrollHeight - 2 && document.getElementById("records-new").hidden;
    }, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const home4 = await pill();
    t("点「2 条新消息」：回到最底，提示消失", home4.bottom && !home4.shown, home4);
    // 自己滚回最底提示也消失
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop -= 400; });
    await settle(page);
    await push([50], 1034);
    await page.waitForFunction(() => !document.getElementById("records-new")?.hidden, null, {timeout: 8000}).catch(() => {});
    const one = await pill();
    await page.evaluate(() => { const box = document.getElementById("inbox-scroll"); box.scrollTop = box.scrollHeight; });
    await page.waitForFunction(() => document.getElementById("records-new").hidden, null, {timeout: 3000}).catch(() => {});
    const self = await pill();
    t("往上翻着又来一条：提示写「1 条新消息」；自己滚回最底，提示也消失", one.text === "1 条新消息" && one.shown && self.bottom && !self.shown, {one, self});

    // 看到即已读和新消息撞在同一次轮询之间：两条标成已读、又来了两条，未读总数没变。signal 只看未读数和最新活动的话，这次轮询看不出变化，
    // 新消息（和左栏会话行的预览）要等 10 秒一次的兜底刷新；后端每写一次收件箱 inbox_ver 就加 1（标已读一次、收新消息一次），signal 里带上它就能看出来。
    // 先等第一次由轮询触发的刷新（第二次读 /api/inbox，不算往前读的那种）过去，兜底的计数从头数；时间按假接口的 /api/state 次数算，不靠睡多久
    await stream();
    await page.waitForFunction(() => (window.__mock.queries.inbox ?? []).filter((q) => !("before" in q)).length >= 2, null, {timeout: 6000}).catch(() => {});
    await settle(page);
    const swap = await page.evaluate(() => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "123@chatroom:1031");
      const left = () => db.messages.filter((m) => !m.read).length;
      const unread0 = left();
      const marked = db.messages.filter((m) => !m.read && m.groups.join() === base.groups.join()).slice(0, 2);
      for (const m of marked) m.read = true;
      [30, 40].forEach((s, i) => db.messages.push({...structuredClone(base), id: `123@chatroom:${1032 + i}`, timestamp: base.timestamp + s,
        text: `撞上的第 ${i + 1} 条`, links: [], read: false, deliveries: []}));
      db.inbox_ver += 2;
      return {marked: marked.map((m) => m.id), unread0, unread1: left(), polls: window.__mock.gets.state};
    });
    const swapAt = await page.waitForFunction(() => document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1033"]') && window.__mock.gets.state, null, {timeout: 14000})
      .then((h) => h.jsonValue(), () => null);
    await page.waitForFunction(() => document.querySelector('#group-list [data-group=""] .row-sub')?.textContent.includes("撞上的第 2 条"), null, {timeout: 3000}).catch(() => {});
    const swapRow = await page.evaluate(() => document.querySelector('#group-list [data-group=""] .row-sub')?.textContent ?? "");
    t("两条标成已读、又来了两条（未读总数没变）：新消息 2 次轮询内进消息流，左栏「全部」的预览也换成新的（不等 10 秒一次的兜底刷新）",
      swap.marked.length === 2 && swap.unread0 === swap.unread1 && swapAt !== null && swapAt - swap.polls <= 2 && swapRow.includes("撞上的第 2 条"),
      {swap, swapAt, swapRow});

    // 往上翻着的时候眼前那块上面的内容变高（缩略图晚到、展开全文之类），可能正好和人往上滚在同一帧：眼前那块只跟着人滚的距离走
    await stream();
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop -= 1500; });
    await settle(page);
    const grow = (nudge) => page.evaluate(async (nudge) => {
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect();
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      const i = lis.findIndex((x) => x.getBoundingClientRect().bottom > r.top);
      const [above, first] = [lis[i - 1], lis[i]];
      const top0 = first.getBoundingClientRect().top - r.top, h0 = above.getBoundingClientRect().height;
      for (let n = 0; n < 10; n++) above.querySelector(".wx-parts").append(Object.assign(document.createElement("p"), {textContent: "上面多出来的一行"}));
      if (nudge) box.scrollTop -= nudge;   // 同一个任务里：变高和往上滚落在同一帧
      for (let n = 0; n < 3; n++) await new Promise((resolve) => requestAnimationFrame(resolve));
      return {grew: Math.round(above.getBoundingClientRect().height - h0), moved: Math.round(first.getBoundingClientRect().top - r.top - top0), nudge};
    }, nudge);
    const nudged = await grow(10);
    t("往上翻着、眼前那块上面变高（≥ 100px），同一帧人又往上滚了 10px：眼前那块只往下走 10px（误差 ≤ 2px）", nudged.grew >= 100 && Math.abs(nudged.moved - 10) <= 2, nudged);
    await settle(page);
    const still = await grow(0);
    t("往上翻着、眼前那块上面变高（≥ 100px）、人没动：眼前那块不动（误差 ≤ 2px）", still.grew >= 100 && Math.abs(still.moved) <= 2, still);

    // 刷新一下来了 50 条以上（和已加载的接不上）、人正往上翻着：当作重新打开，停在最底，不出「N 条新消息」。
    // 翻到离顶 300px（新的一页比原来的矮，离底近的话 scrollTop 会被夹到底，看不出来）
    await stream();
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop = 300; });
    await settle(page);
    await page.evaluate(() => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "123@chatroom:1031");
      for (let i = 0; i < 55; i++) db.messages.push({...structuredClone(base), id: `123@chatroom:${2000 + i}`, timestamp: base.timestamp + 1 + i, text: `一大批里的第 ${i + 1} 条`, links: [], read: false, deliveries: []});
      db.inbox_ver++;
    });
    await page.waitForFunction(() => document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:2054"]'), null, {timeout: 8000}).catch(() => {});
    await settle(page);
    const flood = {...await pill(), ...await order()};
    t("往上翻着时刷新来了 55 条（第一页和已加载的接不上）：当作重新打开，停在最底、最新一条在眼前，没有「新消息」提示",
      flood.bottom && flood.lastIn && flood.last === "123@chatroom:2054" && !flood.shown, flood);

    // 「全部」里一组连着发的（产品群张三 1050、1051）中间插了别的会话一句（算力观察 530）：组按它最新那条排，第二条来了整组到最底，跟着到底
    await stream("#monitor", "interleaved");
    const split0 = await order();
    await page.evaluate(() => {
      const db = window.__mock.db, first = db.messages.find((m) => m.id === "123@chatroom:1050");
      db.messages.push({...structuredClone(first), id: "123@chatroom:1051", timestamp: first.timestamp + 40, text: "再补一句", read: false, group: {id: "123@chatroom:1050", index: 1}});
      db.inbox_ver++;
    });
    await page.waitForFunction(() => document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:1051"]'), null, {timeout: 8000}).catch(() => {});
    await settle(page);
    const split1 = {...await order(), ...await pill(), tail: await page.evaluate(() => [...document.querySelectorAll("#inbox-list li.msg")].slice(-3).map((li) => li.dataset.ids))};
    t("「全部」里一组中间插了别的会话：组的第二条来了，整组（1050 1051）在最下面、跟着到底，块按最新那条升序，没有提示",
      split0.last === "789@chatroom:530" && split1.last === "123@chatroom:1050 123@chatroom:1051" && ordered(split1) && !split1.shown, {split0, split1});

    // 眼前第一块被重画、换了位置时，眼前不能跟着跳：
    // 「全部」往上翻着、眼前第一块是一组（算力观察 520），这组来了补发、整块挪到最底：它下面那块不动
    const topOf = (name) => page.evaluate(async (name) => {
      for (let n = 0; n < 2; n++) await new Promise((resolve) => requestAnimationFrame(resolve));
      const li = window[name], r = document.getElementById("inbox-scroll").getBoundingClientRect();
      return {top: li.isConnected ? Math.round(li.getBoundingClientRect().top - r.top) : null, ids: li.dataset.ids};
    }, name);
    await stream("#monitor", "group-top");
    const g0 = await page.evaluate(() => {
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect();
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      const i = lis.findIndex((x) => x.dataset.ids.split(" ").includes("789@chatroom:520"));
      box.scrollTop += lis[i].getBoundingClientRect().top - r.top - 10;   // 520 那块放在上沿下 10px：眼前第一块
      window.__below = lis[i + 1];
      return {first: window.__first(true).ids, below: lis[i + 1].dataset.ids};
    });
    await settle(page);
    const gBefore = await topOf("__below");
    await page.evaluate(() => {
      const db = window.__mock.db, g = db.messages.find((m) => m.id === "789@chatroom:520");
      db.messages.push({...structuredClone(g), id: "789@chatroom:521", timestamp: window.__mock.T0 - 5, text: "补一句", read: false, group: {id: "789@chatroom:520", index: 1}});
      db.inbox_ver++;
    });
    await page.waitForFunction(() => document.querySelector('#inbox-list li.msg[data-ids~="789@chatroom:521"]'), null, {timeout: 8000}).catch(() => {});
    await settle(page);
    const gAfter = {...await topOf("__below"), last: await page.evaluate(() => [...document.querySelectorAll("#inbox-list li.msg")].at(-1).dataset.ids)};
    t("「全部」往上翻着、眼前第一块是一组，这组来了补发、整块挪到最底：它下面那块不动（误差 ≤ 2px）",
      g0.first === "789@chatroom:520" && gAfter.last === "789@chatroom:520 789@chatroom:521" && gAfter.top !== null && Math.abs(gAfter.top - gBefore.top) <= 2, {g0, gBefore, gAfter});

    // 跨页的一组（算力观察 415、416 同一人 60 秒内）：停在顶上、眼前第一块是这组在第一页的后半（416），往前读一页后并成一块重画：下面在眼前的那块不动
    await stream("#monitor?chat=" + enc("789@chatroom"), "straddle");
    const s0 = await page.evaluate(() => {
      const box = document.getElementById("inbox-scroll");
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      box.scrollTop = 40;   // 离顶 40px：第一块就是眼前第一块，往前读一页
      const r = box.getBoundingClientRect();
      window.__tracked = lis[2];
      return {first: lis[0].dataset.ids, tracked: lis[2].dataset.ids, top: Math.round(lis[2].getBoundingClientRect().top - r.top)};
    });
    await page.waitForFunction(() => (window.__mock.queries.inbox ?? []).some((q) => "before" in q), null, {timeout: 4000}).catch(() => {});
    await settle(page);
    const s1 = {...await topOf("__tracked"), merged: await page.evaluate(() => Boolean(document.querySelector('#inbox-list li.msg[data-ids="789@chatroom:415 789@chatroom:416"]')))};
    t("跨页的一组：停在顶上读进上一页、这组并成一块重画，眼前的块不动（误差 ≤ 2px）",
      s0.first === "789@chatroom:416" && s1.merged && s1.top !== null && Math.abs(s1.top - s0.top) <= 2, {s0, s1});

    // 往前读一页还在路上时轮询刷新回来了（被丢掉）：它带来的新消息不能等到 10 秒一次的兜底刷新，下一次轮询就再刷
    await stream("#monitor?chat=" + enc("789@chatroom"), "slow-refresh");
    const starts0 = await page.evaluate(() => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "789@chatroom:520");
      db.slow = true;
      db.messages.push({...structuredClone(base), id: "789@chatroom:600", timestamp: window.__mock.T0 + 30, text: "刷新带来的新消息", read: false, deliveries: []});
      db.inbox_ver++;
      return db.starts.length;
    });
    // 轮询看到变化、刷新发出去了（要 600 毫秒才回）：这时滚到顶，往前读一页（1200 毫秒）——刷新回来时还在读，被丢掉
    await page.waitForFunction((n) => window.__mock.db.starts.slice(n).includes(false), starts0, {timeout: 6000}).catch(() => {});
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop = 0; });
    await page.waitForFunction(() => (window.__mock.queries.inbox ?? []).some((q) => "before" in q), null, {timeout: 6000}).catch(() => {});
    const polls0 = await page.evaluate(() => window.__mock.gets.state);
    const polls1 = await page.waitForFunction(() => document.querySelector('#inbox-list li.msg[data-ids~="789@chatroom:600"]') && window.__mock.gets.state, null, {timeout: 12000})
      .then((h) => h.jsonValue(), () => null);
    t("往前读一页时刷新回来被丢掉：往前那页读完后下一次轮询就再刷，新消息出来（不等 10 秒一次的兜底）",
      polls1 !== null && polls1 - polls0 <= 1, {polls0, polls1, starts: await page.evaluate(() => window.__mock.db.starts)});

    // 单个会话（算力观察）：时间条按正序——510、512、515 相邻两条恰好 5 分钟，连成一串，只在 510 上方一条，写这一串最早那条 510 的时间（09:10）
    await stream("#monitor?chat=" + enc("789@chatroom"));
    seen = await flow();
    const cut = seen.findIndex((x) => x.ids === "789@chatroom:510");
    const run = seen.slice(cut - 1, cut + 6).map((x) => (x.ids ? x.ids : x));
    t("正序的时间条：算力观察 510→512→515 各隔 5 分钟整（不插），这一串上方一条写最早那条的时间「09:10」；515→519 隔了 19 分钟，519 上方写「09:39」",
      JSON.stringify(run) === JSON.stringify([{stamp: "09:10"}, "789@chatroom:510", "789@chatroom:512", "789@chatroom:515", {stamp: "09:39"}, "789@chatroom:519", "789@chatroom:520"])
      && JSON.stringify(shape(seen)) === JSON.stringify(stampsOf(seen)), run);

    // 滚到顶：用 before 游标往前读一页，拼在上面，眼前那块不动（≤ 2px）；上面插进一页时，下面块里的键盘焦点和选中的字都还在（块不被拿下来再插回去）
    const older = () => page.evaluate(() => (window.__mock.queries.inbox ?? []).filter((q) => "before" in q).map((q) => Number(q.before)));
    const olderBefore = await older();
    const top5 = await page.evaluate(() => {
      const box = document.getElementById("inbox-scroll");
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      window.__kept = {a: lis[0], b: lis[1], tool: lis[0].querySelector(".wx-tool[data-act=send]"), count: lis.length,
        oldest: Math.min(...lis.flatMap((li) => li.dataset.ids.split(" ")).map((id) => window.__mock.db.messages.find((m) => m.id === id).timestamp))};
      window.__kept.tool.focus({preventScroll: true});
      getSelection().selectAllChildren(lis[1].querySelector(".body"));
      box.scrollTop = 0;
      return {count: lis.length, oldest: window.__kept.oldest, focus: document.activeElement === window.__kept.tool, selected: getSelection().toString(),
        first: window.__first(true)};
    });
    await page.waitForFunction((n) => (window.__mock.queries.inbox ?? []).filter((q) => "before" in q).length > n, olderBefore.length, {timeout: 3000}).catch(() => {});
    await settle(page);
    const after5 = await firstInView(false);
    // 原来最上面那块（a）不再是第一块，a、b 都还在流里（是挪了位置还是原地，看焦点和选中的字丢没丢）
    const grown = await page.evaluate(() => ({count: document.querySelectorAll("#inbox-list li.msg").length,
      pushedDown: document.querySelector("#inbox-list li.msg") !== window.__kept.a && window.__kept.a.isConnected && window.__kept.b.isConnected,
      focus: document.activeElement === window.__kept.tool, selected: !getSelection().isCollapsed && window.__kept.b.contains(getSelection().anchorNode)}));
    const olderAfter = await older();
    const before5 = top5.first;
    t("滚到顶：往前读一页（多一次带 before 的 /api/inbox，before 是已加载里最早那条的时间），拼在上面，眼前那块不动（误差 ≤ 2px）",
      olderAfter.length === olderBefore.length + 1 && olderAfter.at(-1) === top5.oldest && grown.count > top5.count
      && before5.ids && after5.ids === before5.ids && Math.abs(after5.top - before5.top) <= 2, {olderBefore, olderAfter, top5, after5, count: grown.count});
    t("上面插进一页时，下面块里的键盘焦点、选中的字都还在（原来的块还是同一个元素）",
      top5.focus && top5.selected !== "" && grown.pushedDown && grown.focus && grown.selected, {top5, grown});
    await page.evaluate(() => getSelection().removeAllRanges());
    // 再滚到顶：没有更早的了，不再发请求，顶上写「没有更早的了」
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop = 0; });
    await settle(page);
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop = 10; });
    await settle(page);
    await page.evaluate(() => { document.getElementById("inbox-scroll").scrollTop = 0; });
    await settle(page);
    const end5 = {older: await older(), edge: await page.evaluate(() => {
      const p = document.getElementById("inbox-older"), r = document.getElementById("inbox-scroll").getBoundingClientRect(), b = p?.getBoundingClientRect();
      return {text: p?.textContent ?? null, shown: Boolean(b && b.height && b.top >= r.top && b.bottom <= r.bottom)};
    })};
    t("读到最早一条之后再滚到顶：不再发请求，顶上写「没有更早的了」", end5.older.length === olderAfter.length && end5.edge.text === "没有更早的了" && end5.edge.shown, end5);

    // 没有标题的链接卡片：照样画成卡片，标题用来源名，没有来源写「链接」；看不到网址
    await stream("#monitor?chat=" + enc("123@chatroom"), "titleless-link");
    const untitled = await page.evaluate(() => ["123@chatroom:1040", "123@chatroom:1041"].map((id) => {
      const li = document.querySelector(`#inbox-list li.msg[data-ids~="${id}"]`);
      const c = li?.querySelector(".wx-link-card");
      return c ? {title: c.querySelector(".card-title")?.textContent, source: c.querySelector(".card-source")?.textContent, text: li.querySelector(".wx-parts").innerText} : null;
    }));
    t("没有标题的链接：照样是卡片，标题写来源名（汽车之心），没有来源写「链接」，看不到网址（没有 http）",
      untitled[0]?.title === "链接" && untitled[0].source === "网页链接" && untitled[1]?.title === "汽车之心" && untitled.every((c) => c && !/http/i.test(c.text)), untitled);

    // 重发成功（研究库这回好了）：对话框顶上的失败原因收起来；拿回结果后那块的红感叹号也没了
    await stream("#monitor", "dests-ok");
    await page.click(block("123@chatroom:1030") + " .wx-failed");
    await settle(page);
    await page.click("#send-go");
    await page.waitForFunction(() => /已发到/.test(document.getElementById("send-result").textContent), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const resent = await page.evaluate(() => ({result: document.getElementById("send-result").textContent, banner: !document.getElementById("send-failed").hidden}));
    await page.click("#send-close");
    await page.waitForFunction((sel) => !document.querySelector(sel), block("123@chatroom:1030") + " .wx-failed", {timeout: 3000}).catch(() => {});
    const cleared = await page.$$eval(block("123@chatroom:1030") + " .wx-failed", (n) => n.length === 0);
    t("重发成功：对话框顶上的失败原因收起来，那块的红感叹号也没了", resent.result.includes("已发到「研究库」") && !resent.banner && cleared, {...resent, cleared});

    /* ---------- 看到即已读（spec 5.3）：消息露出一半以上、停留满 1 秒、窗口在前台，才按批发 inbox-read {ids} ---------- */
    // 到这里的检查都在窗口不在前台下跑；这一节起换成前台。Date 冻着、定时器和 performance.now 在走：1 秒是真等，用 waitForFunction 等条件，不写死睡眠
    await setFocus(true);
    // 消息区里每块露出多少，按块的 data-ids 记：in = 一半以上露着（比例或占屏 ≥ 0.58），out = 基本不在（都 ≤ 0.42），中间是边界、检查里不断言
    await page.addInitScript(() => {
      window.__geo = () => {
        const r = document.getElementById("inbox-scroll").getBoundingClientRect();
        return Object.fromEntries([...document.querySelectorAll("#inbox-list li.msg")].map((li) => {
          const b = li.getBoundingClientRect();
          const vis = Math.max(0, Math.min(b.bottom, r.bottom) - Math.max(b.top, r.top));
          const ratio = b.height ? vis / b.height : 0, screen = r.height ? vis / r.height : 0;
          return [li.dataset.ids, ratio >= 0.58 || screen >= 0.58 ? "in" : ratio <= 0.42 && screen <= 0.42 ? "out" : "edge"];
        }));
      };
    });
    // 隔两帧再量：图片刚解码完的那一帧，消息区还没按新的高度贴回最底（ResizeObserver 在画之前补），量到的是不会画出来的样子
    const geo = () => page.evaluate(async () => {
      for (let n = 0; n < 2; n++) await new Promise((resolve) => requestAnimationFrame(resolve));
      return window.__geo();
    });
    const ofGeo = (g, kind) => Object.entries(g).filter(([, v]) => v === kind).flatMap(([k]) => k.split(" "));
    // 发过的「看到的」：inbox-read 带 ids 的（右键、顶栏标已读用的是 chat、group，不算）
    const seenCalls = () => page.evaluate(() => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).map((c) => c.body.ids));
    const waitSeen = (n) => page.waitForFunction((n) => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length >= n, n, {timeout: 6000}).catch(() => {});
    const nowMs = () => page.evaluate(() => performance.now());
    const waited = (from, ms) => page.waitForFunction(([from, ms]) => performance.now() - from >= ms, [from, ms], {timeout: ms + 3000});
    const same = (a, b) => JSON.stringify([...a].sort()) === JSON.stringify([...b].sort());
    // 从组设置进一个会话（消息流还没开着，所以数 1 秒是从进会话才开始的）；返回进之前的时刻
    const enter = async (hash, variant = "") => {
      await go(page, "#monitor/g1/settings", variant);
      await rendered(page);
      const from = await nowMs();
      await hop(page, hash);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      return from;
    };
    const chat123 = "#monitor?chat=" + enc("123@chatroom");
    const UNREAD123 = ["1031", "1030", "1025", "1024"].map((n) => "123@chatroom:" + n);   // 假数据里产品群没读的四条

    // 1. 打开有未读的会话：露出的未读，满 1 秒（再攒 300ms）后一条 inbox-read，只带露着的；左栏的未读数、角标跟着落下来
    const from1 = await enter(chat123);
    const geo1 = await geo();
    await waitSeen(1);
    const at1 = await nowMs();
    await settle(page);
    const sent1 = await seenCalls();
    const in1 = UNREAD123.filter((id) => ofGeo(geo1, "in").includes(id));
    const out1 = ofGeo(geo1, "out");
    t("打开有未读的会话：停留满 1 秒后发一条 inbox-read，ids 是露在眼前的那几条未读（不带没露出的、也不带已读的）",
      sent1.length === 1 && in1.length > 0 && in1.every((id) => sent1[0].includes(id)) && sent1[0].every((id) => UNREAD123.includes(id) && !out1.includes(id)) && at1 - from1 >= 1000,
      {sent: sent1, in: in1, out: out1, ms: Math.round(at1 - from1)});
    const left = await page.evaluate(() => window.__mock.db.messages.filter((m) => m.chat.id === "123@chatroom" && !m.read).length);
    const list = await rows();
    t("标完之后：左栏「全部」和情报群的未读数跟着落（和假数据一致），别的组没动", listOf(list) === listOf(await want()) && left < 4,
      {list, left, want: await want()});
    const badgeLeft = await page.waitForFunction(() => {
      const n = window.__mock.db.messages.filter((m) => !m.read).length, b = document.getElementById("rail-unread");
      return n === 0 ? b.hidden : b.textContent === (n > 99 ? "99+" : String(n));
    }, null, {timeout: 6000}).then(() => true, () => false);
    t("「监控」图标上的角标跟着减少", badgeLeft, await page.evaluate(() => document.getElementById("rail-unread").textContent));
    const flags = await page.evaluate(() => [...document.querySelectorAll('#inbox-list li.msg[data-unread="true"]')].flatMap((li) => li.dataset.ids.split(" ")));
    t("标完的块 data-unread 变 false，没标的（没露出的）还是 true", flags.every((id) => !sent1[0]?.includes(id)) && same(flags, UNREAD123.filter((id) => !sent1[0]?.includes(id))), {flags, sent: sent1});

    // 2. 轮询重画、块是原地复用的：同样的 id 不再报。把标过的在假数据里改回未读（陈旧的结果），推一次轮询
    await page.evaluate((id) => { window.__kept = document.querySelector(`#inbox-list li.msg[data-ids~="${id}"]`); }, UNREAD123[0]);
    await page.evaluate((ids) => {
      for (const m of window.__mock.db.messages) if (ids.includes(m.id)) m.read = false;
      window.__mock.db.inbox_ver++;
    }, sent1[0] ?? []);
    const back = await page.waitForFunction((id) => document.querySelector(`#inbox-list li.msg[data-ids~="${id}"]`)?.dataset.unread === "true", UNREAD123[0], {timeout: 8000}).then(() => true, () => false);
    const w2 = await nowMs();
    await waited(w2, 1800);
    const reused = await page.evaluate((id) => document.querySelector(`#inbox-list li.msg[data-ids~="${id}"]`) === window.__kept, UNREAD123[0]);
    t("轮询把它们又换成未读、块还是同一个元素：1.8 秒里没有第二条 inbox-read（报过的不重报）", back && reused && (await seenCalls()).length === 1, {back, reused, calls: await seenCalls()});
    // 来了一条新的：只报它，不带前面报过的
    await page.evaluate(() => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "123@chatroom:1031");
      db.messages.push({...structuredClone(base), id: "123@chatroom:1032", timestamp: base.timestamp + 60, text: "刚来的一条", links: [], read: false, deliveries: []});
      db.inbox_ver++;
    });
    await waitSeen(2);
    const sent2 = await seenCalls();
    t("看着的时候来了一条新消息：只为它再发一条 inbox-read（ids 只有它）", sent2.length === 2 && JSON.stringify(sent2[1]) === JSON.stringify(["123@chatroom:1032"]), sent2);

    // 3. 窗口不在前台：满 1 秒也不标；点块也不标（原来点一块就标已读）；回到前台（focus 事件）才标
    await setFocus(false);
    const from3 = await enter(chat123);
    await page.click(block("123@chatroom:1031") + " .wx-msg-name");
    await waited(from3, 1800);
    const idle = await page.evaluate(() => ({calls: window.__calls.filter((c) => c.path === "/api/inbox-read").length,
      unread: document.querySelectorAll('#inbox-list li.msg[data-unread="true"]').length,
      dot: getComputedStyle(document.querySelector('#inbox-list li.msg[data-unread="true"] .wx-avatar'), "::after").content,
      controls: [...document.querySelectorAll("#inbox-list li.msg :is(button, a)")].map((x) => x.getAttribute("aria-label") || x.textContent.trim()).filter((x) => /已读|未读/.test(x))}));
    t("窗口不在前台：停留超过 1.8 秒、点了一下块，都没有 inbox-read，四块还是未读；块上没有红点、没有「已读」「未读」的按钮",
      idle.calls === 0 && idle.unread === 4 && (idle.dot === "none" || idle.dot === "normal") && idle.controls.length === 0, idle);
    const geo3 = await geo();
    await page.evaluate(() => { window.__focus = true; window.dispatchEvent(new Event("focus")); });
    await waitSeen(1);
    const sent3 = await seenCalls();
    const in3 = UNREAD123.filter((id) => ofGeo(geo3, "in").includes(id));
    t("回到前台（focus 事件）：露着的未读这时才标，一条 inbox-read", sent3.length === 1 && in3.length > 0 && in3.every((id) => sent3[0].includes(id)) && sent3[0].every((id) => UNREAD123.includes(id)), {sent: sent3, in: in3});

    // 4. 「全部」流一样：只标露着的，没露出的未读留着
    await setFocus(true);
    await stream();
    const geo4 = await geo();
    await waitSeen(1);
    await settle(page);
    const sent4 = await seenCalls();
    const UNREAD_ALL = [...UNREAD123, "789@chatroom:520", "789@chatroom:519", "wxid_li4:88", "wxid_li4:87", "456@chatroom:33"];
    const in4 = UNREAD_ALL.filter((id) => ofGeo(geo4, "in").includes(id)), out4 = UNREAD_ALL.filter((id) => ofGeo(geo4, "out").includes(id));
    t("「全部」流：露着的未读标了（一条 inbox-read），没露出的未读（停在最底，要往上翻才看得到）没标",
      sent4.length === 1 && in4.length > 0 && out4.length > 0 && in4.every((id) => sent4[0].includes(id)) && out4.every((id) => !sent4[0].includes(id)), {sent: sent4, in: in4, out: out4});

    // 5. 换会话：没满 1 秒就换走的，不标（换会话时 reset）
    await go(page, "#monitor/g1/settings");
    await rendered(page);
    await page.evaluate(async ([a, b]) => {
      const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
      location.hash = a;
      for (let n = 0; n < 300 && !document.querySelector("#inbox-list li.msg"); n++) await frame();
      for (let n = 0; n < 3; n++) await frame();   // 露出了几帧，离 1 秒远得很
      location.hash = b;
    }, [chat123, "#monitor?chat=" + enc("789@chatroom")]);
    await waitSeen(1);
    const w5 = await nowMs();
    await waited(w5, 1800);
    const sent5 = (await seenCalls()).flat();
    t("产品群只看了几帧就换到算力观察：只标算力观察的未读，产品群的一条都没标", sent5.length > 0 && sent5.every((id) => id.startsWith("789@chatroom:")), sent5);

    // 6. 快速滚过去（每一块在眼前不到 1 秒）不标，只标最后停下来露着的。打开停在最底，一路滚到顶：顶上那时往前读一页拼在上面（眼前不动），
    // 拼进来的那页在视口上面，一条都不标
    await go(page, "#monitor/g1/settings", "flood");
    await rendered(page);
    const trail = await page.evaluate(async (hash) => {
      const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
      const box = document.getElementById("inbox-scroll");
      const inView = () => Object.entries(window.__geo()).filter(([, v]) => v === "in").flatMap(([k]) => k.split(" "));
      location.hash = hash;
      for (let n = 0; n < 300 && !document.querySelector("#inbox-list li.msg"); n++) await frame();
      for (let n = 0; n < 3; n++) await frame();
      const open = inView();
      box.scrollTop = (box.scrollHeight - box.clientHeight) / 2;
      for (let n = 0; n < 3; n++) await frame();
      const mid = inView();
      box.scrollTop = 0;
      return {open, mid, blocks: document.querySelectorAll("#inbox-list li.msg").length,
        ids: [...document.querySelectorAll("#inbox-list li.msg")].flatMap((li) => li.dataset.ids.split(" "))};
    }, "#monitor?chat=filehelper");
    await waitSeen(1);
    const w6 = await nowMs();
    await waited(w6, 1800);
    await settle(page);
    const sent6 = (await seenCalls()).flat();
    const geo6 = await geo();
    const top6 = ofGeo(geo6, "in"), out6 = ofGeo(geo6, "out");
    const grew6 = await page.evaluate(() => document.querySelectorAll("#inbox-list li.msg").length);
    t("快速滚过 50 块（每块露出不到 1 秒）：只标最后停下来露着的；打开时、半路露过的都没标",
      trail.blocks >= 40 && trail.open.length > 0 && top6.length > 0 && top6.every((id) => sent6.includes(id))
      && !sent6.some((id) => trail.open.includes(id) || trail.mid.includes(id)),
      {open: trail.open.length, mid: trail.mid.length, top: top6.length, sent: sent6.length, blocks: trail.blocks});
    // 顶上原来留白（内边距、那行小字）的地方会露出拼进来那页最新一块的下半截：它真的在眼前，可以标；别的都在视口上面，一条不标
    const extra6 = sent6.filter((id) => !trail.ids.includes(id));
    const above6 = out6.filter((id) => !trail.ids.includes(id));
    t("停在顶上时往前读的那页拼在上面、在视口外：视口外的一条都没标（只有顶上露出来的那一块可以算看到）",
      grew6 > trail.blocks && above6.length >= 40 && extra6.length <= 1 && !sent6.some((id) => out6.includes(id)),
      {before: trail.blocks, after: grew6, above: above6.length, extra: extra6, extraGeo: extra6.map((id) => geo6[id])});

    // 7. 标已读的请求失败：报错提示，列表不变；tracker 当它们报过了，所以下一次轮询要让它们重新数（再发一次）
    await enter(chat123, "read-fails");
    await waitSeen(1);
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .wx-unread'), null, {timeout: 4000}).catch(() => {});
    await settle(page);
    const bad = await page.evaluate(() => ({toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent, tone: document.getElementById("toast").dataset.tone,
      unread: document.querySelectorAll('#inbox-list li.msg[data-unread="true"]').length, row: document.querySelector('#group-list [data-group="g1"] .wx-unread')?.textContent ?? "",
      sent: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length,
      groups: [...document.querySelectorAll("#group-list [data-group]")].map((a) => `${a.dataset.group}:${a.querySelector(".wx-unread")?.textContent ?? ""}`)}));
    t("标已读失败（500）：弹出错误提示，块还是未读、左栏的未读数没变（情报群还是 8）", bad.toast === "服务出了点意外，请重试。" && bad.tone === "error" && bad.unread === 4 && bad.row === "8" && bad.sent === 1, bad);
    await page.evaluate(() => { window.__mock.db.readFails = false; });
    const healed = await page.waitForFunction(() => window.__mock.db.messages.filter((m) => m.chat.id === "123@chatroom" && !m.read).length < 4, null, {timeout: 8000}).then(() => true, () => false);
    await settle(page);
    const retries = await seenCalls();
    await settle(page);
    t("服务恢复后，下一次轮询让它们重新数：同样的 ids 再发，这回标成了，左栏的数跟着落", healed && retries.length >= 2 && retries.every((ids) => same(ids, retries[0]))
      && listOf(await rows()) === listOf(await want()), {healed, retries, rows: await rows(), want: await want()});

    // 8. 比整个消息区还高的块（连着发的 40 条算一块）：露出的部分不到半屏不标，占到半屏就标（比例永远到不了一半）
    // 这一块一小时前、比原来六条都早，在它们上面；打开停在最底。进来马上把块的下沿放到屏的 40% 处（露出 40% 屏，还没数满 1 秒就挪开了）
    await enter(chat123, "tall-block");
    const tall = await page.evaluate(() => {
      const li = document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:3000"]');
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect();
      box.scrollTop += li.getBoundingClientRect().bottom - (r.top + r.height * 0.4);
      const b = li.getBoundingClientRect();
      return {parts: li.dataset.ids.split(" ").length, height: b.height, root: r.height, shown: Math.min(b.bottom, r.bottom) - Math.max(b.top, r.top)};
    });
    const from8 = await nowMs();
    await waited(from8, 1800);
    const early = await page.evaluate(() => window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes("123@chatroom:3000")));
    t("比消息区高 2 倍以上的块，露出不到半屏（下沿在屏的 40% 处）时，过了 1.8 秒也不标", tall.parts === 40 && tall.height >= tall.root * 2 && tall.shown <= tall.root * 0.42 && !early, {...tall, early});
    await page.evaluate(() => {
      const li = document.querySelector('#inbox-list li.msg[data-ids~="123@chatroom:3000"]');
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect();
      box.scrollTop += li.getBoundingClientRect().bottom - (r.top + r.height * 0.6);   // 下沿移到屏的 60% 处：露出 60% 屏
    });
    await page.waitForFunction(() => window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes("123@chatroom:3000")), null, {timeout: 6000}).catch(() => {});
    const tallSent = (await seenCalls()).find((ids) => ids.includes("123@chatroom:3000"));
    t("滚到露出占满半屏（块的比例才 0.2 上下）：整块 40 条一起标", Boolean(tallSent) && Array.from({length: 40}, (_, i) => "123@chatroom:" + (3000 + i)).every((id) => tallSent.includes(id)), tallSent);

    // 9. 消息右键「标为未读」：要等换一下会话再回来才会又被看到，不是它还露在眼前就马上标回去。
    // 用文件传输助手：它最新一条（自己发的，没有名字行，右键点在气泡上）本来就是已读，这一轮里没报过，tracker 不会因为「报过了」而放过它
    await enter("#monitor?chat=filehelper");
    await page.click(block("filehelper:12") + " .wx-bubble", {button: "right"});
    await pick("menuitem", "标为未读");
    const unreadCall = await lastCall("/api/inbox-unread");
    const w9 = await nowMs();
    await waited(w9, 1800);
    const held = {call: unreadCall?.body, row: (await rows()).find((r) => r.gid === "g2")?.unread,
      block: await page.evaluate(() => document.querySelector('#inbox-list li.msg[data-ids~="filehelper:12"]')?.dataset.unread), sent: await seenCalls()};
    t("看着文件传输助手、右键那条「标为未读」：发 inbox-unread {ids: [filehelper:12]}，左栏随手记的数跟着 +1，1.8 秒后还是未读（没被还露着的那块标回已读）",
      JSON.stringify(held.call) === JSON.stringify({ids: ["filehelper:12"]}) && held.row === "2" && held.block === "true" && held.sent.length === 0, held);
    await hop(page, "#monitor?chat=wxid_wang5");
    await hop(page, "#monitor?chat=filehelper");
    await page.waitForFunction(() => window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes("filehelper:12")), null, {timeout: 6000}).catch(() => {});
    await settle(page);
    t("换一下会话再回到文件传输助手：露着的又会标已读，那块不再是未读", (await page.evaluate(() => document.querySelector('#inbox-list li.msg[data-ids~="filehelper:12"]')?.dataset.unread)) === "false"
      && (await seenCalls()).flat().includes("filehelper:12"), {calls: await seenCalls()});

    // 11. 从别的页回到监控：进来就读一次组摘要，不等下一次轮询（轮询要隔 2 秒、还得等到监控页显示出来才读；不然回来看到的数是上次的）。
    // 先等一次轮询刚走完再换地址：下面 500 毫秒里不会有轮询，能读到的只可能是进页面时自己去读的
    await setFocus(false);
    await go(page, "#chats");
    await rendered(page);
    const justPolled = async () => {
      const n = await page.evaluate(() => window.__mock.gets.state);
      await page.waitForFunction((n) => window.__mock.gets.state > n, n, {timeout: 4000}).catch(() => {});
      await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 100)));  // 这次轮询的回应画完
    };
    const comeBack = async () => {  // 地址换成 #monitor 后 500 毫秒内，左栏有没有变成假数据现在的样子
      await justPolled();
      const before = await page.evaluate(() => window.__mock.gets["inbox-groups"] ?? 0);
      await page.evaluate(() => { location.hash = "#monitor"; });
      const target = listOf(await want());
      const ok = await page.waitForFunction((target) => JSON.stringify([...document.querySelectorAll("#group-list [data-group]")].map((a) => ({gid: a.dataset.group,
        unread: a.querySelector(".wx-unread")?.textContent ?? ""}))) === target, target, {timeout: 500}).then(() => true, () => false);
      await settle(page);
      return {ok, reads: (await page.evaluate(() => window.__mock.gets["inbox-groups"] ?? 0)) - before, rows: await rows()};
    };
    const first11 = await comeBack();
    t("从会话页第一次进监控：500 毫秒内左栏就是假数据现在的样子（不等 2 秒一次的轮询），组摘要只读了一次（没有重复读）",
      first11.ok && first11.reads === 1, {...first11, want: await want()});
    // 去会话页待着的时候别处读完了产品群、算力观察的消息：回来后左栏的未读数马上是新的，不是上次留下的
    await hop(page, "#chats");
    await page.evaluate(() => { for (const m of window.__mock.db.messages) if (m.chat.id === "123@chatroom" || m.chat.id === "789@chatroom") m.read = true; });
    const back11 = await comeBack();
    t("去会话页、别处读完了两个会话，再回监控：500 毫秒内左栏的未读数就是新的（情报群只剩李四那 2 条，旧数不留到下一次刷新），组摘要只读了一次",
      back11.ok && back11.reads === 1 && back11.rows.find((r) => r.gid === "g1")?.unread === "2", back11);

    // 12. 请求量（spec 10.2）：标已读不再重读组摘要（inbox-groups）、会话汇总（inbox-chats），回复里的各组未读数就地改左栏；
    // 收进新消息（inbox_rev + 1）才重读组摘要，两次轮询内正好一次
    const reads = () => page.evaluate(() => ({groups: window.__mock.gets["inbox-groups"] ?? 0, chats: window.__mock.gets["inbox-chats"] ?? 0}));
    const polls = async (n) => {   // 等 n 次轮询走完、画完
      const s = await page.evaluate(() => window.__mock.gets.state);
      await page.waitForFunction(([s, n]) => window.__mock.gets.state >= s + n, [s, n], {timeout: 2500 * n + 2000}).catch(() => {});
      await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 100)));
      await settle(page);
    };
    await setFocus(true);
    await enter("#monitor/g2", "g2-unread");
    const r12 = await reads();
    const unread12 = await page.evaluate(() => window.__mock.db.messages.filter((m) => m.groups.includes("g2") && !m.read).length);
    await waitSeen(1);
    await polls(2);
    const r12b = await reads();
    const seen12 = (await seenCalls()).flat();
    t("打开有 3 条未读的组（随手记），看到即已读标了（inbox-read）之后又过两次轮询：组摘要、会话汇总一次都没重读，左栏的未读数照样落了（和假数据一致）",
      unread12 === 3 && seen12.length > 0 && r12b.groups === r12.groups && r12b.chats === r12.chats && listOf(await rows()) === listOf(await want()),
      {unread12, seen12, r12, r12b, rows: await rows(), want: await want()});
    await justPolled();
    const g12 = (await reads()).groups;
    await page.evaluate(() => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "456@chatroom:33");
      db.messages.push({...structuredClone(base), id: "456@chatroom:40", timestamp: base.timestamp + 60, text: "新收进来的一条", read: true, deliveries: []});
    });
    await polls(2);
    const got12 = await page.evaluate(() => ({groups: window.__mock.gets["inbox-groups"] ?? 0, rev: window.__mock.db.inbox_rev,
      arrived: Boolean(document.querySelector('#inbox-list li.msg[data-ids~="456@chatroom:40"]')),
      sub: document.querySelector('#group-list [data-group="g2"] .row-sub')?.textContent ?? ""}));
    t("收进一条新消息（inbox_rev + 1）：两次轮询内组摘要正好重读一次，消息流里出现了它，左栏随手记的第二行换成它",
      got12.groups - g12 === 1 && got12.arrived && got12.sub === "456@chatroom：新收进来的一条", {g12, ...got12});

    // 13. 看到即已读连着 3 次标失败（spec 10.3）：停下自动标，消息流顶上一行「标已读失败，已暂停自动标记」和「重试」；
    // 之后 3 秒没有新的 inbox-read；点「重试」马上发一次（带没标成的那几条）
    await enter(chat123, "read-fails");
    await page.waitForFunction(() => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length >= 3
      && document.getElementById("monitor-seen-paused")?.checkVisibility(), null, {timeout: 15000}).catch(() => {});
    const stop13 = await page.evaluate(() => {
      const p = document.getElementById("monitor-seen-paused");
      return {shown: Boolean(p?.checkVisibility()), text: p?.textContent.replace(/\s+/g, " ").trim() ?? null,
        sent: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length};
    });
    t("看到即已读连着 3 次标失败：消息流顶上出「标已读失败，已暂停自动标记」和「重试」", stop13.shown && stop13.text === "标已读失败，已暂停自动标记 重试" && stop13.sent === 3, stop13);
    const n13 = (await seenCalls()).length;
    await waited(await nowMs(), 3000);
    const idle13 = (await seenCalls()).length;
    t("  停下之后 3 秒里没有新的 inbox-read（之后的轮询不再让它们重新数）", n13 === 3 && idle13 === n13, {n13, idle13});
    const failed13 = (await seenCalls()).at(-1) ?? [];
    await page.evaluate(() => { window.__mock.db.readFails = false; });
    await page.click("#monitor-seen-retry");
    const quick13 = await page.waitForFunction((n) => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length > n, idle13, {timeout: 500})
      .then(() => true, () => false);
    await settle(page);
    const retry13 = await page.evaluate(() => ({banner: Boolean(document.getElementById("monitor-seen-paused")?.checkVisibility()),
      unread: [...document.querySelectorAll('#inbox-list li.msg[data-unread="true"]')].flatMap((li) => li.dataset.ids.split(" "))}));
    const sent13 = await seenCalls();
    t("  点「重试」：马上发一次 inbox-read，带的是没标成的那几条；这回标成了，那几块不再是未读，提示收起",
      quick13 && sent13.length === idle13 + 1 && same(sent13.at(-1), failed13) && failed13.length > 0 && failed13.every((id) => !retry13.unread.includes(id)) && !retry13.banner,
      {quick13, sent: sent13, retry13});
    // 手动标成功一次，失败计数清零（不只是停下之后）：自动标连着失败 2 次，点「全部标为已读」成功，再来一条新消息、自动标又失败 1 次——没停下
    const seenFailsNow = () => page.evaluate(() => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length);
    await enter(chat123, "read-fails");
    await page.waitForFunction(() => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length >= 2, null, {timeout: 10000}).catch(() => {});
    await settle(page);
    const two13 = await seenFailsNow();
    await page.click("#records-read-all");
    const manual13 = await lastCall("/api/inbox-read");
    await page.evaluate(() => {
      const db = window.__mock.db, base = db.messages.find((m) => m.id === "123@chatroom:1031");
      db.messages.push({...structuredClone(base), id: "123@chatroom:1061", timestamp: base.timestamp + 30, text: "又来一条", links: [], read: false, deliveries: []});
    });
    await page.waitForFunction(() => window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes("123@chatroom:1061")), null, {timeout: 8000}).catch(() => {});
    await settle(page);
    const after3 = await page.evaluate(() => ({banner: Boolean(document.getElementById("monitor-seen-paused")?.checkVisibility()),
      fails: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length,
      newOne: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes("123@chatroom:1061")).length}));
    t("  自动标连着失败 2 次后，手动「全部标为已读」成功了一次：计数清零；再来一条新消息、自动标失败 1 次，不停下（没有提示）",
      two13 === 2 && JSON.stringify(manual13?.body) === JSON.stringify({chat: "123@chatroom"}) && after3.newOne === 1 && after3.fails === 3 && !after3.banner, {two13, manual13: manual13?.body, after3});

    // 停下之前就发出去的一批、停下之后才成功回来：服务好了，看到即已读恢复（提示收起），停下后没标成的那批马上发、标成。
    // 文件传输助手 120 条未读（flood）：第一批（底下露着的）发出去先不回；往上翻一屏，露出的另一批连着失败 3 次停下；再放第一批回来（这时已经不失败了）
    await enter("#monitor?chat=filehelper", "flood,read-fails");
    await page.evaluate(() => {
      let first = true;
      window.__gate = new Promise((resolve) => { window.__release = resolve; });
      window.__mock.db.delay = (url) => {
        if (url.pathname !== "/api/inbox-read" || !first) return 0;
        first = false;
        window.__gated = true;
        return window.__gate;
      };
    });
    await page.waitForFunction(() => window.__gated, null, {timeout: 5000}).catch(() => {});
    await page.evaluate(() => {
      const box = document.getElementById("inbox-scroll");
      box.scrollTop -= box.clientHeight;
    });
    await page.waitForFunction(() => document.getElementById("monitor-seen-paused")?.checkVisibility(), null, {timeout: 15000}).catch(() => {});
    const late13 = await page.evaluate(() => ({banner: Boolean(document.getElementById("monitor-seen-paused")?.checkVisibility()),
      failed: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).map((c) => c.body.ids)}));
    await page.evaluate(() => {
      window.__mock.db.readFails = false;
      window.__release();
    });
    await page.waitForFunction((n) => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length >= n + 2, late13.failed.length, {timeout: 4000}).catch(() => {});
    await settle(page);
    const healed13 = await page.evaluate(() => ({banner: Boolean(document.getElementById("monitor-seen-paused")?.checkVisibility()),
      sent: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).map((c) => c.body.ids),
      unread: [...document.querySelectorAll('#inbox-list li.msg[data-unread="true"]')].flatMap((li) => li.dataset.ids.split(" "))}));
    const lost13 = late13.failed.at(-1) ?? [];
    t("  停下之前发出去的那批停下之后才成功：恢复（提示收起），停下时没标成的那批马上又发了一次、这回标成了（那几块不再是未读）",
      late13.banner && late13.failed.length === 3 && lost13.length > 0 && !healed13.banner && healed13.sent.length >= 5
      && same(healed13.sent[4], lost13) && lost13.every((id) => !healed13.unread.includes(id)),
      {late13, sent: healed13.sent.slice(3), banner: healed13.banner, stillUnread: lost13.filter((id) => healed13.unread.includes(id))});

    // 换了会话也恢复：产品群里又连着失败 3 次停下了，换到算力观察，提示收起，那里露着的未读照常自动标
    await enter(chat123, "read-fails");
    await page.waitForFunction(() => document.getElementById("monitor-seen-paused")?.checkVisibility(), null, {timeout: 15000}).catch(() => {});
    const before13 = (await seenCalls()).length;
    await hop(page, "#monitor?chat=" + enc("789@chatroom"));
    const banner13 = await page.evaluate(() => Boolean(document.getElementById("monitor-seen-paused")?.checkVisibility()));
    await page.waitForFunction((n) => window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length > n, before13, {timeout: 4000}).catch(() => {});
    const resumed13 = (await seenCalls()).slice(before13).flat();
    t("  停下之后换到别的会话（算力观察）：提示收起，那里露着的未读照常自动标（又发了 inbox-read，带的是算力观察的）",
      before13 === 3 && !banner13 && resumed13.length > 0 && resumed13.every((id) => id.startsWith("789@chatroom:")), {before13, banner13, resumed13});
    await setFocus(false);   // 下面的检查照旧在窗口不在前台下跑

    /* ---------- 认出自己（/api/me）、真头像（/api/avatar）、图片按记录里的宽高先占好框、链接卡片缩略图 ---------- */
    {
      // 自己发的那几块：在哪边、绿气泡、名字行写了什么（单个会话里没有名字行）
      const outs = () => page.evaluate(() => {
        const probe = document.createElement("i");
        probe.style.backgroundColor = "var(--wx-bubble-self)";
        document.body.append(probe);
        const want = getComputedStyle(probe).backgroundColor;
        probe.remove();
        return {want, me: window.__mock.gets.me ?? 0, sides: Object.fromEntries([...document.querySelectorAll("#inbox-list li.msg")].map((li) => [li.dataset.ids, li.dataset.side])),
          out: [...document.querySelectorAll('#inbox-list li.msg[data-side="out"]')].map((li) => ({ids: li.dataset.ids,
            bg: getComputedStyle(li.querySelector(".wx-bubble:not(.bare)")).backgroundColor, name: li.querySelector(".wx-msg-name")?.textContent ?? null}))};
      });
      const selfOk = (o, ids) => o.me > 0 && JSON.stringify(o.out.map((b) => b.ids).sort()) === JSON.stringify(ids)
        && o.out.every((b) => b.bg === o.want && !(b.name ?? "").includes("Ray"));
      await stream("#monitor?chat=" + enc("123@chatroom"));
      const solo6 = await outs();
      t("认出自己（GET me 是 wxid_me / Ray）：产品群里自己发的那块在右边（data-side=out）、背景 --wx-bubble-self，没有名字行（不写「Ray」）",
        selfOk(solo6, ["123@chatroom:1020"]) && solo6.out[0].name === null, solo6);
      await stream();
      const all6 = await outs();
      t("「全部」里自己发的两块（产品群、文件传输助手）在右边、绿气泡，名字行只写会话名、不写「Ray」；系统消息（发送人 id 是空串）在左边",
        selfOk(all6, ["123@chatroom:1020", "filehelper:12"]) && all6.sides["456@chatroom:29"] === "in", all6);
      await stream("#monitor", "me-unknown");
      const anon = await outs();
      t("认不出自己（me-unknown：GET me 给两个空串）：一块 data-side=out 都没有，系统消息（发送人 id 也是空串）不在右边，自己发的那条也在左边",
        anon.me > 0 && anon.out.length === 0 && anon.sides["456@chatroom:29"] === "in" && anon.sides["123@chatroom:1020"] === "in", anon);

      // 头像：一块一块滚到眼前（懒加载的这时才取），等它取到或出错（出错时页面已经把图删了）。
      // 该用的微信号：自己用 me.id，群里用发送人的，一对一用会话的；有头像的这几个取到了，404 的、数据坏的（wxid_bad）、空串（系统消息）露出字母方块
      const HAVE = ["wxid_zhang3", "wxid_li4", "wxid_me", "123@chatroom"];
      const faces = () => page.evaluate(async () => {
        const {db} = window.__mock;
        const out = [];
        for (const li of document.querySelectorAll("#inbox-list li.msg")) {
          li.scrollIntoView({block: "center"});
          const img = li.querySelector(".wx-avatar-img");
          if (img && !img.complete) {
            await new Promise((resolve) => {
              for (const type of ["load", "error"]) img.addEventListener(type, resolve, {once: true});
              setTimeout(resolve, 3000);
            });
          }
          await new Promise((resolve) => requestAnimationFrame(resolve));
          const m = db.messages.find((x) => x.id === li.dataset.ids.split(" ")[0]);
          const id = m.sender.id && m.sender.id === db.me.id ? db.me.id : m.chat.kind === "group" ? m.sender.id : m.chat.id;
          const face = li.querySelector(".wx-avatar"), shown = li.querySelector(".wx-avatar-img"), r = face.getBoundingClientRect();
          out.push({block: li.dataset.ids, id, src: shown?.getAttribute("src") ?? null, w: shown?.naturalWidth ?? 0, box: `${r.width}×${r.height}`,
            letter: face.textContent.trim()});
        }
        return out;
      });
      const faceOk = (f) => f.box === "36×36" && (HAVE.includes(f.id) ? f.src === "/api/avatar?u=" + encodeURIComponent(f.id) && f.w > 0 : f.src === null && f.letter !== "");
      const seenFaces = [];
      for (const chat of ["123@chatroom", "456@chatroom"]) {
        await stream("#monitor?chat=" + enc(chat));
        seenFaces.push(...await faces());
      }
      const ids = new Set(seenFaces.map((f) => f.id));
      t("消息流头像：张三、李四、自己（wxid_me）有真头像（img.wx-avatar-img，src 是 /api/avatar?u=<微信号>，取到了）；赵六、周七（404）、吴十（数据坏的）、系统消息（没有微信号）没有图，露出字母方块；头像框都是 36×36",
        ["wxid_zhang3", "wxid_li4", "wxid_me", "wxid_zhao6", "wxid_zhou7", "wxid_bad", ""].every((id) => ids.has(id)) && seenFaces.every(faceOk),
        seenFaces.filter((f) => !faceOk(f)).concat(seenFaces.length ? [] : ["没有块"]));

      // 图片框：记录里带宽高的，<img> 上先写好 width、height，图还没到就占好框。把图片、视频缩略图的请求扣住，画完马上量，量完再放行
      // 扣着的直接在这里回（serve）：handler 返回之后再 fallback，后面的 serve 就回不了了（Route is already handled）。放行之后来的也直接回
      const held = [];
      let holding = true;
      const hold = (url) => url.pathname === "/api/media" && ["img", "video"].includes(url.searchParams.get("k"));
      await page.route(hold, (route) => (holding ? void held.push(route) : serve(route)));
      await page.goto("about:blank");
      await page.goto(`${ORIGIN}/#monitor`, {waitUntil: "domcontentloaded"});  // 扣着图，load 事件可能等不到
      await page.waitForFunction(() => document.querySelector('#inbox-list .part[data-id="456@chatroom:27"]') && document.querySelectorAll("#group-list [data-group]").length > 1,
        null, {timeout: 3000}).catch(() => {});
      if (narrow) await page.click(row(""));
      // 等眼前的缩略图真的发出请求、被扣住了再量（窄窗口里点了「全部」消息区才露出来，懒加载的这时才开始取）
      for (let n = 0; n < 60 && !held.length; n++) await new Promise((resolve) => setTimeout(resolve, 50));
      const FRAMES = {"456@chatroom:25": "220×147", "456@chatroom:26": "147×220", "456@chatroom:27": "60×220", "123@chatroom:1024": "124×220"};
      const frames = await page.evaluate((ids) => Object.fromEntries(ids.map((id) => {
        const img = document.querySelector(`#inbox-list .part[data-id="${id}"] .media-thumb img`), r = img?.getBoundingClientRect();
        return [id, img && {size: `${Math.round(r.width)}×${Math.round(r.height)}`, fit: getComputedStyle(img).objectFit, loaded: img.complete && img.naturalWidth > 0}];
      })), [...Object.keys(FRAMES), "123@chatroom:1025"]);
      holding = false;
      for (const route of held) await serve(route);
      await page.unroute(hold);
      await settle(page);
      const old = frames["123@chatroom:1025"];
      t("图片框（图还没到就量）：300×200 → 220×147、200×300 → 147×220、40×1200 → 60×220、视频 720×1280 → 124×220，定了框的都是 object-fit: cover（缩略图比例和记录的差一点也不拉伸）；没有宽高的旧记录高 160",
        Object.entries(FRAMES).every(([id, size]) => frames[id]?.size === size && !frames[id].loaded && frames[id].fit === "cover")
        && old?.size.endsWith("×160") && !old.loaded && held.length > 0, {frames, held: held.length});

      // 链接卡片缩略图：滚到眼前、等缩略图取到或出错（出错时页面已经换回链接图标）
      const card = (id) => page.evaluate(async (id) => {
        const part = document.querySelector(`#inbox-list .part[data-id="${id}"]`);
        part?.scrollIntoView({block: "center"});
        const img = part?.querySelector("img.card-thumb");
        if (img && !img.complete) {
          await new Promise((resolve) => {
            for (const type of ["load", "error"]) img.addEventListener(type, resolve, {once: true});
            setTimeout(resolve, 3000);
          });
        }
        await new Promise((resolve) => requestAnimationFrame(resolve));
        const c = part?.querySelector(".wx-link-card"), thumb = c?.querySelector("img.card-thumb"), r = thumb?.getBoundingClientRect();
        return {thumb: thumb ? {src: thumb.getAttribute("src"), size: `${r.width}×${r.height}`, w: thumb.naturalWidth, fit: getComputedStyle(thumb).objectFit} : null,
          glyph: Boolean(c?.querySelector(".card-glyph"))};
      }, id);
      const THUMB = "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0";
      await stream("#monitor?chat=" + enc("456@chatroom"));
      const withThumb = await card("456@chatroom:28");
      await stream("#monitor?chat=" + enc("123@chatroom"));
      const without = await card("123@chatroom:1030");
      t("链接卡片：带 thumb_url 的右边是 48×48 的 img.card-thumb（/api/media?k=thumb&p=<网址的 base64url>，取到了、object-fit: cover），没有链接图标；不带的是 .card-glyph",
        withThumb.thumb?.src === "/api/media?k=thumb&p=" + Buffer.from(THUMB).toString("base64url") && withThumb.thumb.size === "48×48" && withThumb.thumb.w > 0
        && withThumb.thumb.fit === "cover" && !withThumb.glyph && !without.thumb && without.glyph, {withThumb, without});
      await stream("#monitor?chat=" + enc("456@chatroom"), "thumb-404");
      const gone = await card("456@chatroom:28");
      t("链接卡片：缩略图取不到（thumb-404，回 404）就换回 .card-glyph，不留破图", !gone.thumb && gone.glyph, gone);
      await shot(page, "monitor-thumbs");
    }
  },
  // 组设置（第一阶段的监控页，搬到齿轮后面）：顶栏「监控中」开关、五块分组表单、底栏；新建、删除、提取历史；未保存就离开先问；出错提示；真头像
  async settings(page, t) {
    const narrow = width < 760;
    // 页面里的 confirm 换成记录 + 固定回答（改了没保存要离开、删组都问）
    const stub = (answer) => page.evaluate((a) => { window.__confirms = []; window.confirm = (m) => { window.__confirms.push(m); return a; }; }, answer);
    const confirms = () => page.evaluate(() => window.__confirms);
    const load = async (hash, variant = "") => { await go(page, hash, variant); await rendered(page); await stub(false); };
    const landed = async (hash) => {
      await page.waitForFunction((h) => location.hash === h, hash, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    const visible = (sel) => page.evaluate((s) => { const e = document.querySelector(s); return Boolean(e) && e.checkVisibility(); }, sel);
    const rect = (sel) => page.evaluate((s) => { const r = document.querySelector(s)?.getBoundingClientRect(); return r ? {left: r.left, right: r.right, top: r.top, bottom: r.bottom} : null; }, sel);
    const paint = (prop, value) => page.evaluate(([p, v]) => {
      const probe = document.createElement("i");
      probe.style[p] = v;
      document.body.append(probe);
      const got = getComputedStyle(probe)[p];
      probe.remove();
      return got;
    }, [prop, value]);
    // 左栏的组（不含置顶的「全部」）：组 id、名字、第二行、是不是选中
    const rows = () => page.$$eval('#group-list .row-button:not([data-group=""])', (as) => as.map((a) => ({gid: a.dataset.group, name: a.querySelector(".row-name")?.textContent,
      sub: a.querySelector(".row-sub")?.textContent, current: a.getAttribute("aria-current")})));
    const rowOf = async (gid) => (await rows()).find((r) => r.gid === gid);
    const posts = async (name) => (await calls(page)).filter((c) => c.path === "/api/" + name);
    const posted = async (name, n) => {  // 第 n 次 POST 发出去、回来、页面安静
      await page.waitForFunction(([p, k]) => window.__calls.filter((c) => c.path === p).length >= k, ["/api/" + name, n], {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    const fields = () => page.evaluate(() => {
      const f = document.getElementById("group-form");
      return {name: f.name.value, types: [...f.querySelectorAll("input[name=types]:checked")].map((b) => b.value), include: f.include.value, exclude: f.exclude.value,
        senders: f.senders.value, poll: f.poll_sec.value, notify: f.notify.checked, archive: f.archive.checked, channels: f.channels.checked,
        dests: [...document.querySelectorAll("#g-dests li")].filter((li) => li.querySelector("input").checked).map((li) => li.dataset.dest),
        chips: [...document.querySelectorAll("#g-chats .chip > span:not(.wx-avatar)")].map((s) => s.textContent)};
    });

    /* 打开 #monitor/g1/settings：左栏情报群选中，右边是它的设置（宽窗口两边并排） */
    await load("#monitor/g1/settings");
    const accent = await paint("backgroundColor", "var(--wx-accent)");
    let list = await rows();
    const at = await where(page);
    const [l, e] = [await rect("#group-list"), await rect("#group-editor")];
    t("#monitor/g1/settings：只有「监控」高亮，左栏情报群选中，右边是它的设置" + (narrow ? "（窄窗口只见设置）" : "，列表和设置并排"),
      at.hash === "#monitor/g1/settings" && at.shown.join() === "monitor-view" && at.current.join() === "nav-monitor" && list.find((r) => r.gid === "g1")?.current === "true"
      && list.filter((r) => r.gid !== "g1").every((r) => r.current === "false") && await visible("#g-title") && (await page.locator("#g-title").textContent()) === "情报群"
      && (narrow ? !await visible("#group-list") : l && e && l.right <= e.left + 1), {at, list, l, e});
    // 组头像：浅色底 + 文件夹图标，颜色都来自 CSS 变量（图标是 currentColor，不写死色值）
    const av = await page.evaluate(() => {
      const box = document.querySelector('#group-list [data-group="g1"] .wx-avatar');
      const cs = getComputedStyle(box);
      return {hue: box.dataset.hue, color: cs.color, bg: cs.backgroundColor, folder: box.classList.contains("folder"),
        fills: [...box.querySelectorAll("svg *")].map((n) => n.getAttribute("fill") ?? n.getAttribute("stroke") ?? "")};
    });
    const [hue, hueBg] = [await paint("color", `var(--wx-hue-${av.hue})`), await paint("backgroundColor", `var(--wx-hue-${av.hue})`)];
    t("组头像：浅色底（不是色板的饱和色）、图标用色板色，图标 fill 是 currentColor、没写死色值", av.folder && av.color === hue && av.bg !== hueBg && av.fills.length > 0 && av.fills.every((f) => f === "currentColor"), {hue, hueBg, ...av});

    await shot(page, "monitor");

    /* 顶栏：组名 + 「监控中」开关（调 group-run，替代原来的开始/暂停按钮） */
    const head = await page.evaluate(() => {
      const run = document.getElementById("monitor-run");
      return {title: document.getElementById("g-title").textContent, type: run.type, role: run.getAttribute("role"), checked: run.checked, label: run.closest("label")?.textContent.trim(),
        shown: run.getClientRects().length > 0, status: document.getElementById("g-status").textContent,
        back: document.getElementById("g-back").getClientRects().length > 0, oldRun: Boolean(document.getElementById("inbox-run"))};
    });
    t("顶栏：组名「情报群」，右边是写着「监控中」的开关（checkbox + role=switch），g1 在监控所以是开的，状态点写「监控中 · 每 30 秒」",
      head.title === "情报群" && head.type === "checkbox" && head.role === "switch" && head.checked && head.label === "监控中" && head.shown && head.status === "监控中 · 每 30 秒" && !head.oldRun, head);
    t(narrow ? "窄窗口：顶栏左边有「返回」" : "宽窗口：不出「返回」", head.back === narrow, head.back);
    await page.locator("#monitor-run").click();
    await posted("group-run", 1);
    let toggled = await posts("group-run");
    t("拨关开关：group-run 的参数是 {id: g1, running: false}（和原来 toggleRun 发的一样）", JSON.stringify(toggled.map((c) => c.body)) === JSON.stringify([{id: "g1", running: false}]), toggled);
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .row-sub')?.textContent === "已暂停", null, {timeout: 3000}).catch(() => {});
    const off = await page.evaluate(() => ({checked: document.getElementById("monitor-run").checked, status: document.getElementById("g-status").textContent}));
    t("拨完：开关是关的，状态点写「已暂停」，列表上这一行跟着变成「已暂停」", !off.checked && off.status === "已暂停" && (await rowOf("g1"))?.sub === "已暂停", {off, row: await rowOf("g1")});
    await page.locator("#monitor-run").click();
    await posted("group-run", 2);
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .row-sub')?.textContent !== "已暂停", null, {timeout: 3000}).catch(() => {});
    toggled = await posts("group-run");
    t("再拨开：group-run 发 running: true，这一行回到最新一条的预览（不再写「已暂停」）",
      JSON.stringify(toggled.at(-1).body) === JSON.stringify({id: "g1", running: true}) && (await rowOf("g1"))?.sub.startsWith("产品群·汽车AI："), {last: toggled.at(-1), row: await rowOf("g1")});

    /* 表单：五块，小标题按顺序；每个字段在该在的块里 */
    const form = await page.evaluate(() => {
      const titles = [...document.querySelectorAll("#group-editor .wx-group-title")];
      const block = (sel) => document.querySelector(sel)?.closest(".wx-group")?.querySelector(".wx-group-title")?.textContent.trim();
      return {titles: titles.map((h) => h.textContent.trim()), tops: titles.map((h) => h.getBoundingClientRect().top),
        where: {name: block("#g-name"), chats: block("#g-chats-add"), types: block("#g-types"), include: block('input[name="include"]'), exclude: block('input[name="exclude"]'),
          senders: block('input[name="senders"]'), dests: block("#g-dests"), destAdd: block("#g-dest-add"), poll: block("#g-poll"), notify: block('input[name="notify"]'),
          archive: block('input[name="archive"]'), channels: block('input[name="channels"]'), activity: block("#activity-list")},
        open: document.getElementById("g-activity-box").open};
    });
    t("表单五块的小标题按顺序：会话、只转发、发到、节奏与提醒、最近活动，从上到下排",
      JSON.stringify(form.titles) === JSON.stringify(["会话", "只转发", "发到", "节奏与提醒", "最近活动"]) && form.tops.every((y, i) => i === 0 || y > form.tops[i - 1]), form);
    t("字段在各自的块里：名称、会话在「会话」；类型、关键词、只看这些人在「只转发」；目的地在「发到」；间隔、提醒、存 JSON、视频号下载在「节奏与提醒」；活动在「最近活动」",
      JSON.stringify(form.where) === JSON.stringify({name: "会话", chats: "会话", types: "只转发", include: "只转发", exclude: "只转发", senders: "只转发", dests: "发到", destAdd: "发到",
        poll: "节奏与提醒", notify: "节奏与提醒", archive: "节奏与提醒", channels: "节奏与提醒", activity: "最近活动"}), form.where);
    const closedBefore = !await visible("#activity-list li");
    await page.locator("#g-activity-box > summary").click();
    const openedAfter = await page.evaluate(() => ({open: document.getElementById("g-activity-box").open, items: document.querySelectorAll("#activity-list li").length,
      shown: document.querySelector("#activity-list li")?.getClientRects().length > 0}));
    t("「最近活动」默认收起（<details> 没有 open、列表看不见），点开后列出 g1 的三条活动",
      form.open === false && closedBefore && openedAfter.open && openedAfter.items === 3 && openedAfter.shown, {open: form.open, closedBefore, openedAfter});
    await page.locator("#g-activity-box > summary").click();  // 再收起

    const measureFoot = () => page.evaluate(() => {
      const box = (id) => { const e = document.getElementById(id); const r = e.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, shown: e.getClientRects().length > 0, text: e.textContent.trim(), color: getComputedStyle(e).color}; };
      const bar = document.querySelector(".wx-form-bar");
      return {del: box("g-delete"), bf: box("g-save-backfill"), save: box("g-save"), state: box("g-save-state"), form: document.getElementById("group-form").getBoundingClientRect().bottom,
        bar: {right: bar.getBoundingClientRect().right, padR: parseFloat(getComputedStyle(bar).paddingRight)}};
    });
    const foot = await measureFoot();
    const red = await paint("color", "var(--wx-red)");
    t("底栏：左边红字「删除这个组」，右边依次是「保存并提取历史」「保存」，保存在最右、都看得见",
      foot.del.text === "删除这个组" && foot.bf.text === "保存并提取历史" && foot.save.text === "保存" && foot.del.shown && foot.bf.shown && foot.save.shown && foot.del.color === red
      && foot.del.left < foot.bf.left && foot.bf.left < foot.save.left && foot.save.right >= Math.max(foot.del.right, foot.bf.right), {red, ...foot});
    t("底栏贴在设置的最下面，不随表单滚走", foot.save.top > 0 && Math.abs(foot.form - foot.save.bottom) < 40, foot);
    const edge = foot.bar.right - foot.bar.padR;
    t("底栏左右分开：「删除这个组」在左，「保存并提取历史」「保存」靠最右（中间空开；「保存」的右边缘贴着底栏内容区右边，差不超过 2px）",
      foot.bf.left - foot.del.right > (narrow ? 20 : 100) && Math.abs(foot.save.right - edge) <= 2, {gap: foot.bf.left - foot.del.right, saveRight: foot.save.right, edge});

    // 表单的值：g1、g2 都照原来的填
    const f1 = await fields();
    t("g1 的表单照 mock 填好：名称、三个会话标签、勾了机器人和研究库、没有类型限制、跟随全局间隔、不弹通知、存 JSON 开、视频号自动下载开",
      JSON.stringify(f1) === JSON.stringify({name: "情报群", types: [], include: "", exclude: "", senders: "", poll: "", notify: false, archive: true, channels: true,
        dests: ["web1", "imp1"], chips: ["产品群·汽车AI", "算力观察", "李四"]}), f1);
    // 「发到」每个目的地：名字、最近一次发送状态（发件流里读的：机器人发出过、研究库有搁置的批次、拉取口被取走过）
    await page.waitForFunction(() => document.querySelectorAll("#g-dests .dest-last").length === 3
      && [...document.querySelectorAll("#g-dests .dest-last")].every((e) => e.textContent), null, {timeout: 3000}).catch(() => {});
    const dests = await page.$$eval("#g-dests li", (lis) => lis.map((li) => ({id: li.dataset.dest, name: li.querySelector(".dest-name")?.textContent, last: li.querySelector(".dest-last")?.textContent,
      ok: li.querySelector(".dest-last")?.dataset.ok, queue: li.querySelector(".dest-queue")?.textContent})));
    t("「发到」：三个目的地各有名字和最近一次发送状态（机器人发出过、研究库搁置了一批标红、拉取口被取走过），排队数还在",
      JSON.stringify(dests.map((d) => [d.id, d.name, d.ok, d.queue])) === JSON.stringify([["web1", "我的机器人", "true", "排队 2 · 失败 0"], ["imp1", "研究库", "false", "排队 0 · 失败 1"], ["pull1", "本机拉取", "true", "排队 1 · 失败 0"]])
      && dests[0].last.startsWith("最近一次发出") && dests[2].last.startsWith("最近一次被取走"), dests);
    const icons = await page.$$eval("#g-dests li", (lis) => lis.map((li) => {
      const [box, icon, name] = [li.querySelector("input"), li.querySelector(".dest-icon"), li.querySelector(".dest-name")];
      const svg = icon?.querySelector("svg");
      return {id: li.dataset.dest, type: icon?.dataset.type, d: svg?.querySelector("path")?.getAttribute("d") ?? "", stroke: svg?.getAttribute("stroke") ?? "", fill: svg?.getAttribute("fill") ?? "",
        shown: Boolean(icon) && icon.getClientRects().length > 0 && Boolean(svg?.getClientRects().length), color: icon ? getComputedStyle(icon).color : "",
        order: Boolean(icon) && box.getBoundingClientRect().right <= icon.getBoundingClientRect().left && icon.getBoundingClientRect().right <= name.getBoundingClientRect().left};
    }));
    const dim = await paint("color", "var(--wx-text-2)");
    t("「发到」每行都有一个类型小图标：线条 SVG（stroke 是 currentColor、不填色），颜色是 --wx-text-2，在勾选框和名字之间，三种类型图形各不一样",
      icons.length === 3 && icons.every((i) => i.shown && i.d && i.stroke === "currentColor" && i.fill === "none" && i.color === dim && i.order) && new Set(icons.map((i) => i.d)).size === 3
      && JSON.stringify(icons.map((i) => i.type)) === JSON.stringify(["webhook", "weimporter", "pull"]), {dim, icons});
    await shot(page, "monitor-form");
    // 看着组设置时发件流跟着轮询刷新（别处只隔 15 秒读一次）：假数据里机器人排队改成 5，几秒内页面跟上
    await page.evaluate(() => { window.__mock.db.outbox.web1.queued = 5; });
    await page.waitForFunction(() => document.querySelector('#g-dests [data-dest="web1"] .dest-queue')?.textContent === "排队 5 · 失败 0", null, {timeout: 6000}).catch(() => {});
    const live = await page.evaluate(() => document.querySelector('#g-dests [data-dest="web1"] .dest-queue')?.textContent);
    t("看着组设置时，目的地的排队数跟着发件流刷新（排队 2 → 5）", live === "排队 5 · 失败 0", live);

    await hop(page, "#monitor/g2/settings");
    const f2 = await fields();
    t("g2 的表单照 mock 填好：只转发文字和链接、包含「配额」、排除「广告」、间隔 60 秒、弹通知、视频号自动下载关、只发到拉取口",
      JSON.stringify(f2) === JSON.stringify({name: "随手记", types: ["text", "link"], include: "配额", exclude: "广告", senders: "", poll: "60", notify: true, archive: true, channels: false,
        dests: ["pull1"], chips: ["文件传输助手", "456@chatroom"]}), f2);
    const g2 = await rows();
    t("换到 g2：列表里 g2 选中、顶栏组名跟着变", g2.find((r) => r.gid === "g2")?.current === "true" && g2.find((r) => r.gid === "g1")?.current === "false"
      && (await page.locator("#g-title").textContent()) === "随手记", g2);

    /* 选中行：整行绿底（--wx-accent）；宽窗口里看着设置点列表里的组：去那个组的消息 */
    const bg = await page.evaluate(() => getComputedStyle(document.querySelector('#group-list [aria-current="true"]')).backgroundColor);
    t("选中的行是 --wx-accent 的绿底", bg === accent, {bg, accent});
    if (!narrow) {
      await page.locator('#group-list [data-group="g3"]').click();
      await landed("#monitor/g3");
      const g3 = await rows();
      t("看着设置点列表里的「供应链」：地址 #monitor/g3（它的消息）、这一行选中、设置收起",
        g3.find((r) => r.gid === "g3")?.current === "true" && !await visible("#group-editor") && await visible("#monitor-stream"), g3);
    }
    await hop(page, "#monitor/g3/settings");
    t("供应链的设置：组名「供应链」，已暂停，开关是关的", (await page.locator("#g-title").textContent()) === "供应链" && !(await page.locator("#monitor-run").isChecked()),
      await page.locator("#g-title").textContent());

    /* 改了没保存：去点「视频号」、或在页面里换成旧地址，都先问；取消后还在这个组、改动还在 */
    await hop(page, "#monitor/g1/settings");
    await stub(false);
    await page.fill("#g-name", "情报群改");
    const dirty = await page.evaluate(() => ({text: document.getElementById("g-save-state").textContent, save: !document.getElementById("g-save").disabled}));
    t("改了组名：底栏写「有改动未保存」，「保存」可点", dirty.text === "有改动未保存" && dirty.save, dirty);
    const foot2 = await measureFoot();
    t("提示文字出现时底栏不跳：「保存并提取历史」「保存」的横向位置不动，提示在它们前面（宽窗口在左边，窄窗口在上一行）",
      foot2.state.shown && Math.abs(foot2.bf.left - foot.bf.left) <= 1.5 && Math.abs(foot2.save.left - foot.save.left) <= 1.5 && Math.abs(foot2.del.left - foot.del.left) <= 1.5
      && (narrow ? foot2.state.bottom <= foot2.bf.top + 1 : foot2.state.right <= foot2.bf.left + 1), {before: foot, after: foot2});
    await page.evaluate(() => document.getElementById("nav-channels").click());
    await settle(page);
    let kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms}));
    t("改了组名不保存，点「视频号」→ 出确认框；取消后仍在 #monitor/g1/settings，改动还在",
      kept.confirms.length === 1 && kept.confirms[0].includes("还没保存") && kept.hash === "#monitor/g1/settings" && kept.name === "情报群改", kept);
    await page.evaluate(() => { location.hash = "#inbox/g1/settings"; });
    await page.waitForFunction(() => window.__confirms.length >= 2, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms, shown: !document.getElementById("monitor-view").hidden}));
    t("改了没保存，把地址换成旧地址 #inbox/g1/settings → 同样先问；取消后仍在 #monitor/g1/settings，改动还在",
      kept.confirms.length === 2 && kept.hash === "#monitor/g1/settings" && kept.name === "情报群改" && kept.shown, kept);
    await stub(true);
    await page.evaluate(() => document.getElementById("nav-chats").click());
    await landed("#chats");
    const left = await where(page);
    t("确认放弃修改后才离开：去了会话页，监控页的设置收起来", left.hash === "#chats" && left.shown.join() === "chats-view" && (await confirms()).length === 1, {left, confirms: await confirms()});

    /* 保存并提取历史：已有的组没改动直接打开对话框；改了的先存再打开；进度行在设置里 */
    await load("#monitor/g1/settings");
    await page.locator("#g-save-backfill").click();
    await page.waitForFunction(() => document.getElementById("backfill-dialog").open, null, {timeout: 3000}).catch(() => {});
    let bf = await page.evaluate(() => ({open: document.getElementById("backfill-dialog").open, group: document.getElementById("bf-group").textContent}));
    t("已有的组、没改动：点「保存并提取历史」直接打开提取历史对话框（不发 group-save）", bf.open && bf.group === "情报群" && (await posts("group-save")).length === 0, {bf, saves: await posts("group-save")});
    await page.locator("#bf-close").click();
    await page.fill("#g-name", "情报群2");
    await page.locator("#g-save-backfill").click();
    await posted("group-save", 1);
    await page.waitForFunction(() => document.getElementById("backfill-dialog").open, null, {timeout: 3000}).catch(() => {});
    bf = await page.evaluate(() => ({open: document.getElementById("backfill-dialog").open, group: document.getElementById("bf-group").textContent,
      title: document.getElementById("g-title").textContent, row: document.querySelector('#group-list [data-group="g1"] .row-name').textContent}));
    const saved = (await posts("group-save")).map((c) => [c.body.id, c.body.name]);
    t("改了组名再点「保存并提取历史」：先存（group-save）、再打开对话框，标题和列表里是新名字",
      bf.open && bf.group === "情报群2" && bf.title === "情报群2" && bf.row === "情报群2" && JSON.stringify(saved) === JSON.stringify([["g1", "情报群2"]]), {bf, saved});
    await page.locator("#bf-close").click();
    // 进度行（扫好了等确认的任务）在设置里：提取历史的进度行搬进了监控页右栏
    await page.evaluate(() => window.__mock.db.jobs.push({id: 1, group_id: "g1", state: "ready", start_ts: null, then_run: false, total: 4, queued: 0, zip: "", zip_error: "", error: "", eta_min: null,
      clamped_from: null, chats: [{id: "123@chatroom", name: "产品群·汽车AI", end_ts: window.__mock.T0 + 1, count: 4, done_until: 0, error: ""}]}));
    await hop(page, "#monitor/g2/settings");
    await hop(page, "#monitor/g1/settings");
    await page.waitForFunction(() => !document.getElementById("backfill-row").hidden, null, {timeout: 3000}).catch(() => {});
    const row = await page.evaluate(() => ({inEditor: Boolean(document.querySelector("#group-editor #backfill-row #bf-row-progress")), shown: !document.getElementById("backfill-row").hidden,
      text: document.getElementById("bf-row-text").textContent, open: document.getElementById("bf-row-open").textContent}));
    t("提取历史的进度行在监控页右栏（#group-editor 里，带 #bf-row-progress），有任务时显示进度文字和「查看并确认」",
      row.inEditor && row.shown && row.text.includes("提取历史：扫好了") && row.open === "查看并确认", row);
    await hop(page, "#monitor/g2/settings");
    t("换到没有任务的组：进度行收起", !(await visible("#backfill-row")), await visible("#backfill-row"));
    // 在这个组里开始提取：对话框关了以后进度行靠轮询接着更新（backfill.js 只在监控页看着这个组时才读）：正在扫描 → 扫好了，等确认
    await page.locator("#g-save-backfill").click();
    await page.waitForFunction(() => document.getElementById("backfill-dialog").open, null, {timeout: 3000}).catch(() => {});
    await page.locator("#bf-go").click();
    await posted("backfill-start", 1);
    await page.locator("#bf-close").click();
    await page.waitForFunction(() => document.getElementById("bf-row-text").textContent.includes("扫好了"), null, {timeout: 8000}).catch(() => {});
    const polled = await page.evaluate(() => ({shown: !document.getElementById("backfill-row").hidden, text: document.getElementById("bf-row-text").textContent, dialog: document.getElementById("backfill-dialog").open}));
    t("开始提取后关掉对话框：监控页上的进度行接着靠轮询更新到「扫好了」", polled.shown && !polled.dialog && polled.text.includes("提取历史：扫好了"), polled);

    /* 新建：「+」→ #monitor/new，空表单；保存后列表多一行 */
    await load("#monitor");
    await page.locator("#group-add").click();
    await landed("#monitor/new");
    const blank = await page.evaluate(() => ({title: document.getElementById("g-title").textContent, name: document.getElementById("g-name").value, chips: document.querySelectorAll("#g-chats .chip").length,
      save: document.getElementById("g-save").textContent, del: document.getElementById("g-delete").textContent, bf: document.getElementById("g-save-backfill").getClientRects().length > 0,
      run: document.getElementById("monitor-run").getClientRects().length > 0, add: document.getElementById("group-add").getAttribute("aria-current"),
      rows: [...document.querySelectorAll("#group-list .row-button")].filter((a) => a.getAttribute("aria-current") === "true").length}));
    t("「+」→ #monitor/new：空表单，标题「新建监控组」，按钮是「放弃新建」「保存并提取历史」「保存并开始」，没有开关，「+」高亮、列表没选中的行",
      blank.title === "新建监控组" && blank.name === "" && blank.chips === 0 && blank.save === "保存并开始" && blank.del === "放弃新建" && blank.bf && !blank.run && blank.add === "true" && blank.rows === 0, blank);
    await shot(page, "monitor-new");
    const pick = async (name) => {
      await page.locator("#g-chats-add").click();
      await page.locator("#chat-list .session", {hasText: name}).locator("input").check();
      await page.locator("#chat-done").click();
    };
    await page.fill("#g-name", "新组");
    await pick("李四");
    t("选好会话：组名后的标签是「李四」", JSON.stringify((await fields()).chips) === JSON.stringify(["李四"]), await fields());
    await page.locator("#g-save").click();
    await posted("group-run", 1);
    await landed("#monitor/g4n/settings");
    list = await rows();
    const create = await posts("group-save");
    t("保存并开始：发 group-save（名称、会话）、再发 group-run 开始监控，地址 #monitor/g4n/settings（这个组的设置），列表最后多一行「新组」（还没收过消息）并选中",
      create.length === 1 && create[0].body.name === "新组" && JSON.stringify(create[0].body.chats) === JSON.stringify(["wxid_li4"]) && !("id" in create[0].body)
      && JSON.stringify((await posts("group-run")).map((c) => c.body)) === JSON.stringify([{id: "g4n", running: true}])
      && list.length === 4 && list[3].name === "新组" && list[3].sub === "1 个会话 · 监控中" && list[3].current === "true", {create, list});
    // 新建的「保存并提取历史」：存好、换到这个组、再打开提取历史对话框（hashchange 之后）
    await hop(page, "#monitor/new");
    await page.fill("#g-name", "新组2");
    await pick("算力观察");
    await page.locator("#g-save-backfill").click();
    await page.waitForFunction(() => document.getElementById("backfill-dialog").open, null, {timeout: 3000}).catch(() => {});
    bf = await page.evaluate(() => ({hash: location.hash, open: document.getElementById("backfill-dialog").open, group: document.getElementById("bf-group").textContent,
      title: document.getElementById("g-title").textContent}));
    t("新建的「保存并提取历史」：存好、换到 #monitor/g5n/settings（新组2 的设置，进度行在这里），然后打开提取历史对话框",
      bf.hash === "#monitor/g5n/settings" && bf.open && bf.group === "新组2" && bf.title === "新组2" && (await posts("group-save")).length === 2, bf);
    await page.locator("#bf-close").click();
    // 放弃新建：不问，回到 #monitor
    await hop(page, "#monitor/new");
    await stub(false);
    await page.locator("#g-delete").click();
    await landed("#monitor");
    t("「放弃新建」：没有确认框，回到监控页 #monitor", (await confirms()).length === 0 && (await where(page)).shown.join() === "monitor-view", {confirms: await confirms(), at: await where(page)});

    /* 删除：问一句，group-delete，列表少一行 */
    await hop(page, "#monitor/g3/settings");
    await stub(true);
    await page.locator("#g-delete").click();
    await posted("group-delete", 1);
    await landed("#monitor");
    list = await rows();
    const del = await posts("group-delete");
    t("删除「供应链」：确认框问一句，发 group-delete {id: g3}，列表少一行，回到监控页",
      (await confirms()).length === 1 && (await confirms())[0].includes("供应链") && JSON.stringify(del.map((c) => c.body)) === JSON.stringify([{id: "g3"}])
      && !list.some((r) => r.gid === "g3") && (await where(page)).shown.join() === "monitor-view", {confirms: await confirms(), del, list});

    /* 窄窗口：设置的「返回」回这个组的消息；改了没保存先问 */
    if (narrow) {
      await load("#monitor/g2/settings");
      let pane = await page.evaluate(() => ({list: document.getElementById("group-list").getClientRects().length > 0, editor: document.getElementById("group-editor").getClientRects().length > 0,
        back: document.getElementById("g-back").getClientRects().length > 0, pane: document.getElementById("monitor-view").dataset.pane}));
      t("窄窗口：#monitor/g2/settings 只见设置（列表藏起来），顶栏有「返回」", pane.editor && !pane.list && pane.back && pane.pane === "settings", pane);
      await page.fill("#g-name", "随手记改");
      await page.locator("#g-back").click();
      await settle(page);
      kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms}));
      t("窄窗口：改了没保存点「返回」→ 先问；取消后还在 #monitor/g2/settings、改动还在", kept.confirms.length === 1 && kept.hash === "#monitor/g2/settings" && kept.name === "随手记改", kept);
      await stub(true);
      await page.locator("#g-back").click();
      await landed("#monitor/g2");
      pane = await page.evaluate(() => ({stream: document.getElementById("monitor-stream").getClientRects().length > 0, editor: document.getElementById("group-editor").getClientRects().length > 0,
        pane: document.getElementById("monitor-view").dataset.pane, focus: document.activeElement?.id}));
      t("窄窗口：确认后「返回」回到这个组的消息 #monitor/g2，设置藏起来，焦点在消息的标题上", pane.stream && !pane.editor && pane.pane === "stream" && pane.focus === "monitor-title", pane);
      await shot(page, "monitor-list");
    }

    /* 四种目的地类型（多一个前哨链接网关）：每种一个图标，图形各不一样 */
    await load("#monitor/g1/settings", "all-dest-types");
    await page.waitForFunction(() => document.querySelectorAll("#g-dests li").length === 4, null, {timeout: 3000}).catch(() => {});
    const kinds = await page.$$eval("#g-dests li", (lis) => lis.map((li) => ({id: li.dataset.dest, type: li.querySelector(".dest-icon")?.dataset.type, d: li.querySelector(".dest-icon svg path")?.getAttribute("d") ?? ""})));
    t("四种目的地类型（webhook、WeImporter、拉取口、前哨链接网关）每行一个图标，图形各不一样",
      JSON.stringify(kinds.map((k) => k.type)) === JSON.stringify(["webhook", "weimporter", "pull", "qianshao"]) && kinds.every((k) => k.d) && new Set(kinds.map((k) => k.d)).size === 4, kinds);

    /* 一个组都没有：列表写提示，宽窗口右边是引导，点「新建监控组」去 #monitor/new */
    await load("#monitor", "no-groups");
    const none = await page.evaluate(() => ({hash: location.hash, rows: [...document.querySelectorAll("#group-list .row-button")].map((a) => a.dataset.group),
      hint: document.getElementById("group-empty").hidden ? "" : document.getElementById("group-empty").textContent,
      guide: document.getElementById("monitor-empty").getClientRects().length > 0, editor: document.getElementById("group-editor").getClientRects().length > 0,
      stream: document.getElementById("monitor-stream").getClientRects().length > 0}));
    t("没有监控组：停在 #monitor，列表只有「全部」一行并写提示；宽窗口右边显示「新建监控组」的引导（不是消息流），窄窗口只见列表",
      none.hash === "#monitor" && none.rows.join() === "" && none.rows.length === 1 && none.hint.includes("还没有监控组") && !none.editor && !none.stream && none.guide === !narrow, none);
    await shot(page, "monitor-empty");
    if (!narrow) {
      await page.locator("#monitor-empty a").click();
      await landed("#monitor/new");
      t("点引导里的「新建监控组」→ #monitor/new，出空表单", (await page.locator("#g-title").textContent()) === "新建监控组" && await visible("#group-editor"), await where(page));
    }

    /* 出错提示：窄栏变红的那个错误是这个组的，设置顶栏下面写原因（和消息流顶栏的出错提示同一句话），「最近活动」跟着展开；
       侧栏状态点、旧地址 #inbox/<组>/settings 都落在这里，用户一眼看到错在哪 */
    const alertOf = () => page.evaluate(() => {
      const a = document.getElementById("g-alert"), head = document.querySelector("#group-editor > .editor-head"), box = document.getElementById("g-activity-box");
      return {exists: Boolean(a), hidden: a?.hidden ?? true, shown: Boolean(a) && a.checkVisibility(), text: a?.textContent ?? "", role: a?.getAttribute("role"), cls: a?.className,
        under: Boolean(a) && a.previousElementSibling === head && Math.abs(a.getBoundingClientRect().top - head.getBoundingClientRect().bottom) <= 1,
        open: box.open, errorRow: document.querySelector('#activity-list li[data-kind="error"]')?.checkVisibility() ?? false};
    });
    await load("#monitor", "chat-error");
    await hop(page, "#inbox/g1/settings");
    await landed("#monitor/g1/settings");
    await page.waitForFunction(() => !document.getElementById("g-alert")?.hidden, null, {timeout: 3000}).catch(() => {});
    const errOn = await alertOf();
    t("最新的错误是 g1 的：旧地址 #inbox/g1/settings 落在 #monitor/g1/settings，设置顶栏正下方出红条（role=alert、用 .inbox-alert），写「出错了（时间）：会话 · 原因」",
      (await where(page)).hash === "#monitor/g1/settings" && errOn.shown && errOn.role === "alert" && errOn.cls === "inbox-alert" && errOn.under
      && errOn.text === "出错了（09:59:55）：产品群·汽车AI · 1 → 研究库：连接失败：对方没有回应", errOn);
    t("出错的组「最近活动」自动展开，出错那一行看得见", errOn.open && errOn.errorRow, errOn);
    await shot(page, "monitor-error");
    // 用户收起来的，下一次轮询不再替他展开（同一个错误只展开一次）
    await page.locator("#g-activity-box > summary").click();
    const polls = await page.evaluate(() => window.__mock.gets.state);
    await page.waitForFunction((n) => window.__mock.gets.state > n, polls, {timeout: 5000}).catch(() => {});
    await settle(page);
    t("用户把「最近活动」收起来之后，下一次轮询不再展开它，红条还在", !(await alertOf()).open && (await alertOf()).shown, await alertOf());
    // 错误过了一轮（上次检查已在它之后一个多检查间隔）：下一次轮询红条撤了
    await page.evaluate(() => { window.__mock.db.last_check = "10:05:00"; });
    await page.waitForFunction(() => document.getElementById("g-alert")?.hidden, null, {timeout: 5000}).catch(() => {});
    const errOld = await alertOf();
    t("错误已不算「最近」（上次检查在它之后一个多检查间隔）：下一次轮询红条撤掉", errOld.exists && errOld.hidden && errOld.text === "", errOld);
    await load("#monitor/g1/settings", "chat-error");
    await hop(page, "#monitor/g2/settings");
    const errOther = await alertOf();
    t("同一个错误换到别的组（g2）：红条不出", errOther.exists && errOther.hidden && errOther.text === "", errOther);
    await load("#inbox/g1/settings");
    await landed("#monitor/g1/settings");
    const errNone = await alertOf();
    t("没有出错的活动：g1 没有红条，「最近活动」默认收起", errNone.exists && errNone.hidden && errNone.text === "" && !errNone.open, errNone);

    /* 真头像：组设置里的会话标签、「选择会话」对话框的行，用会话的微信号 */
    await load("#monitor/g1/settings");
    const chipFace = await page.evaluate(() => {
      const chip = [...document.querySelectorAll("#g-chats .chip")].find((c) => c.textContent.includes("李四"));
      const img = chip?.querySelector(".wx-avatar-img");
      return {src: img?.getAttribute("src") ?? null, w: img?.naturalWidth ?? 0};
    });
    t("组设置的会话标签「李四」带真头像（/api/avatar?u=wxid_li4，取到了）", chipFace.src === "/api/avatar?u=wxid_li4" && chipFace.w > 0, chipFace);
    await page.locator("#g-chats-add").click();
    await settle(page);
    const rowFace = await page.evaluate(() => {
      const row = [...document.querySelectorAll("#chat-list .session")].find((li) => li.querySelector(".session-name")?.textContent === "李四");
      const img = row?.querySelector(".wx-avatar-img"), r = row?.querySelector(".wx-avatar").getBoundingClientRect();
      return {open: document.getElementById("chat-dialog").open, src: img?.getAttribute("src") ?? null, w: img?.naturalWidth ?? 0, box: r && `${r.width}×${r.height}`};
    });
    await shot(page, "monitor-chat-dialog");
    await page.keyboard.press("Escape");
    t("「选择会话」对话框：李四那行有真头像（/api/avatar?u=wxid_li4，取到了），头像框 36×36",
      rowFace.open && rowFace.src === "/api/avatar?u=wxid_li4" && rowFace.w > 0 && rowFace.box === "36×36", rowFace);
  },
};
const PAGES = {
  // 左侧栏、地址、整体样式
  async nav(page, t) {
    // 页面里记下走过的地址：旧地址是 location.replace 换成新地址的，会有一次 hashchange
    await page.addInitScript(() => {
      window.__hashes = [location.hash];
      addEventListener("hashchange", (e) => window.__hashes.push(new URL(e.newURL).hash));
    });
    await go(page);
    const hidden = await page.locator("#console").getAttribute("hidden");
    t("控制台显示出来（#console 没有 hidden）", hidden === null, {hidden});
    const home = await where(page);
    t("不带地址打开：默认进会话页（地址换成 #chats，只有「会话」高亮）", home.hash === "#chats" && home.current.join() === "nav-chats" && home.shown.join() === "chats-view", home);
    const start = await page.getAttribute("#setup-start", "href");
    t("设置向导的「开始使用」也去会话页（#chats）", start === "#chats", start);
    await shot(page, "nav");

    // 一个 CSS 值的计算结果（变量、颜色都换成 rgb(...)）
    const resolve = (prop, value) => page.evaluate(([p, v]) => {
      const probe = document.createElement("i");
      probe.style[p] = v;
      document.body.append(probe);
      const got = getComputedStyle(probe)[p];
      probe.remove();
      return got;
    }, [prop, value]);
    const accent = await resolve("color", "var(--wx-accent)");

    /* 左侧栏：六个图标位（记录并进了监控，联系人是新的通讯录） */
    const NAMES = ["会话", "联系人", "监控", "视频号", "目的地", "设置"];
    const IDS = ["chats", "contacts", "monitor", "channels", "destinations", "settings"];
    const slots = await page.$$eval("#views > a", (links) => links.map((a) => ({
      id: a.id, title: a.title, label: a.getAttribute("aria-label"), href: a.getAttribute("href"), top: a.getBoundingClientRect().top,
      outline: a.querySelectorAll("svg .wx-svg-outline").length, solid: a.querySelectorAll("svg .wx-svg-solid").length,
      // 除了图标、角标、红点、读屏用的字，不该有别的可见内容
      extra: [...a.childNodes].filter((n) => (n.nodeType === 3 && n.textContent.trim()) || (n.nodeType === 1 && !n.matches("svg, .rail-badge, .rail-dot, .sr-only"))).length,
    })));
    t("左侧栏六个图标位，按顺序是 会话、联系人、监控、视频号、目的地、设置（没有「记录」）", JSON.stringify(slots.map((s) => s.id)) === JSON.stringify(IDS.map((n) => "nav-" + n)), slots.map((s) => s.id));
    t("每个图标位的 title 和 aria-label 就是名字", slots.every((s, i) => s.title === NAMES[i] && s.label === NAMES[i]), slots.map((s) => [s.title, s.label]));
    t("图标位从上到下排（视觉顺序和 DOM 顺序一致）", slots.every((s, i) => i === 0 || s.top > slots[i - 1].top), slots.map((s) => s.top));
    t("每个图标位只有图标，各有一对 wx-svg-outline / wx-svg-solid", slots.every((s) => s.extra === 0 && s.outline > 0 && s.solid > 0), slots.map((s) => [s.extra, s.outline, s.solid]));
    t("图标位链接指向各自的页（设置先指到 #settings）", JSON.stringify(slots.map((s) => s.href)) === JSON.stringify(["#chats", "#contacts", "#monitor", "#channels", "#destinations", "#settings"]), slots.map((s) => s.href));
    // 「会话」是第一阶段「记录」的气泡，「联系人」是第一阶段「联系人」的人像（spec 第 3 节）
    const glyphs = await page.evaluate(() => Object.fromEntries(["nav-chats", "nav-contacts"].map((id) => [id,
      [...document.querySelectorAll(`#${id} svg > *`)].map((n) => n.tagName + (n.getAttribute("d") ?? `(${n.getAttribute("cx")},${n.getAttribute("cy")},${n.getAttribute("r")})`)).join(" ")])));
    t("图标：「会话」是气泡，「联系人」是人像（头的圆 + 肩膀）",
      glyphs["nav-chats"].startsWith("pathM12 4.2c-4.86 0-8.8 3.27-8.8 7.3") && glyphs["nav-contacts"].startsWith("circle(12,8.3,3.5) pathM4.7 19.6"), glyphs);

    // 选中显示实心、图标用强调色；没选中显示空心、不用强调色
    const look = await page.evaluate(() => {
      const read = (id) => {
        const a = document.getElementById(id);
        const [outline, solid] = [".wx-svg-outline", ".wx-svg-solid"].map((sel) => getComputedStyle(a.querySelector(sel)));
        return {color: getComputedStyle(a.querySelector("svg")).color, fill: solid.fill, outline: outline.display, solid: solid.display};
      };
      return {on: read("nav-chats"), off: read("nav-monitor")};
    });
    t("选中项（会话，默认进的页）的图标颜色和实心填充都等于 --wx-accent，空心那份藏起来", look.on.color === accent && look.on.fill === accent && look.on.solid !== "none" && look.on.outline === "none", {accent, ...look.on});
    t("没选中的（监控）显示空心、不用强调色", look.off.color !== accent && look.off.solid === "none" && look.off.outline !== "none", {accent, ...look.off});

    /* 各个地址：只有这一页的图标位高亮、只显示这一页的视图；顺便把每页的字号字重扫一遍 */
    const AUDIT = () => {
      const bad = [];
      for (const node of document.querySelectorAll("body *")) {
        if (["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"].includes(node.tagName)) continue;
        const cs = getComputedStyle(node);
        if (!["11px", "12px", "13px", "14px", "20px"].includes(cs.fontSize) || !["400", "500"].includes(cs.fontWeight)) {
          const cls = typeof node.className === "string" && node.className ? "." + node.className.split(" ")[0] : "";
          bad.push(`${node.tagName.toLowerCase()}${node.id ? "#" + node.id : ""}${cls} ${cs.fontSize}/${cs.fontWeight}`);
        }
      }
      return bad;
    };
    const offenders = new Set(await page.evaluate(AUDIT));
    for (const [i, id] of IDS.entries()) {
      await hop(page, "#" + id);
      const at = await where(page);
      t(`#${id}：只有「${NAMES[i]}」高亮，只显示 #${id}-view`, at.current.join() === "nav-" + id && at.shown.join() === id + "-view", at);
      for (const bad of await page.evaluate(AUDIT)) offenders.add(bad);
    }
    t("所有元素的字号只有 11/12/13/14/20px、字重只有 400/500（每页都扫过）", offenders.size === 0, [...offenders].slice(0, 8));

    /* 整体样式 */
    const base = await page.evaluate(() => ({rail: document.querySelector(".wx-rail").getBoundingClientRect().width,
      bg: getComputedStyle(document.body).backgroundColor, meta: document.querySelector('meta[name="color-scheme"]')?.content}));
    t("左侧栏宽 54px", base.rail === 54, base.rail);
    const wantBg = opts.scheme === "dark" ? "rgb(28, 28, 28)" : "rgb(245, 245, 245)";
    t(`body 背景是 ${wantBg}`, base.bg === wantBg, base.bg);
    t('<meta name="color-scheme"> 写 light dark', base.meta === "light dark", base.meta);

    /* 旧地址：一律换成新地址（location.replace，不多一条历史），对应的视图显示 */
    const enc = encodeURIComponent("123@chatroom:1031");
    // [旧地址, 新地址, 落在哪一页, 最后是否就停在新地址]：#…/msg/… 进了监控页之后页面自己再把地址收成 #monitor?chat=<会话 id>
    const OLD = [
      ["#inbox", "#monitor", "monitor", true],
      [`#inbox/msg/${enc}`, `#monitor/msg/${enc}`, "monitor", false],
      ["#inbox/g1", "#monitor/g1", "monitor", true],
      ["#inbox/g1/settings", "#monitor/g1/settings", "monitor", true],
      ["#records", "#monitor", "monitor", true],
      [`#records/${encodeURIComponent("123@chatroom")}`, `#monitor?chat=${encodeURIComponent("123@chatroom")}`, "monitor", true],
      [`#records/msg/${enc}`, `#monitor/msg/${enc}`, "monitor", false],
      ["#history", "#chats", "chats", true],
      ["#nope", "#chats", "chats", true],
      [`#contacts?chat=${encodeURIComponent("123@chatroom")}`, `#chats?chat=${encodeURIComponent("123@chatroom")}`, "chats", true],
      ["#settings/destinations", "#destinations", "destinations", true],
      // 不带 chat 的 #contacts、#contacts/<微信号> 是新的联系人页，不改写
      ["#contacts", "#contacts", "contacts", true],
      [`#contacts/${encodeURIComponent("123@chatroom")}`, `#contacts/${encodeURIComponent("123@chatroom")}`, "contacts", true],
    ];
    for (const [old, now, id, stays] of OLD) {
      await go(page, old);
      const at = await where(page);
      const hashes = await page.evaluate(() => window.__hashes);
      t(`旧地址 ${old} → 换到 ${now}，落在 #${id}-view`,
        hashes[0] === old && hashes.includes(now) && (!stays || at.hash === now) && at.current.join() === "nav-" + id && at.shown.join() === id + "-view", {hashes, ...at});
    }
    // 不留在历史里：载入时的跳转浏览器本来就按 replace 算，要在载入之后点旧地址才分得出来——按返回应该回到上一页，不是又回到旧地址
    await go(page);
    await hop(page, "#inbox/g1");
    const there = (await where(page)).hash;
    await page.evaluate(() => new Promise((resolve) => {
      setTimeout(resolve, 2000);
      addEventListener("hashchange", () => setTimeout(resolve), {once: true});
      history.back();
    }));
    await settle(page);
    const back = (await where(page)).hash;
    t("页面里点旧地址：换成新地址，按返回回到上一页（旧地址没留在历史里）", there === "#monitor/g1" && back === "#chats", {there, back});

    /* 目的地红点：任一目的地最近一次发送失败、发件流打不开，或发件流里有目的地暂停、有搁置的批次时亮（每一页都看得到） */
    const red = await resolve("backgroundColor", "var(--wx-red)");
    const dot = () => page.evaluate(() => {
      const el = document.getElementById("rail-dest-dot");
      return {hidden: el.hidden, shown: el.getBoundingClientRect().width > 0, bg: getComputedStyle(el).backgroundColor,
        outboxGets: window.__mock.gets.outbox ?? 0};
    });
    // 真的推送失败不写进目的地的 last（只有手动「测试」才写），只在发件流（/api/outbox）里：这里都停在默认进的会话页（不是目的地页），
    // 等发件流读回来、页面安静了再看
    const outboxRead = async () => {
      await page.waitForFunction(() => window.__mock.gets.outbox > 0, null, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    await go(page);
    await rendered(page);
    let d = await dot();
    t("目的地红点：研究库（WeImporter）最近一次发送失败，红点亮，红色是 --wx-red", !d.hidden && d.shown && d.bg === red, {red, ...d});
    await go(page, "", "dests-ok");
    await rendered(page);
    await outboxRead();
    d = await dot();
    t("目的地红点：WeImporter 的 last.ok 改成 true、发件流里也没有暂停和搁置，重载后不亮（拉取口 last 是 null 不算坏）", d.hidden && !d.shown && d.outboxGets > 0, d);
    await go(page, "", "dests-ok,outbox-down");
    await rendered(page);
    d = await dot();
    t("目的地红点：目的地都好、但发件流打不开（outbox_error），红点亮", !d.hidden && d.shown, d);
    for (const [variant, what] of [["dest-parked", "有目的地搁置了批次"], ["dest-paused", "有目的地暂停发送、要人处理（permanent）"],
      ["dest-backoff", "有目的地失败后在退避、暂停发送"]]) {
      await go(page, "", `dests-ok,${variant}`);
      await rendered(page);
      await outboxRead();
      d = await dot();
      t(`目的地红点：目的地的 last 都好，但发件流里${what}，在会话页上红点也亮`, !d.hidden && d.shown && d.bg === red, {red, ...d});
    }
    // 不在目的地页时发件流读得慢：会话页上 15 秒内不再读第二次，满了才读；目的地页上 1.5 秒就读（outboxAt 靠 performance.now 算，往前拨它代替等）
    const jump = async (ms) => {
      await page.evaluate(async (ms) => {
        const {render} = await import("/js/core.js");
        const now = performance.now.bind(performance);
        performance.now = () => now() + ms;
        render();
      }, ms);
      await settle(page);
      return (await dot()).outboxGets;
    };
    await go(page, "", "dests-ok");
    await outboxRead();
    const first = (await dot()).outboxGets;
    const soon = await jump(2000);
    const later = await jump(14000);
    const again = await jump(0);
    t("目的地红点：会话页上发件流 15 秒才读一次（读过 2 秒后重绘不读、满 15 秒读一次、再重绘不读）", first === 1 && soon === 1 && later === 2 && again === 2, {first, soon, later, again});
    await go(page, "#destinations", "dests-ok");
    await outboxRead();
    const here = (await dot()).outboxGets;
    t("目的地页上发件流还是 1.5 秒读一次（读过 2 秒后重绘又读）", (await jump(2000)) > here, {here});

    /* 「监控」上的未读角标：全部未读数（第一阶段挂在「记录」上） */
    await go(page);
    await rendered(page);
    const unread = await page.evaluate(() => ({want: window.__mock.db.messages.filter((m) => !m.read).length, on: document.getElementById("rail-unread").parentElement.id,
      shown: !document.getElementById("rail-unread").hidden, text: document.getElementById("rail-unread").textContent}));
    t("「监控」图标上的角标是全部未读数", unread.on === "nav-monitor" && unread.shown && unread.text === (unread.want > 99 ? "99+" : String(unread.want)), unread);
  },
  // 监控页：左边「全部」+ 监控组，右边组的消息流（第一阶段的记录页）、齿轮后面的组设置。检查分三段（上面的 MONITOR），在同一个标签页里接着跑
  async monitor(page, t) {
    // 看到即已读只在窗口在前台时标：先一律当不在前台（消息露出满 1 秒就标已读，会让检查数的未读在中途变），stream 那一段自己换成前台再测
    await page.addInitScript(() => {
      const real = document.hasFocus.bind(document);
      document.hasFocus = () => window.__focus ?? real();
    });
    await focusOn(page, false);
    for (const part of Object.values(MONITOR)) await part(page, t);
  },
  // 目的地页：目的地列表 + 拉取口（都是原来设置里的，元素 id 不变）
  async destinations(page, t) {
    // 拉取口的设置是进这一页时重读的（loadFeedSettings）：先停在监控页，把假数据里的拉取口关掉，再进来
    await go(page, "#monitor");
    await page.evaluate(() => { window.__mock.db.settings.feed.on = false; });
    await hop(page, "#destinations");
    await page.waitForFunction(() => !document.querySelector("#destinations-view #s-feed-on").checked, null, {timeout: 3000}).catch(() => {});
    const reread = await page.locator("#destinations-view #s-feed-on").isChecked();
    t("进目的地页时重读设置：假数据里拉取口改成了关，开关跟着取消勾选", reread === false, reread);

    await go(page, "#destinations");
    await rendered(page);
    await page.waitForFunction(() => document.getElementById("feed-state").dataset.mode === "running", null, {timeout: 3000}).catch(() => {});
    // 各目的地的发件流状态是页面看着这一页时才读的
    await page.waitForFunction(() => {
      const lines = [...document.querySelectorAll("#dest-list .dest-last")];
      return lines.length === 3 && !lines.some((e) => e.textContent.includes("正在读"));
    }, null, {timeout: 3000}).catch(() => {});
    const at = await where(page);
    t("#destinations：只显示目的地页，「目的地」图标位高亮", at.hash === "#destinations" && at.current.join() === "nav-destinations" && at.shown.join() === "destinations-view", at);

    const feedDb = await page.evaluate(() => window.__mock.db.settings.feed);
    const info = await page.evaluate(() => {
      const view = document.getElementById("destinations-view");
      const box = (sel) => { const r = view.querySelector(sel)?.getBoundingClientRect(); return r ? {top: r.top, w: r.width, h: r.height} : null; };
      const rows = [...view.querySelectorAll("#dest-list > li")];
      return {
        names: rows.map((li) => li.querySelector(".dest-head strong")?.textContent),
        last: Object.fromEntries(rows.map((li) => [li.dataset.dest, {ok: li.querySelector(".dest-last")?.dataset.ok, text: li.querySelector(".dest-last")?.textContent}])),
        empty: document.getElementById("dest-empty").hidden,
        add: box("#dest-open"), list: box("#dest-list"), feed: box("#s-feed-on"), curlBox: box("#feed-curl"),
        on: view.querySelector("#s-feed-on")?.checked, addr: view.querySelector("#s-feed-addr")?.value,
        state: view.querySelector("#feed-state")?.textContent, mode: view.querySelector("#feed-state")?.dataset.mode,
        curl: view.querySelector("#feed-curl")?.textContent, copy: Boolean(view.querySelector("#feed-copy")),
        overflow: Math.max(...[...view.querySelectorAll(".wx-sheet-scroll")].map((n) => n.scrollWidth - n.clientWidth)),
      };
    });
    t("目的地列表：三个目的地按 mock 的顺序，空提示藏着，「添加」按钮在页头", JSON.stringify(info.names) === JSON.stringify(["我的机器人", "研究库", "本机拉取"]) && info.empty && info.add?.w > 0,
      {names: info.names, empty: info.empty, add: info.add});
    t("目的地的发送状态：研究库有搁置的批次（红），我的机器人、本机拉取是好的",
      info.last.imp1?.ok === "false" && info.last.imp1.text.includes("搁置 1 批") && info.last.web1?.ok === "true" && info.last.pull1?.ok === "true", info.last);
    t("拉取口在这一页：开关勾着和 mock 一致，地址、状态、取数示例都读到设置",
      info.on === feedDb.on && info.addr === `${feedDb.host}:${feedDb.port}` && info.state === `在运行 · ${feedDb.host}:${feedDb.port}` && info.mode === "running"
      && info.curl.includes(`http://${feedDb.host}:${feedDb.port}/v1/feed/next`) && info.copy, info);
    t("目的地列表在上，拉取口在下，都看得见", info.list?.h > 0 && info.feed?.w > 0 && info.curlBox?.h > 0 && info.list.top < info.feed.top, {list: info.list, feed: info.feed});
    t("这一页内容不横向溢出", info.overflow <= 0, info.overflow);
    await shot(page, "destinations");

    // 搬过来之后事件还接着：存地址、拨开关都发 settings-save，开关拨关后状态写「没开」
    const saved = async (n) => {  // 第 n 次 settings-save 发出去、回来、页面安静
      await page.waitForFunction((count) => window.__calls.filter((c) => c.path === "/api/settings-save").length >= count, n, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    await page.fill("#s-feed-addr", "127.0.0.1:8777");
    await page.press("#s-feed-addr", "Enter");
    await saved(1);
    await page.locator("label.switch:has(#s-feed-on)").click();
    await saved(2);
    const saves = (await calls(page)).filter((c) => c.path === "/api/settings-save").map((c) => c.body);
    t("存拉取口地址、拨拉取口开关各发一次 settings-save，只带 feed",
      JSON.stringify(saves) === JSON.stringify([{feed: {on: true, host: "127.0.0.1", port: 8777}}, {feed: {on: false, host: "127.0.0.1", port: 8777}}]), saves);
    const after = await page.evaluate(() => ({on: document.getElementById("s-feed-on").checked, state: document.getElementById("feed-state").textContent,
      curl: document.getElementById("feed-curl").textContent}));
    t("存好后拉取口状态写「没开」，取数示例用新端口", !after.on && after.state === "没开" && after.curl.includes(":8777/"), after);

    // 添加对话框接着能开、能关
    await page.locator("#dest-open").click();
    const opened = await page.evaluate(() => document.getElementById("dest-dialog").open);
    await page.locator("#dest-cancel").click();
    const closed = await page.evaluate(() => !document.getElementById("dest-dialog").open);
    t("点「添加」开添加目的地对话框，「取消」关掉", opened && closed, {opened, closed});

    // 拉取口没开 / 发件流打不开
    await go(page, "#destinations", "feed-off");
    await rendered(page);
    const off = await page.evaluate(() => ({on: document.getElementById("s-feed-on").checked, state: document.getElementById("feed-state").textContent}));
    t("拉取口没开：开关不勾，状态写「没开」", !off.on && off.state === "没开", off);
    await go(page, "#destinations", "outbox-down");
    await rendered(page);
    const down = await page.evaluate(() => ({notice: document.getElementById("dest-outbox-error").hidden ? "" : document.getElementById("dest-outbox-error").textContent,
      mode: document.getElementById("feed-state").dataset.mode, outboxGets: window.__mock.gets.outbox ?? 0}));
    t("发件流打不开：页头下写原因，拉取口状态变红，不再去读 /api/outbox", down.notice.includes("发件流打不开") && down.mode === "error" && down.outboxGets === 0, down);
  },
  // 设置页：目的地、拉取口搬走之后，留下的几栏还好用
  async settings(page, t) {
    await go(page, "#settings/general");
    await rendered(page);
    await page.waitForFunction(() => document.getElementById("s-poll").value === "30", null, {timeout: 3000}).catch(() => {});
    const links = await page.$$eval("#settings-nav a", (as) => as.map((a) => ({section: a.dataset.section, name: a.querySelector(".row-name").textContent.trim(), href: a.getAttribute("href")})));
    t("设置左栏五个栏目：通用、提醒、账号、微信数据、数据接口", JSON.stringify(links.map((l) => l.name)) === JSON.stringify(["通用", "提醒", "账号", "微信数据", "数据接口"]), links);
    const navText = await page.evaluate(() => document.getElementById("settings-nav").textContent);
    t("设置左栏没有「目的地」，也没有指向 #settings/destinations 的链接", !navText.includes("目的地") && links.every((l) => l.href !== "#settings/destinations"), {navText, links});

    const general = await page.evaluate(() => ({poll: document.getElementById("s-poll").value, retention: document.getElementById("s-retention").value,
      login: document.getElementById("s-login").checked, quietFrom: document.getElementById("s-quiet-from").value}));
    t("通用栏照常填好（刷新间隔 30 秒、保留 30 天、开机启动关）", general.poll === "30" && general.retention === "30" && !general.login && general.quietFrom === "23:00", general);

    await hop(page, "#settings/api");
    await page.waitForFunction(() => document.querySelectorAll("#source-list li").length > 0, null, {timeout: 3000}).catch(() => {});
    const api = await page.evaluate(() => ({
      shown: !document.getElementById("set-api").hidden,
      feed: document.querySelectorAll("#settings-view #s-feed-on, #settings-view #s-feed-addr, #settings-view #feed-state, #settings-view #feed-curl, #settings-view #feed-copy").length,
      link: document.querySelector('#set-api a[href="#destinations"]')?.textContent ?? null,
      sources: [...document.querySelectorAll("#source-list li")].map((li) => li.textContent),
      archive: document.getElementById("archive-dir").textContent,
      example: document.getElementById("api-example").textContent,
    }));
    t("#settings/api 不再有拉取口（没有 #s-feed-on 等），说明里有指向 #destinations 的链接", api.shown && api.feed === 0 && api.link !== null, api);
    t("数据接口其余几项照常：来源、JSON 文件夹、本机接口示例",
      api.sources.length === 1 && api.sources[0].includes("本机微信 · 就绪") && api.archive === "/Users/me/Downloads/微信消息" && api.example.startsWith("GET http://harness.test/api/messages"), api);
    await shot(page, "settings-api");
    await page.locator('#set-api a[href="#destinations"]').click();
    await page.waitForFunction(() => !document.getElementById("destinations-view").hidden, null, {timeout: 3000}).catch(() => {});
    const moved = await where(page);
    t("点说明里的链接去目的地页", moved.hash === "#destinations" && moved.shown.join() === "destinations-view", moved);

    // 提醒栏里「新建监控组」的链接是新地址
    const newGroup = await page.evaluate(() => document.querySelector("#s-notify-empty a")?.getAttribute("href"));
    t("提醒栏里「新建监控组」的链接指向 #monitor/new", newGroup === "#monitor/new", newGroup);

    await go(page, "#settings/zzz");
    const zzz = await where(page);
    t("#settings/不认识的栏目 → #settings/general", zzz.hash === "#settings/general" && zzz.current.join() === "nav-settings", zzz);
    await shot(page, "settings");
  },
  // 会话页（第一阶段的「联系人」，更早叫查询历史）：左边选会话，右边这个会话的聊天记录（/api/messages，stream.js 的只读消息流），打开停在最底、
  // 滚到顶自动往前读一页；搜关键词；从监控「看上下文」进来，顶上有「返回监控」；旧地址 #contacts?chat=…、#history… 跳成 #chats…
  async chats(page, t) {
    const enc = encodeURIComponent;
    // 点开会话会在 localStorage 记下它此刻的未读数（控制台里清掉红数字，见下面「全部标为已读」）：别的页「看上下文」点开过的先忘掉，从微信的数开始
    await go(page, "#chats");
    await page.evaluate(() => localStorage.removeItem("wx-chats-read"));
    const want = ["全部会话", "产品群·汽车AI", "算力观察", "李四", "智驾供应链交流群（2）", "456@chatroom", "文件传输助手", "周七", "王五"];
    // 左边每一行：值（会话 id，空串是「全部会话」）、名字、是不是选中
    const rows = () => page.$$eval("#picker-list .pick", (labels) => labels.map((l) => ({chat: l.querySelector("input").value,
      name: l.querySelector(".pick-name").textContent, on: l.querySelector("input").checked})));
    const listed = () => page.waitForFunction(() => document.querySelectorAll("#picker-list .pick").length > 1, null, {timeout: 3000}).catch(() => {});
    const loaded = async () => {  // 消息流出来了（至少一块）、页面安静
      await page.waitForFunction(() => document.querySelectorAll("#history-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    // 右边现在的样子：标题、条数那行、消息条数（每条一个 .part）、「返回监控」、导出按钮、顶上那行小字、空的提示
    const right = () => page.evaluate(() => {
      const back = document.getElementById("history-back"), empty = document.getElementById("history-empty");
      const r = back.getBoundingClientRect();
      return {title: document.getElementById("history-title").textContent, count: document.getElementById("history-count").textContent,
        msgs: document.querySelectorAll("#history-list .part").length,
        back: {shown: !back.hidden && r.width > 0, href: back.getAttribute("href"), text: back.textContent.trim()},
        exportOn: ["export-md", "export-json", "export-links"].every((id) => !document.getElementById(id).disabled),
        edge: document.getElementById("chats-older")?.textContent ?? null, empty: empty.hidden ? "" : empty.textContent};
    });
    // 假数据里这个会话一共几条（监控记录里的 + 只在微信里的历史）；会话页第一页最多 50 条
    const total = (chat) => page.evaluate((c) => [...window.__mock.db.messages, ...window.__mock.db.history].filter((m) => m.chat.id === c).length, chat);
    const lastQuery = () => page.evaluate(() => window.__mock.queries.messages?.at(-1) ?? null);
    const asked = () => page.evaluate(() => window.__mock.queries.messages?.length ?? 0);
    const blockOf = (id) => `#history-list li.msg[data-ids~="${id}"]`;
    const menu = () => page.$$eval(".wx-menu [role^=menuitem]", (items) => items.map((b) => b.textContent.trim()));
    const tools = (id) => page.$$eval(blockOf(id) + " .wx-msg-tools .wx-tool", (items) => items.map((b) => b.getAttribute("aria-label")));
    // 消息区滚到最顶（往前读一页）：等发出新的 GET messages、页面安静
    const toTop = async () => {
      const n = await asked();
      await page.evaluate(() => { document.getElementById("results-scroll").scrollTop = 0; });
      await page.waitForFunction((n) => (window.__mock.queries.messages?.length ?? 0) > n, n, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    // 窄窗口里列表和消息只显示一个（#chats-view 的 data-pane），消息顶栏左边出「返回」；宽窗口两边都在、「返回」藏着
    const narrow = width < 760;
    const panes = () => page.evaluate(() => {
      const w = (node) => node.getBoundingClientRect().width;
      return {pane: document.getElementById("chats-view").dataset.pane, list: w(document.querySelector("#chats-view > .wx-list-col")),
        detail: w(document.querySelector("#chats-view > .results")), back: w(document.getElementById("chats-back"))};
    });
    const showing = (p, pane, backOn) => narrow
      ? p.pane === pane && (pane === "list" ? p.list > 0 && p.detail === 0 : p.list === 0 && p.detail > 0) && (backOn ? p.back > 0 : p.back === 0)
      : p.list > 0 && p.detail > 0 && p.back === 0;
    /* 打开：页头叫「会话」，左边全部会话 + 每个会话一行，右边等你选 */
    await go(page, "#chats");
    await listed();
    const accent = await page.evaluate(() => {
      const probe = document.createElement("i");
      probe.style.color = "var(--wx-accent)";
      document.body.append(probe);
      const got = getComputedStyle(probe).color;
      probe.remove();
      return got;
    });
    const at = await where(page);
    t("#chats：只有「会话」高亮，只显示 #chats-view", at.current.join() === "nav-chats" && at.shown.join() === "chats-view", at);
    let list = await rows();
    t("左边第一行「全部会话」（跨会话搜关键词用，一开始选中它），其后是微信里的每个会话（名字空的退到会话 id），都没选中",
      JSON.stringify(list.map((r) => r.name)) === JSON.stringify(want) && list.map((r) => r.on).join() === [true, ...want.slice(1).map(() => false)].join(), list);
    let side = await right();
    t("页头写「会话」，没选会话时没有「返回监控」、导出按钮点不了；没有「加载更早」按钮", side.title === "会话" && !side.back.shown && !side.exportOn
      && await page.evaluate(() => !document.getElementById("history-more") && ![...document.querySelectorAll("#chats-view button")].some((b) => b.textContent.includes("加载更早"))), side);
    // 未读数只在行尾的红胶囊里（>99 写 99+），头像上没有角标；数和会话列表（假数据）一致
    const caps = await page.evaluate(() => ({onAvatar: document.querySelectorAll("#picker-list .wx-avatar-badge").length,
      capsules: [...document.querySelectorAll("#picker-list .wx-unread")].map((u) => ({n: u.textContent, name: u.closest(".pick").querySelector(".pick-name").textContent,
        atEnd: u.parentElement.matches(".wx-row-bottom") && u.closest(".pick").getBoundingClientRect().right - u.getBoundingClientRect().right < 16}))}));
    t("未读数在行尾（.wx-unread），头像上没有角标：产品群 4、算力观察 2、李四 2、456@chatroom 1",
      caps.onAvatar === 0 && caps.capsules.every((c) => c.atEnd)
      && JSON.stringify(caps.capsules.map((c) => [c.name, c.n])) === JSON.stringify([["产品群·汽车AI", "4"], ["算力观察", "2"], ["李四", "2"], ["456@chatroom", "1"]]), caps);
    let p = await panes();
    t(narrow ? "窄窗口：一开始只显示左边的会话列表（data-pane=list），「返回」不在" : "宽窗口：列表和消息两边都在，「返回」藏着", showing(p, "list", false), p);
    // 真头像：会话行用会话的微信号（/api/avatar?u=<username>）；「全部会话」、文件传输助手照旧是图标，不去取
    await settle(page);
    const faces = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll("#picker-list .pick")].map((l) => {
      const img = l.querySelector(".wx-avatar-img"), r = l.querySelector(".wx-avatar").getBoundingClientRect();
      return [l.querySelector(".pick-name").textContent, {src: img?.getAttribute("src") ?? null, w: img?.naturalWidth ?? 0, box: `${r.width}×${r.height}`}];
    })));
    t("会话列表：李四那行有真头像（/api/avatar?u=wxid_li4，取到了），头像框 36×36；「全部会话」、文件传输助手没有头像图",
      faces["李四"]?.src === "/api/avatar?u=wxid_li4" && faces["李四"].w > 0 && faces["李四"].box === "36×36" && faces["全部会话"]?.src === null
      && faces["文件传输助手"]?.src === null, faces);
    await shot(page, "chats-empty");

    /* 列表重画不丢键盘焦点（spec 10.1，按 key 对账）：焦点在第二行（产品群），会话列表重读（「刷新列表」）带来新的未读数，焦点还在这一行（同一个元素） */
    await page.focus('#picker-list .pick:has(input[value="123@chatroom"]) input');
    const pickHeld = await page.evaluate(() => {
      window.__row = document.activeElement;
      window.__mock.db.sessions.find((s) => s.username === "123@chatroom").unread = 7;
      return {name: document.activeElement?.closest(".pick")?.querySelector(".pick-name")?.textContent,
        second: document.querySelectorAll("#picker-list .pick")[1]?.querySelector(".pick-name")?.textContent};
    });
    await page.evaluate(() => document.getElementById("chat-refresh").click());   // 会话列表的「刷新列表」（在选会话对话框里）：重读会话列表、重画左边
    await page.waitForFunction(() => document.querySelector('#picker-list .pick:has(input[value="123@chatroom"]) .wx-unread')?.textContent === "7", null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const pickKept = await page.evaluate(() => ({same: document.activeElement === window.__row, name: document.activeElement?.closest(".pick")?.querySelector(".pick-name")?.textContent ?? document.activeElement?.tagName,
      unread: document.querySelector('#picker-list .pick:has(input[value="123@chatroom"]) .wx-unread')?.textContent ?? "", checked: document.querySelector("#picker-list input:checked")?.value}));
    t("键盘焦点在第二行（产品群），会话列表重读后它写 7 条未读：焦点还在这一行（同一个元素），选中的还是「全部会话」",
      pickHeld.name === "产品群·汽车AI" && pickHeld.second === pickHeld.name && pickKept.unread === "7" && pickKept.same && pickKept.name === pickHeld.name && pickKept.checked === "", {pickHeld, pickKept});

    /* 选一个会话：GET messages 读最新一页，只读消息流画出来，停在最底 */
    await page.locator("#picker-list .pick", {hasText: "产品群·汽车AI"}).click();
    await loaded();
    p = await panes();
    t(narrow ? "窄窗口：点一行，换成只显示消息（data-pane=detail），顶栏左边出「返回」" : "宽窗口：点一行，两边照旧都在", showing(p, "detail", true), p);
    side = await right();
    let q = await lastQuery();
    const all123 = await total("123@chatroom");
    t("选「产品群·汽车AI」：GET messages {chat: 会话 id, offset: 0, limit: 50}（不带 at），右边出最新 50 条，标题是会话名，导出按钮能点；没有发 POST history",
      q?.chat === "123@chatroom" && q.keyword === "" && q.offset === "0" && q.limit === "50" && !("at" in q) && all123 === 126
      && side.msgs === 50 && side.title === "产品群·汽车AI" && side.exportOn && !side.back.shown
      && !(await calls(page)).some((c) => c.path === "/api/history"), {q, all123, side});
    const bottom = await page.evaluate(() => {
      const box = document.getElementById("results-scroll");
      return {gap: box.scrollHeight - box.scrollTop - box.clientHeight, scrollable: box.scrollHeight > box.clientHeight};
    });
    t("打开停在最底", bottom.scrollable && bottom.gap <= 1, bottom);
    // 自己发的（sender.id 是 GET me 的微信号）在右边，别人的在左边；自己的块没有名字行
    const sides = await page.evaluate(() => {
      const byId = new Map([...window.__mock.db.messages, ...window.__mock.db.history].map((m) => [m.id, m]));
      return [...document.querySelectorAll("#history-list li.msg")].map((li) => {
        const m = byId.get(li.dataset.ids.split(" ")[0]);
        return {id: m?.id, self: m?.sender.id === window.__mock.db.me.id, side: li.dataset.side, name: li.querySelector(".wx-msg-name")?.textContent ?? ""};
      });
    });
    t("自己的消息在右边（data-side=out，没有名字行），别人的在左边；1020（Ray）在右边",
      sides.some((s) => s.self) && sides.every((s) => (s.self ? s.side === "out" && s.name === "" : s.side === "in"))
      && sides.find((s) => s.id === "123@chatroom:1020")?.side === "out", sides.filter((s) => s.self || s.side === "out").slice(0, 6));
    // 只读：没有未读标记、收藏的星、发送失败的红感叹号（产品群 1030 在监控记录里发研究库失败过、1031 没读）
    const marks = await page.evaluate(() => ({unread: document.querySelectorAll("#history-list .unread-flag").length,
      star: document.querySelectorAll("#history-list .wx-starred").length, failed: document.querySelectorAll("#history-list .wx-failed").length,
      noLinkTools: document.querySelectorAll('#history-list li.msg[data-ids~="123@chatroom:1020"] .wx-msg-tools').length}));
    t("只读：没有 .unread-flag、.wx-starred、.wx-failed；没有链接的那块（1020）没有工具条", Object.values(marks).every((n) => n === 0), marks);
    await page.hover(blockOf("123@chatroom:1030"));
    await page.waitForTimeout(200);
    const linkTools = {labels: await tools("123@chatroom:1030"),
      shown: await page.$eval(blockOf("123@chatroom:1030") + " .wx-msg-tools", (bar) => getComputedStyle(bar).opacity).catch(() => null)};
    t("只读：悬停链接那块（1030），工具条只有「原文」", JSON.stringify(linkTools.labels) === JSON.stringify(["原文"]) && linkTools.shown === "1", linkTools);
    await page.click(blockOf("123@chatroom:1030") + " .wx-msg-name", {button: "right"});
    const ro = await menu();
    t("只读：右键链接那块，菜单是「复制」「原文」", JSON.stringify(ro) === JSON.stringify(["复制", "原文"]), ro);
    await page.keyboard.press("Escape");
    await shot(page, "chats");

    /* 滚到顶：自动往前读一页（offset = 已经有的条数），拼在上面，眼前那块不动；读到头了顶上写「没有更早的了」 */
    // 这块上沿离消息区上沿多远（scrolled：加上 scrollTop，就是滚到最顶时它在哪儿）
    const mark = (id, scrolled = false) => page.evaluate(([sel, scrolled]) => {
      const li = document.querySelector(sel), box = document.getElementById("results-scroll");
      return li ? Math.round(li.getBoundingClientRect().top - box.getBoundingClientRect().top + (scrolled ? box.scrollTop : 0)) : null;
    }, [blockOf(id), scrolled]);
    const before = await mark("123@chatroom:176", true);   // 第一页最早那条（第 77 条历史）：滚到顶时它在哪儿
    await toTop();
    q = await lastQuery();
    side = await right();
    const after = await mark("123@chatroom:176");
    t("滚到顶：GET messages offset=50（同样的会话、limit 50），消息变成 100 条，没有「加载更早」按钮",
      q?.offset === "50" && q.limit === "50" && q.chat === "123@chatroom" && side.msgs === 100
      && await page.evaluate(() => !document.getElementById("history-more")), {q, msgs: side.msgs});
    t("  往上拼了一页，原来眼前最上面那块（第一页最早那条）还在原处", before !== null && after !== null && Math.abs(after - before) <= 1, {before, after});
    t("  还有更早的：顶上那行小字是空的", side.edge === "", side.edge);
    await toTop();
    q = await lastQuery();
    side = await right();
    t("再滚到顶：offset=100，读完 126 条；顶上那行写「没有更早的了」，条数写「已到最早」",
      q?.offset === "100" && side.msgs === all123 && side.edge === "没有更早的了" && side.count.includes("已到最早"), {q, side});
    const n = await asked();
    await page.evaluate(() => { document.getElementById("results-scroll").scrollTop = 1; });
    await page.evaluate(() => { document.getElementById("results-scroll").scrollTop = 0; });
    await settle(page);
    t("  读到头了停在顶上，不再往前读", await asked() === n, {before: n, now: await asked()});
    await shot(page, "chats-top");

    // 选中行：整行绿底白字（共用的列表行）。窄窗口里列表这时藏着、量不到，先点「返回」回到列表
    let toList = true;
    if (narrow) {
      await page.click("#chats-back");
      p = await panes();
      toList = showing(p, "list", false);
    }
    const look = await page.evaluate(() => {
      const row = document.querySelector("#picker-list .pick:has(input:checked)");
      return {bg: getComputedStyle(row).backgroundColor, name: getComputedStyle(row.querySelector(".pick-name")).color,
        h: row.getBoundingClientRect().height, others: [...document.querySelectorAll("#picker-list .pick:not(:has(input:checked))")]
          .filter((r) => getComputedStyle(r).backgroundColor !== "rgba(0, 0, 0, 0)").length};
    });
    t("选中的那行整行是 --wx-accent 底、名字白字，行高 64px，别的行没有底色",
      look.bg === accent && look.name === "rgb(255, 255, 255)" && look.h === 64 && look.others === 0, {accent, ...look});
    if (narrow) {
      await page.locator("#picker-list .pick", {hasText: "产品群·汽车AI"}).click();  // 还选着的那行：不触发 change，也要进消息
      const again = await panes();
      t("窄窗口：点「返回」回到会话列表；再点还选着的那一行也进消息", toList && showing(again, "detail", true), {p, again});
    }

    /* 打开之后微信里又来了新消息，再往前读：offset 从最新一条往前数，这一页和已经有的重了几条（新来几条重几条），重的不再画一遍 */
    await go(page, "#chats");
    await listed();
    await page.locator("#picker-list .pick", {hasText: "产品群·汽车AI"}).click();
    await loaded();
    await page.evaluate(() => {
      const {db, T0} = window.__mock;
      const base = db.history.at(-1);
      for (let i = 0; i < 3; i++) {
        const ts = T0 - 30 + i * 10;
        db.history.push({...structuredClone(base), id: `123@chatroom:${4000 + i}`, timestamp: ts, text: `打开之后新来的第 ${i + 1} 条`});
      }
    });
    // 流里每条消息的 id（重了的会出现两次）、条数那行
    const ids = () => page.evaluate(() => ({parts: [...document.querySelectorAll("#history-list .part[data-id]")].map((p) => p.dataset.id),
      count: document.getElementById("history-count").textContent}));
    const dup = (list) => list.filter((id, i) => list.indexOf(id) !== i);
    await toTop();
    q = await lastQuery();
    const overlap = await ids();
    t("打开后微信里来了 3 条新的，滚到顶读 offset=50：这一页和已有的重了 3 条，重的不再画——流里没有重复的 id，一共 97 条",
      q?.offset === "50" && dup(overlap.parts).length === 0 && overlap.parts.length === 97 && overlap.count.startsWith("已显示 97 条"), {q, dup: dup(overlap.parts), n: overlap.parts.length, count: overlap.count});
    await toTop();
    q = await lastQuery();
    const whole = await ids();
    t("  再滚到顶读 offset=100：读到最早，原来的 126 条一条不少、一条不重（新来的 3 条比第一页还新，不在这里）",
      q?.offset === "100" && dup(whole.parts).length === 0 && whole.parts.length === 126 && whole.count.includes("已到最早"), {q, dup: dup(whole.parts), n: whole.parts.length, count: whole.count});

    /* 没聊过的会话：写「没有聊天记录」 */
    await go(page, "#chats");
    await listed();
    await page.click('#picker-list .pick:has(input[value="wxid_zhou7"])');   // 按会话 id 认行：别的行的预览里也有「周七」
    await page.waitForFunction(() => window.__mock.queries.messages?.length > 0, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    side = await right();
    t("没有聊天记录的会话（周七）：GET messages 回空页，写「没有聊天记录」，没有消息块，顶上那行是空的",
      (await lastQuery())?.chat === "wxid_zhou7" && side.empty === "没有聊天记录" && side.msgs === 0 && side.edge === "", side);

    /* 两个会话同名（same-name：另一个人也叫「李四」）：按会话 id 认行、查消息，点第二个读的是它自己的；在它里面搜，标题照样写名字 */
    await go(page, "#chats", "same-name");
    await listed();
    await page.locator("#picker-list .pick").filter({has: page.locator(".pick-name", {hasText: /^李四$/})}).nth(1).click();
    await loaded();
    q = await lastQuery();
    const twin = await page.evaluate(() => ({named: [...document.querySelectorAll("#picker-list .pick-name")].filter((n) => n.textContent === "李四").length,
      checked: [...document.querySelectorAll("#picker-list input:checked")].map((x) => x.value),
      parts: [...document.querySelectorAll("#history-list .part")].map((p) => p.dataset.id), title: document.getElementById("history-title").textContent}));
    t("两个会话都叫「李四」：点排在后面的那个，GET messages 带它的会话 id（wxid_li4b），只选中这一行，读到的是它自己的那条，标题写名字",
      q?.chat === "wxid_li4b" && twin.named === 2 && twin.checked.join() === "wxid_li4b" && twin.parts.join() === "wxid_li4b:1" && twin.title === "李四", {q, twin});
    await page.fill("#q-keyword", "另一个");
    await page.press("#q-keyword", "Enter");
    await loaded();
    q = await lastQuery();
    side = await right();
    t("  在它里面搜「另一个」：GET messages 带会话 id 和关键词，标题「「另一个」· 李四」（写名字，不写会话 id）",
      q?.chat === "wxid_li4b" && q.keyword === "另一个" && side.title === "「另一个」· 李四", {q, title: side.title});

    /* 「全部标为已读」（会话列表顶上 ✓✓）：会话页的未读数是微信自己的，只在控制台里清掉——记下各会话此刻的数（localStorage wx-chats-read），
       之后只显示比它多出来的；微信那边比记的少了（在微信里读过）就忘掉、照微信的显示；点开会话也清它自己的。不发请求，微信那边不变 */
    const READ = "wx-chats-read";
    const same = (a, b) => JSON.stringify(Object.entries(a ?? {}).sort()) === JSON.stringify(Object.entries(b).sort());
    const badges = () => page.$$eval("#picker-list .pick", (ls) => Object.fromEntries(ls.map((l) => [l.querySelector("input").value, l.querySelector(".wx-unread")?.textContent ?? ""])
      .filter(([, n]) => n)));
    const readBtn = () => page.evaluate(() => {
      const b = document.getElementById("chats-read-all");
      return b && {disabled: b.disabled, label: b.getAttribute("aria-label"), shown: b.getBoundingClientRect().width > 0};
    });
    const notes = () => page.evaluate((k) => JSON.parse(localStorage.getItem(k) ?? "null"), READ);
    const reloadList = async () => { await page.evaluate(() => document.getElementById("chat-refresh").click()); await settle(page); };
    const WECHAT = {"123@chatroom": "4", "789@chatroom": "2", "wxid_li4": "2", "456@chatroom": "1"};
    await page.evaluate((k) => localStorage.removeItem(k), READ);  // 上面点开过产品群：从微信的数开始
    await go(page, "#chats");
    await listed();
    let red = {before: await badges(), btn: await readBtn()};
    t("会话列表顶上有「全部标为已读」（✓✓），有未读时能点", same(red.before, WECHAT) && red.btn?.shown && !red.btn.disabled && red.btn.label === "全部标为已读", red);
    const posted = (await calls(page)).length;
    await page.click("#chats-read-all");
    await settle(page);
    red = {after: await badges(), btn: await readBtn(), notes: await notes(), posts: (await calls(page)).length - posted,
      wechat: await page.evaluate(() => window.__mock.db.sessions.map((s) => s.unread).join())};
    t("点「全部标为已读」：红数字全没了、按钮灰掉；localStorage 记下各会话此刻的未读数；不发请求，微信那边（会话列表的数）不变",
      Object.keys(red.after).length === 0 && red.btn.disabled && same(red.notes, {"123@chatroom": 4, "789@chatroom": 2, "wxid_li4": 2, "456@chatroom": 1})
      && red.posts === 0 && red.wechat === "4,2,2,0,1,0,0,0", red);
    await go(page, "#chats");
    await listed();
    red = {after: await badges(), btn: await readBtn()};
    t("  重新打开控制台：还是没有红数字（记在这台机器上），按钮灰着", Object.keys(red.after).length === 0 && red.btn.disabled, red);
    await page.evaluate(() => {
      const s = window.__mock.db.sessions;
      s.find((x) => x.username === "123@chatroom").unread = 6;
      s.find((x) => x.username === "wxid_li4").unread = 0;
    });
    await reloadList();
    red = {after: await badges(), btn: await readBtn(), notes: await notes()};
    t("  产品群又来 2 条（微信 4→6）、李四在微信里读了（2→0），会话列表重读：产品群写 2（只算新来的），李四没有数、记的也忘掉，按钮又能点",
      same(red.after, {"123@chatroom": "2"}) && !red.btn.disabled && same(red.notes, {"123@chatroom": 4, "789@chatroom": 2, "456@chatroom": 1}), red);
    await page.evaluate(() => { window.__mock.db.sessions.find((x) => x.username === "wxid_li4").unread = 3; });
    await reloadList();
    red = {after: await badges()};
    t("  李四又来 3 条：写 3（记的已经忘了，照微信的数）", same(red.after, {"123@chatroom": "2", "wxid_li4": "3"}), red);
    await page.click('#picker-list .pick:has(input[value="123@chatroom"])');
    await loaded();
    red = {after: await badges(), notes: await notes()};
    t("  点开产品群：它的红数字没了（记成此刻的 6），李四的还在", same(red.after, {"wxid_li4": "3"}) && red.notes?.["123@chatroom"] === 6, red);
    await page.evaluate((k) => localStorage.setItem(k, "{坏的"), READ);
    await go(page, "#chats");
    await listed();
    red = {after: await badges()};
    t("  localStorage 里的值读不出来：照微信的数显示，页面照常", same(red.after, WECHAT), red);
    await page.evaluate((k) => localStorage.removeItem(k), READ);  // 别的检查照微信的数

    /* 只读：不写控制台自己的视频号下载状态（channels_state 只有 /api/inbox 给，/api/messages 没有，写了就一律是「未下载」）；
       视频号卡片自己的「卡片没有分享链接，下载不了」照留。监控页同一条照写下载状态（假数据里 AbC123x 进行中 → 下载中） */
    await go(page, "#chats");
    await listed();
    await page.click('#picker-list .pick:has(input[value="789@chatroom"])');
    await loaded();
    const chOnChats = await page.evaluate(() => {
      const part = (id) => document.querySelector(`#history-list .part[data-id="${id}"]`);
      return {has519: Boolean(part("789@chatroom:519")), state: document.querySelectorAll("#history-list .ch-state").length,
        note: part("789@chatroom:520")?.querySelector(".ch-note")?.textContent ?? ""};
    });
    await go(page, "#monitor?chat=" + enc("789@chatroom"));
    await page.waitForFunction(() => document.querySelector('#inbox-list .part[data-id="789@chatroom:519"]'), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const chOnMonitor = await page.evaluate(() => document.querySelector('#inbox-list .part[data-id="789@chatroom:519"] .ch-state')?.textContent ?? "");
    t("只读：会话页算力观察 #519（正文里有视频号分享链接）没有「视频号下载：…」那行，#520 视频号卡片的「卡片没有分享链接，下载不了」照留；监控页 #519 照写「视频号下载：下载中」",
      chOnChats.has519 && chOnChats.state === 0 && chOnChats.note === "卡片没有分享链接，下载不了" && chOnMonitor === "视频号下载：下载中", {chOnChats, chOnMonitor});

    /* 搜关键词：全部会话里搜「J6P」，名字行写「会话名 · 发送人」（自己发的只写会话名），关键词高亮，工具条和右键多「看上下文」 */
    await go(page, "#chats");
    await listed();
    await page.click("#picker-list .pick-all");
    await page.fill("#q-keyword", "J6P");
    await page.press("#q-keyword", "Enter");
    await loaded();
    q = await lastQuery();
    side = await right();
    const hits = await page.evaluate(() => {
      const byId = new Map([...window.__mock.db.messages, ...window.__mock.db.history].map((m) => [m.id, m]));
      return [...document.querySelectorAll("#history-list li.msg")].map((li) => {
        const m = byId.get(li.dataset.ids);
        const chat = m?.chat.name || m?.chat.id, self = m?.sender.id === window.__mock.db.me.id;
        return {id: li.dataset.ids, name: li.querySelector(".wx-msg-name")?.textContent ?? "", want: self ? chat : `${chat} · ${m?.sender.name}`,
          marks: [...li.querySelectorAll("mark")].map((x) => x.textContent)};
      });
    });
    const wantHits = await page.evaluate(() => [...window.__mock.db.messages, ...window.__mock.db.history].filter((m) => m.text.includes("J6P")).length);
    t("搜「J6P」：GET messages {chat: \"\", keyword: J6P}，标题「「J6P」· 全部会话」，每条一块；条数那行不写「每条最多 300 字」（结构化记录不截）",
      q?.keyword === "J6P" && q.chat === "" && side.title === "「J6P」· 全部会话" && hits.length === wantHits && wantHits >= 4
      && side.count === `已显示 ${wantHits} 条 · 已到最早`, {q, title: side.title, count: side.count, hits: hits.length, wantHits});
    t("  每块名字行是「会话名 · 发送人」（自己发的只写会话名），都有 <mark>J6P</mark>",
      hits.every((h) => h.name === h.want && h.marks.length > 0 && h.marks.every((x) => x === "J6P")), hits);
    await page.hover(blockOf("123@chatroom:1019"));
    const ctxTools = await tools("123@chatroom:1019");
    t("  悬停搜索结果：工具条出「看上下文」（没有链接的没有「原文」）", JSON.stringify(ctxTools) === JSON.stringify(["看上下文"]), ctxTools);
    await page.click(blockOf("456@chatroom:28") + " .wx-msg-name", {button: "right"});
    const searchMenu = await menu();
    t("  右键带链接的搜索结果：「复制」「原文」「看上下文」", JSON.stringify(searchMenu) === JSON.stringify(["复制", "原文", "看上下文"]), searchMenu);
    await page.keyboard.press("Escape");
    await shot(page, "chats-search");
    const stamp1019 = await page.evaluate(() => window.__mock.db.messages.find((m) => m.id === "123@chatroom:1019").timestamp);
    await page.hover(blockOf("123@chatroom:1019"));
    await page.click(blockOf("123@chatroom:1019") + ' .wx-msg-tools [aria-label="看上下文"]');
    await page.waitForFunction(() => document.querySelectorAll("#history-list .wx-msg.focus").length > 0, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    q = await lastQuery();
    const fromSearch = await page.evaluate(() => ({hash: location.hash, keyword: document.getElementById("q-keyword").value,
      title: document.getElementById("history-title").textContent, focus: document.querySelector("#history-list .wx-msg.focus")?.dataset.ids ?? ""}));
    t("  点「看上下文」：去 #chats?chat=<会话 id>&at=<这条的时间>，关键词清掉，打开产品群、高亮这一条；不是从监控来的，没有「返回监控」",
      fromSearch.hash === `#chats?chat=${enc("123@chatroom")}&at=${stamp1019}` && fromSearch.keyword === "" && fromSearch.title === "产品群·汽车AI"
      && fromSearch.focus.split(" ").includes("123@chatroom:1019") && q?.at === String(stamp1019) && q.keyword === "" && !(await right()).back.shown, {fromSearch, q, back: (await right()).back});

    // 已经停在这个会话的这一刻，又搜一次、在结果里点回同一条：地址没变也照样重新打开（关键词清掉、高亮这一条）
    await page.fill("#q-keyword", "数字");
    await page.press("#q-keyword", "Enter");
    await loaded();
    await page.hover(blockOf("123@chatroom:1019"));
    await page.click(blockOf("123@chatroom:1019") + ' .wx-msg-tools [aria-label="看上下文"]');
    await page.waitForFunction(() => document.querySelectorAll("#history-list .wx-msg.focus").length > 0, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    q = await lastQuery();
    const again = await page.evaluate(() => ({hash: location.hash, keyword: document.getElementById("q-keyword").value,
      title: document.getElementById("history-title").textContent, focus: document.querySelector("#history-list .wx-msg.focus")?.dataset.ids ?? ""}));
    t("  地址已经是那一条（在这个会话里又搜了一次）：点「看上下文」照样重新打开，关键词清掉、高亮这一条",
      again.hash === fromSearch.hash && again.keyword === "" && again.title === "产品群·汽车AI" && again.focus.split(" ").includes("123@chatroom:1019")
      && q?.keyword === "" && q.at === String(stamp1019), {again, q});

    /* 往前读失败了：说一声，停在顶上不一直重试；滚开顶上再回来才再试 */
    await go(page, "#chats");
    await listed();
    await page.locator("#picker-list .pick", {hasText: "产品群·汽车AI"}).click();
    await loaded();
    await page.evaluate(() => { window.__mock.db.failOlder = true; });
    await toTop();
    const failed = await page.evaluate(() => ({asked: window.__mock.queries.messages.length, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent,
      edge: document.getElementById("chats-older").textContent, msgs: document.querySelectorAll("#history-list .part").length}));
    await page.evaluate(() => { const box = document.getElementById("results-scroll"); box.scrollTop = 1; });
    await settle(page);
    await page.evaluate(() => { document.getElementById("results-scroll").scrollTop = 0; });
    await settle(page);
    const stayed = await asked();
    t("往前读失败：弹出原因，顶上那行不再写「正在读…」，停在顶上再滚也不重试",
      failed.toast === "读微信消息超时了，再试一次。" && failed.edge === "" && failed.msgs === 50 && stayed === failed.asked, {failed, stayed});
    await page.evaluate(() => { window.__mock.db.failOlder = false; });
    await page.evaluate(() => { document.getElementById("results-scroll").scrollTop = 600; });
    await settle(page);
    await toTop();
    side = await right();
    t("  滚开顶上再回来：再试一次，这回读到了（100 条）", (await asked()) === failed.asked + 1 && side.msgs === 100, {asked: await asked(), msgs: side.msgs});

    /* #chats?chat=…&at=…：取到那一秒为止的一页，那条高亮、在视野里 */
    const stamp160 = await page.evaluate(() => window.__mock.db.history.find((m) => m.id === "123@chatroom:160").timestamp);
    await go(page, `#chats?chat=${enc("123@chatroom")}&at=${stamp160}`);
    await listed();
    await loaded();
    q = await lastQuery();
    const focused = () => page.evaluate(() => {
      const row = document.querySelector("#history-list .wx-msg.focus"), box = document.getElementById("results-scroll");
      if (!row) return null;
      const [r, b] = [row.getBoundingClientRect(), box.getBoundingClientRect()];
      return {ids: row.dataset.ids, text: row.textContent, inView: r.top >= b.top - 1 && r.bottom <= b.bottom + 1, count: document.querySelectorAll("#history-list .focus").length};
    });
    let focus = await focused();
    t(`#chats?chat=123%40chatroom&at=<第 61 条历史的时间>：GET messages 带 at，那条有 .focus、在视野里，只高亮这一条`,
      q?.at === String(stamp160) && q.offset === "0" && focus?.ids.split(" ").includes("123@chatroom:160") && focus.inView && focus.count === 1, {q, focus});
    side = await right();
    t("  左边选中「产品群·汽车AI」，标题是会话名；直接打开的（不是从监控来的）没有「返回监控」",
      side.title === "产品群·汽车AI" && !side.back.shown && (await rows()).filter((r) => r.on).map((r) => r.name).join() === "产品群·汽车AI", side);

    /* 从监控「看上下文」进来：左边选中的是这个会话（用会话 id 找到名字），顶上「返回监控」指回监控刚才的地址 */
    for (const [chat, name] of [["123@chatroom", "产品群·汽车AI"], ["456@chatroom", "456@chatroom"]]) {
      const from = "#monitor?chat=" + enc(chat);
      await go(page, from);
      await rendered(page);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      // 最新那块（在最底，别人发的、有名字行）右键「看上下文」：at 是它的时间，会话页取到这一刻为止的一页，就是最新的一页
      await page.locator("#inbox-list li.msg").last().locator(".wx-msg-name").click({button: "right"});
      await page.locator(".wx-menu").getByRole("menuitem", {name: "看上下文", exact: true}).click();
      await listed();
      await loaded();
      const there = await where(page);
      list = await rows();
      side = await right();
      t(`监控里「${name}」最新那条右键「看上下文」：去 #chats?chat=<会话 id>&at=…，只显示会话页`,
        there.hash.startsWith("#chats?chat=" + enc(chat) + "&at=") && there.current.join() === "nav-chats" && there.shown.join() === "chats-view", there);
      t(`  左边只选中「${name}」这一行，没有多出一行「当前选中的会话」`,
        list.length === want.length && list.filter((r) => r.on).map((r) => r.name).join() === name, list.filter((r) => r.on || r.name === chat));
      t("  右边出这个会话最新的一页，标题是会话名；顶上有「返回监控」，指回监控刚才的地址",
        side.msgs === Math.min(50, await total(chat)) && side.title === name && side.back.shown && side.back.href === from && side.back.text.includes("返回监控"), side);
      p = await panes();
      t(narrow ? "  窄窗口：直接显示消息，顶栏只有「返回监控」，不叠一个回列表的「返回」" : "  宽窗口：两边都在", showing(p, "detail", false), p);
    }
    await shot(page, "chats-from-monitor");
    await page.click("#history-back");
    await settle(page);
    const back = await where(page);
    t("点「返回监控」回到监控页刚才的地址", back.hash === "#monitor?chat=" + enc("456@chatroom") && back.shown.join() === "monitor-view" && back.current.join() === "nav-monitor", back);

    /* 旧地址：#history?chat=…&at=…、#contacts?chat=…&at=… 换成 #chats?…，定位到那条 */
    const stamp = await page.evaluate(() => window.__mock.T0 - 12 * 60);  // 产品群里那条图片：09:48
    for (const old of ["history", "contacts"]) {
      await go(page, `#${old}?chat=${enc("123@chatroom")}&at=${stamp}`);
      await listed();
      await loaded();
      const ctx = await where(page);
      side = await right();
      focus = await focused();
      t(`#${old}?chat=…&at=… 换成 #chats?chat=…&at=…，落在会话页`, ctx.hash === `#chats?chat=${enc("123@chatroom")}&at=${stamp}` && ctx.shown.join() === "chats-view" && ctx.current.join() === "nav-chats", ctx);
      t("  定位到 at 那一秒的那条（图片），在视野里，只高亮这一块", focus?.ids.split(" ").includes("123@chatroom:1025") && focus.inView && focus.count === 1, focus);
      t("  左边选中「产品群·汽车AI」，标题是会话名；不是从监控来的，没有「返回监控」", side.title === "产品群·汽车AI" && !side.back.shown
        && (await rows()).filter((r) => r.on).map((r) => r.name).join() === "产品群·汽车AI", {side, rows: (await rows()).filter((r) => r.on)});
      p = await panes();
      t(narrow ? "  窄窗口：直接显示消息（定位要量得出高度），顶栏的「返回」回会话列表" : "  宽窗口：两边都在", showing(p, "detail", narrow), p);
    }
    await shot(page, "chats-context");
    await go(page, "#history");
    t("#history（不带会话）换成 #chats", (await where(page)).hash === "#chats" && (await where(page)).shown.join() === "chats-view", await where(page));

    /* 右键会话行：「查看名片」（只给联系人目录里有的，Ruling H）、「加到监控组…」（同联系人页那个菜单）；「全部会话」没有菜单 */
    await go(page, "#chats");
    await listed();
    const rowMenu = async (name) => {
      await page.locator("#picker-list .pick", {hasText: name}).first().click({button: "right"});
      await page.waitForFunction(() => document.querySelector(".wx-menu"), null, {timeout: 2000}).catch(() => {});
      return menu();
    };
    const fromRow = {};
    for (const name of ["产品群·汽车AI", "李四", "456@chatroom", "文件传输助手"]) {
      fromRow[name] = await rowMenu(name);
      await page.keyboard.press("Escape");
    }
    await page.locator("#picker-list .pick", {hasText: "全部会话"}).click({button: "right"});
    await page.waitForTimeout(200);
    fromRow["全部会话"] = await menu();
    await page.mouse.click(5, 5);
    const both = JSON.stringify(["查看名片", "加到监控组…"]);
    t("右键会话行：联系人目录里有的（产品群、李四、名字空的群）是「查看名片」「加到监控组…」；文件传输助手只有「加到监控组…」；「全部会话」没有菜单",
      JSON.stringify(fromRow["产品群·汽车AI"]) === both && JSON.stringify(fromRow["李四"]) === both && JSON.stringify(fromRow["456@chatroom"]) === both
      && JSON.stringify(fromRow["文件传输助手"]) === JSON.stringify(["加到监控组…"]) && fromRow["全部会话"].length === 0, fromRow);
    await rowMenu("产品群·汽车AI");
    await shot(page, "chats-row-menu");
    await page.locator(".wx-menu").getByRole("menuitem", {name: "加到监控组…", exact: true}).click();
    await settle(page);
    const addMenu = await page.$$eval(".wx-menu [role^=menuitem]", (items) => items.map((b) => ({text: b.textContent.trim(), disabled: b.disabled, checked: b.getAttribute("aria-checked")})));
    t("  「加到监控组…」：接着出各组的菜单（已经有这个会话的情报群打勾、点不了），最后「新建监控组…」",
      JSON.stringify(addMenu.map((m) => m.text)) === JSON.stringify(["情报群", "随手记", "供应链", "新建监控组…"]) && addMenu[0].disabled && addMenu[0].checked === "true"
      && addMenu.slice(1, 3).every((m) => !m.disabled && m.checked === "false") && !addMenu[3].disabled, addMenu);
    await page.locator(".wx-menu").getByRole("menuitemcheckbox", {name: "随手记", exact: true}).click();
    await page.waitForFunction(() => location.hash === "#monitor/g2/settings", null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const added = await page.evaluate(() => ({hash: location.hash, chips: [...document.querySelectorAll("#g-chats .chip > span:not(.wx-avatar)")].map((s) => s.textContent),
      state: document.getElementById("g-save-state").textContent}));
    t("  选「随手记」：去 #monitor/g2/settings（地址里没有 add），会话标签里多了「产品群·汽车AI」，有改动未保存",
      added.hash === "#monitor/g2/settings" && added.chips.at(-1) === "产品群·汽车AI" && added.state === "有改动未保存", added);
    // 没保存就走：确认放弃（不然下一次重新载入会被 beforeunload 拦住）
    await page.evaluate(() => { window.confirm = () => true; });
    await hop(page, "#chats");
    await listed();
    await rowMenu("李四");
    await page.locator(".wx-menu").getByRole("menuitem", {name: "查看名片", exact: true}).click();
    await settle(page);
    const card = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("contact-name")?.textContent ?? null,
      shown: document.getElementById("contact-card").checkVisibility()}));
    t("  右键李四「查看名片」：去 #contacts/wxid_li4，出李四的名片", card.hash === "#contacts/wxid_li4" && card.name === "李四" && card.shown, card);

    /* 视频号：下载记录是一整块白底圆角块，一条一行、细线隔开；「下载」通栏 */
    await go(page, "#channels");
    const ch = await page.evaluate(() => {
      const list = document.getElementById("channels-list"), cs = getComputedStyle(list), rows = [...list.children];
      const probe = document.createElement("i");
      probe.style.backgroundColor = "var(--wx-card-bg)";
      document.body.append(probe);
      const card = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return {rows: rows.length, bg: cs.backgroundColor, card, radius: cs.borderTopLeftRadius,
        rowBg: rows.map((r) => getComputedStyle(r).backgroundColor), rowTop: rows.map((r) => getComputedStyle(r).borderTopWidth),
        btn: document.querySelector("#channels-form .btn.primary").getBoundingClientRect().width, input: document.getElementById("channels-input").getBoundingClientRect().width};
    });
    t("视频号：下载记录是一整块白底圆角块（6px），里面每条没有自己的底色，第二条起顶上一条细线，「下载」和文本框一样宽",
      ch.rows === 2 && ch.bg === ch.card && ch.radius === "6px" && ch.rowBg.every((c) => c === "rgba(0, 0, 0, 0)")
      && ch.rowTop.join() === "0px,1px" && Math.abs(ch.btn - ch.input) < 1, ch);
    await shot(page, "channels");
  },
  // 联系人页（微信「通讯录」）：左边群聊、公众号、企业微信三段（可收起，记在 localStorage）、好友按字母分组（小标题吸顶）、搜索；
  // 右边名片（人、群、公众号）、监控状态、「看聊天记录」「加到监控组…」；「加到监控组…」进组设置带好会话、没保存；几千个联系人；窄窗口
  async contacts(page, t) {
    const narrow = width < 760;
    const enc = encodeURIComponent;
    const OPEN = "wx-contacts-open";
    // 左边每一项：段头（第几段、名字、人数、展开没有）、字母小标题、联系人行（微信号、名字、选中没有）、「继续下滑」
    const items = () => page.$$eval("#contact-list > li", (lis) => lis.map((li) => {
      const sec = li.querySelector("[data-section]"), row = li.querySelector("a.ct-row");
      if (sec) return {type: "section", key: sec.dataset.section, name: sec.querySelector(".ct-section-name")?.textContent, count: sec.querySelector(".ct-count")?.textContent,
        open: sec.getAttribute("aria-expanded") === "true"};
      if (li.matches(".ct-letter")) return {type: "letter", key: li.textContent};
      if (row) return {type: "row", key: row.dataset.id, kind: row.dataset.kind, name: row.querySelector(".row-name")?.textContent, current: row.getAttribute("aria-current") === "true"};
      return {type: li.className || "other", key: li.textContent};
    }));
    const listed = () => page.waitForFunction(() => document.querySelectorAll("#contact-list a.ct-row").length > 0, null, {timeout: 3000}).catch(() => {});
    const rowSel = (id) => `#contact-list a.ct-row[data-id="${id}"]`;
    // 名片：名字、小字（群的人数）、字段（左名右值）、监控状态（每行的字和链接）、成员墙、「还有 N 人」、按钮；64px 头像；没选时的提示
    const card = () => page.evaluate(() => {
      const c = document.getElementById("contact-card"), empty = document.getElementById("contact-empty");
      const face = c.querySelector(".ct-face .wx-avatar"), r = face?.getBoundingClientRect();
      const sig = [...c.querySelectorAll(".ct-facts dd")].find((dd) => dd.previousElementSibling?.textContent === "个性签名");
      return {shown: c.checkVisibility(), id: c.dataset.id ?? "", name: c.querySelector("#contact-name")?.textContent ?? "", sub: c.querySelector(".ct-sub")?.textContent ?? "",
        facts: [...c.querySelectorAll(".ct-facts > div")].map((d) => [d.querySelector("dt").textContent, d.querySelector("dd").textContent]),
        sigLines: sig ? Math.round(sig.getBoundingClientRect().height / parseFloat(getComputedStyle(sig).lineHeight)) : 0,
        monitor: [...c.querySelectorAll(".ct-monitor")].map((p) => ({text: p.textContent, links: [...p.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("href")])})),
        members: [...c.querySelectorAll(".ct-member")].map((m) => m.querySelector(".ct-member-name")?.textContent),
        memberFaces: [...c.querySelectorAll(".ct-member .wx-avatar-img")].map((i) => i.getAttribute("src")),
        perRow: new Set([...c.querySelectorAll(".ct-member")].slice(0, 6).map((m) => Math.round(m.getBoundingClientRect().top))).size,
        more: c.querySelector(".ct-more")?.textContent ?? "",
        face: face ? {box: `${r.width}×${r.height}`, radius: getComputedStyle(face).borderTopLeftRadius, img: face.querySelector("img")?.getAttribute("src") ?? null} : null,
        actions: [...c.querySelectorAll(".ct-actions > *")].map((b) => b.textContent.trim()),
        empty: empty.checkVisibility() ? empty.textContent : ""};
    });
    const panes = () => page.evaluate(() => {
      const w = (node) => (node ? node.getBoundingClientRect().width : 0);
      return {pane: document.getElementById("contacts-view").dataset.pane, list: w(document.querySelector("#contacts-view > .wx-list-col")),
        card: w(document.querySelector("#contacts-view > .contact-pane")), back: w(document.getElementById("contacts-back"))};
    });
    const menu = () => page.$$eval(".wx-menu [role^=menuitem]", (bs) => bs.map((b) => ({text: b.textContent.trim(), disabled: b.disabled, checked: b.getAttribute("aria-checked")})));
    const landed = async (hash, timeout = 3000) => {
      await page.waitForFunction((h) => location.hash === h, hash, {timeout}).catch(() => {});
      await settle(page);
    };
    const chips = () => page.$$eval("#g-chats .chip > span:not(.wx-avatar)", (s) => s.map((x) => x.textContent));
    const stub = (answer) => page.evaluate((a) => { window.__confirms = []; window.confirm = (m) => { window.__confirms.push(m); return a; }; }, answer);
    const openAdd = async () => {
      await page.click("#contact-add");
      await page.waitForFunction(() => document.querySelector(".wx-menu"), null, {timeout: 2000}).catch(() => {});
    };
    const pickGroup = (name) => page.locator(".wx-menu").getByRole(name === "新建监控组…" ? "menuitem" : "menuitemcheckbox", {name, exact: true}).click();

    /* 打开 #contacts：只亮「联系人」；三段默认收起，好友按字母分组（A…Z，# 在最后） */
    await go(page, "#contacts");
    await listed();
    const at = await where(page);
    t("#contacts：只有「联系人」高亮，只显示 #contacts-view", at.hash === "#contacts" && at.current.join() === "nav-contacts" && at.shown.join() === "contacts-view", at);
    // 照假接口的目录（已经按段、字母、全拼排好）自己算出好友那部分该有的样子：每换一个字母先出一个小标题
    const dir = await page.evaluate(async () => (await (await fetch("/api/contacts")).json()).contacts);
    const friendsWant = [];
    for (const c of dir.filter((x) => x.kind === "friend")) {
      if (friendsWant.at(-1)?.letter !== c.initial) friendsWant.push({letter: c.initial, ids: []});
      friendsWant.at(-1).ids.push(c.id);
    }
    let list = await items();
    const sections = list.filter((x) => x.type === "section");
    t("三段依次是「群聊」「公众号」「企业微信」，段头写人数（4、3、2），默认都收起，下面没有群、公众号、企业微信的行",
      JSON.stringify(sections.map((s) => [s.key, s.name, s.count, s.open])) === JSON.stringify([["group", "群聊", "4", false], ["official", "公众号", "3", false], ["openim", "企业微信", "2", false]])
      && list.slice(0, 3).every((x) => x.type === "section") && !list.some((x) => x.type === "row" && x.kind !== "friend"), sections);
    const friendsGot = [];
    for (const x of list.slice(3)) {
      if (x.type === "letter") friendsGot.push({letter: x.key, ids: []});
      else if (x.type === "row") friendsGot.at(-1)?.ids.push(x.key);
    }
    t("好友按字母分组：A B C D F G H J K L M N O Q R S T W X Y Z #（没人的字母不出），每组按全拼排，和目录一致；备注「老曹」分在 L，「2号机」「☆星星」在 #",
      JSON.stringify(friendsGot) === JSON.stringify(friendsWant) && friendsGot.map((g) => g.letter).join("") === "ABCDFGHJKLMNOQRSTWXYZ#"
      && friendsGot.find((g) => g.letter === "L")?.ids.includes("wxid_cao") && friendsGot.at(-1).ids.join() === "wxid_star,wxid_num", {friendsGot, friendsWant});
    const look = await page.evaluate(() => {
      const row = document.querySelector('#contact-list a.ct-row[data-id="wxid_li4"]'), face = row.querySelector(".wx-avatar").getBoundingClientRect();
      return {name: row.querySelector(".row-name").textContent, box: `${face.width}×${face.height}`, img: row.querySelector(".wx-avatar-img")?.getAttribute("src") ?? null,
        w: row.querySelector(".wx-avatar-img")?.naturalWidth ?? 0, sub: row.querySelectorAll(".row-sub").length};
    });
    t("每行 36px 真头像加名字（李四：/api/avatar?u=wxid_li4，取到了），没有第二行", look.name === "李四" && look.box === "36×36" && look.img === "/api/avatar?u=wxid_li4" && look.w > 0 && look.sub === 0, look);
    const faceBg = await page.evaluate(() => {
      const img = document.querySelector('#contact-list a.ct-row[data-id="wxid_li4"] .wx-avatar-img'), probe = document.createElement("i");
      probe.style.backgroundColor = "var(--wx-card-bg)";
      document.body.append(probe);
      const want = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return {got: img ? getComputedStyle(img).backgroundColor : null, want};
    });
    t("头像图自己有不透明的底（--wx-card-bg）：透明的 PNG 头像不透出下面的字母方块", faceBg.got === faceBg.want && faceBg.want !== "rgba(0, 0, 0, 0)", faceBg);
    await shot(page, "contacts");

    /* 目录读过之后，微信里加了个好友：会话列表重读（「刷新列表」；重新提取密钥之后也走这里），目录跟着重读，新好友出现 */
    const readsBefore = await page.evaluate(() => window.__mock.gets.contacts);
    await page.evaluate(() => {
      window.__mock.db.contacts.push({id: "wxid_new", kind: "friend", nick: "新朋友", remark: "", alias: "", signature: "", qp: "xinpengyou", pyi: "XPY", rqp: "", rpyi: ""});
      document.getElementById("chat-refresh").click();   // 「刷新列表」在选会话对话框里：重读会话列表
    });
    await page.waitForFunction(() => document.querySelector('#contact-list a.ct-row[data-id="wxid_new"]'), null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const refreshed = {reads: (await page.evaluate(() => window.__mock.gets.contacts)) - readsBefore,
      x: (await items()).filter((x, i, all) => x.type === "row" && all.slice(0, i).filter((y) => y.type === "letter").at(-1)?.key === "X").map((x) => x.key)};
    t("目录读过之后加了好友「新朋友」，会话列表重读：目录跟着重读一次（GET contacts +1），「新朋友」出现在 X 组（徐来前面）",
      refreshed.reads === 1 && JSON.stringify(refreshed.x) === JSON.stringify(["wxid_new", "wxid_xu"]), refreshed);

    /* 展开「群聊」：记进 localStorage，重载还是展开的；读不出来（坏的 JSON）当全收起 */
    await page.click('#contact-list [data-section="group"]');
    await settle(page);
    list = await items();
    const stored = await page.evaluate((k) => localStorage.getItem(k), OPEN);
    const groupsShown = list.filter((x) => x.type === "row" && x.kind === "group").map((x) => x.key);
    const focusAfter = await page.evaluate(() => document.activeElement?.dataset?.section ?? document.activeElement?.tagName);
    t("点「群聊」：展开，四个群跟在段头后面（按全拼排），焦点留在段头上；localStorage 记 {\"group\":true,\"official\":false,\"openim\":false}",
      list[0].open && JSON.stringify(groupsShown) === JSON.stringify(dir.filter((c) => c.kind === "group").map((c) => c.id)) && list[1].type === "row"
      && JSON.stringify(JSON.parse(stored ?? "null")) === JSON.stringify({group: true, official: false, openim: false}) && focusAfter === "group", {list: list.slice(0, 6), stored, focusAfter});
    await go(page, "#contacts");
    await listed();
    list = await items();
    t("重载：「群聊」还是展开的，「公众号」「企业微信」收着", list[0].open && !list.find((x) => x.key === "official").open && !list.find((x) => x.key === "openim").open
      && list.filter((x) => x.type === "row" && x.kind === "group").length === 4, list.slice(0, 8));
    await page.evaluate((k) => localStorage.setItem(k, "{坏的"), OPEN);
    await go(page, "#contacts");
    await listed();
    list = await items();
    t("localStorage 里的值读不出来：当全收起，页面照常", list.filter((x) => x.type === "section").every((s) => !s.open) && list.some((x) => x.type === "row"), list.slice(0, 4));
    await page.evaluate((k) => localStorage.removeItem(k), OPEN);  // 别的检查从全收起开始

    /* 列表重画不丢键盘焦点（spec 10.1，按 key 对账）：键盘焦点在第二行（「公众号」段头），按空格展开、列表重画：拿着焦点的还是同一个元素，
       没变的行（「群聊」段头、第一个好友）原地留着，不是重新造的 */
    await page.focus('#contact-list [data-section="official"]');
    const heldC = await page.evaluate(() => {
      const list = document.getElementById("contact-list");
      window.__kept = {head: document.activeElement, group: list.querySelector('[data-section="group"]'), friend: list.querySelector('a.ct-row[data-kind="friend"]')};
      return {second: list.children[1]?.querySelector("[data-section]")?.dataset.section, focus: document.activeElement?.dataset?.section};
    });
    await page.keyboard.press("Space");
    await settle(page);
    const keptC = await page.evaluate(() => {
      const list = document.getElementById("contact-list");
      return {same: document.activeElement === window.__kept.head, open: window.__kept.head.getAttribute("aria-expanded"),
        group: list.querySelector('[data-section="group"]') === window.__kept.group, friend: list.querySelector('a.ct-row[data-kind="friend"]') === window.__kept.friend,
        officials: list.querySelectorAll('a.ct-row[data-kind="official"]').length};
    });
    t("键盘焦点在第二行（「公众号」段头），按空格展开：三个公众号出来了，焦点还在同一个段头元素上，「群聊」段头和第一个好友那行是原来的元素（没有整列重造）",
      heldC.second === "official" && heldC.focus === "official" && keptC.open === "true" && keptC.officials === 3 && keptC.same && keptC.group && keptC.friend, {heldC, keptC});
    await page.evaluate((k) => localStorage.removeItem(k), OPEN);
    await go(page, "#contacts");   // 下面的检查从全收起开始
    await listed();

    /* 字母小标题吸顶：滚过「B」的小标题之后，它停在列表顶上、盖在上面 */
    const sticky = await page.evaluate(async () => {
      const list = document.getElementById("contact-list"), head = list.querySelector('.ct-letter[data-letter="B"]') ?? [...list.querySelectorAll(".ct-letter")].find((n) => n.textContent === "B");
      list.scrollTop = head.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop + 30;
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
      const top = list.getBoundingClientRect().top, h = head.getBoundingClientRect();
      const hit = document.elementFromPoint(h.left + 20, top + 2);
      return {scrolled: list.scrollTop, listTop: top, headTop: h.top, onTop: head.contains(hit), position: getComputedStyle(head).position};
    });
    t("字母小标题吸顶：往下滚过「B」之后，它的 top 等于列表顶，列表最上面看到的就是它", sticky.scrolled > 0 && Math.abs(sticky.headTop - sticky.listTop) < 0.5 && sticky.onTop
      && sticky.position === "sticky", sticky);
    await shot(page, "contacts-sticky");

    /* 搜索：备注、昵称、微信号、全拼、首字母都能搜；有字时不分段，人和群混在一起按名字排 */
    const search = async (q) => {
      await page.fill("#contact-search", q);
      await page.waitForFunction(() => !document.querySelector("#contact-list > .ct-section, #contact-list > .ct-letter") || !document.getElementById("contact-search").value, null, {timeout: 2000}).catch(() => {});
      await settle(page);
      return items();
    };
    const found = {};
    for (const q of ["ajie", "aj", "阿杰", "AJ", "Jay", "jay_run"]) found[q] = (await search(q)).map((x) => (x.type === "row" ? x.key : x.type));
    t("搜「ajie」「aj」「阿杰」（还有大写的「AJ」、昵称「Jay」、微信号「jay_run」）都找到阿杰（wxid_a），结果里只有联系人行，没有段头、字母小标题",
      Object.values(found).every((got) => got.includes("wxid_a") && !got.some((x) => ["section", "letter"].includes(x))), found);
    // 没有自定义微信号的，名片上的「微信号」是内部 id：按它也搜得到（Bob 是 wxid_b、丁一是 wxid_ding，群按 123@chatroom）
    const byId = {};
    for (const q of ["wxid_b", "WXID_DING", "123@chatroom"]) byId[q] = (await search(q)).map((x) => x.key);
    t("没有自定义微信号的按内部 id（名片上写的微信号）也搜得到：wxid_b 找到 Bob，WXID_DING 找到丁一，123@chatroom 找到产品群",
      byId.wxid_b.includes("wxid_b") && JSON.stringify(byId.WXID_DING) === JSON.stringify(["wxid_ding"]) && JSON.stringify(byId["123@chatroom"]) === JSON.stringify(["123@chatroom"]), byId);
    list = await search("zh");
    t("搜「zh」：人、群、公众号、企业微信混在一起，按名字（全拼）排",
      JSON.stringify(list.map((x) => x.key)) === JSON.stringify(["wxid_fang", "wxid_zhang3", "zhangwei@openim", "wxid_zhao6", "999@chatroom", "gh_zj", "wxid_zhou7"]), list);
    list = await search("没有这个人");
    const hint = await page.evaluate(() => { const h = document.getElementById("contact-hint"); return h.checkVisibility() ? h.textContent : ""; });
    t("搜不到：列表空着，下面写「没有匹配的联系人」", list.length === 0 && hint === "没有匹配的联系人", {list, hint});
    list = await search("");
    t("清空搜索：三段和字母分组都回来", list.filter((x) => x.type === "section").length === 3 && list.some((x) => x.type === "letter"), list.slice(0, 5));

    /* 名片：人（阿杰：备注、昵称不同、自定义微信号、两行签名）；点一行出名片，这一行选中 */
    await page.click(rowSel("wxid_a"));
    await landed("#contacts/wxid_a");
    let c = await card();
    t("点阿杰：地址 #contacts/wxid_a，这一行选中，右边出名片", c.shown && c.id === "wxid_a" && c.empty === ""
      && (await items()).filter((x) => x.current).map((x) => x.key).join() === "wxid_a", {c, current: (await items()).filter((x) => x.current)});
    t("人的名片：64px 头像（圆角 6px）、名字是备注「阿杰」；昵称「Jay」（和备注不同才写）、微信号写自定义的「jay_run」、个性签名两行照原样换行；不在任何组里，没有监控状态",
      c.name === "阿杰" && c.face?.box === "64×64" && c.face.radius === "6px"
      && JSON.stringify(c.facts) === JSON.stringify([["昵称", "Jay"], ["微信号", "jay_run"], ["个性签名", "爱跑步，也爱代码\n周末去越野"]]) && c.sigLines === 2
      && c.monitor.length === 0 && c.sub === "", c);
    t("名片下面两个按钮：「看聊天记录」「加到监控组…」", JSON.stringify(c.actions) === JSON.stringify(["看聊天记录", "加到监控组…"]), c.actions);
    await shot(page, "contacts-card-person");
    await hop(page, "#contacts/wxid_b");
    c = await card();
    t("没有备注、没有自定义微信号、没有签名的人（Bob）：只有「微信号」一行，写内部 id wxid_b", c.name === "Bob" && JSON.stringify(c.facts) === JSON.stringify([["微信号", "wxid_b"]]), c);
    await hop(page, "#contacts/gh_auto");
    const gh = {auto: await card()};
    await hop(page, "#contacts/gh_zj");
    gh.zj = await card();
    t("公众号的名片：名字、微信号（有自定义的用它）、简介（有才写）",
      gh.auto.name === "汽车之心" && JSON.stringify(gh.auto.facts) === JSON.stringify([["微信号", "gh_auto"], ["简介", "汽车科技媒体，每天看懂智能车"]])
      && gh.zj.name === "智驾观察" && JSON.stringify(gh.zj.facts) === JSON.stringify([["微信号", "zhijia_gc"]]), gh);

    /* 群的名片：「45 人」、成员墙 40 个（一行 5 个）、「还有 5 人」；在情报群里：「监控中 · 情报群」，组名链到 #monitor/g1 */
    await hop(page, "#contacts/" + enc("123@chatroom"));
    c = await card();
    t("群的名片：群名、「45 人」，成员墙 40 个（群主张三在前、每个成员一个头像加名字），一行 5 个，多的写「还有 5 人」",
      c.name === "产品群·汽车AI" && c.sub === "45 人" && c.members.length === 40 && c.members.slice(0, 5).join() === "张三,李四,赵六,Ray,成员00"
      && c.perRow === 2 && c.more === "还有 5 人" && c.facts.length === 0 && c.memberFaces.includes("/api/avatar?u=wxid_zhang3"), c);
    t("群在情报群里：写一行「监控中 · 情报群」，组名是 #monitor/g1 的链接",
      JSON.stringify(c.monitor) === JSON.stringify([{text: "监控中 · 情报群", links: [["情报群", "#monitor/g1"]]}]), c.monitor);
    await shot(page, "contacts-card-group");
    await hop(page, "#contacts/wxid_li4");
    c = await card();
    t("李四在情报群（监控中）和供应链（已暂停）里：「监控中 · 情报群」「已暂停 · 供应链」两行，组名各链到自己的组；名片头像是真头像（/api/avatar?u=wxid_li4），64×64",
      JSON.stringify(c.monitor) === JSON.stringify([{text: "监控中 · 情报群", links: [["情报群", "#monitor/g1"]]}, {text: "已暂停 · 供应链", links: [["供应链", "#monitor/g3"]]}])
      && c.face?.img === "/api/avatar?u=wxid_li4" && c.face.box === "64×64", c);
    await page.evaluate(() => { window.__mock.db.groups.find((g) => g.id === "g1").running = false; });
    await page.waitForFunction(() => document.querySelectorAll("#contact-card .ct-monitor").length === 1, null, {timeout: 4000}).catch(() => {});
    c = await card();
    t("情报群在别处暂停了：下一次轮询后名片跟着变成「已暂停 · 情报群、供应链」",
      JSON.stringify(c.monitor) === JSON.stringify([{text: "已暂停 · 情报群、供应链", links: [["情报群", "#monitor/g1"], ["供应链", "#monitor/g3"]]}]), c.monitor);
    await hop(page, "#contacts/wxid_m01");
    c = await card();
    t("不在目录里的（群里的陌生人）：不出名片，右边写「没有这个联系人」", !c.shown && c.empty === "没有这个联系人", c);

    /* 「看聊天记录」去 #chats?chat=<微信号> */
    await go(page, "#contacts/wxid_a");
    await page.click("#contact-chat");
    await landed("#chats?chat=wxid_a");
    await page.waitForFunction(() => !document.getElementById("history-empty").hidden, null, {timeout: 3000}).catch(() => {});
    const chat = await page.evaluate(() => ({hash: location.hash, shown: [...document.querySelectorAll("#console > [id$='-view']")].filter((v) => !v.hidden).map((v) => v.id).join(),
      empty: document.getElementById("history-empty").hidden ? "" : document.getElementById("history-empty").textContent}));
    t("「看聊天记录」：去 #chats?chat=wxid_a，会话页打开（没聊过，写「没有聊天记录」）", chat.hash === "#chats?chat=wxid_a" && chat.shown === "chats-view" && chat.empty === "没有聊天记录", chat);
    const picked = await page.evaluate(() => [...document.querySelectorAll("#picker-list .pick")].filter((l) => l.querySelector("input").checked)
      .map((l) => ({value: l.querySelector("input").value, name: l.querySelector(".pick-name").textContent})));
    t("  阿杰不在会话列表里：左边补的那一行（选中）写联系人目录里的名字「阿杰」，不写 wxid_a；查的还是 wxid_a",
      JSON.stringify(picked) === JSON.stringify([{value: "wxid_a", name: "阿杰"}]) && (await page.evaluate(() => window.__mock.queries.messages?.at(-1)?.chat)) === "wxid_a", picked);

    /* 「加到监控组…」：各组，已经有这个会话的打勾、点不了；最后「新建监控组…」 */
    await go(page, "#contacts/" + enc("123@chatroom"));
    await openAdd();
    let m = await menu();
    const expanded = await page.getAttribute("#contact-add", "aria-expanded");
    t("「加到监控组…」：小菜单列出各组（情报群、随手记、供应链），最后「新建监控组…」；已经有这个群的情报群打勾、disabled",
      JSON.stringify(m.map((x) => x.text)) === JSON.stringify(["情报群", "随手记", "供应链", "新建监控组…"]) && m[0].disabled && m[0].checked === "true"
      && m.slice(1, 3).every((x) => !x.disabled && x.checked === "false") && !m[3].disabled && expanded === "true", {m, expanded});
    const firstFocus = await page.evaluate(() => document.activeElement?.textContent);
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    const walk = [firstFocus, await page.evaluate(() => document.activeElement?.textContent)];
    await page.keyboard.press("ArrowDown");
    walk.push(await page.evaluate(() => document.activeElement?.textContent));
    t("菜单打开时焦点在第一个点得了的组（随手记），键盘上下跳过点不了的那项", JSON.stringify(walk) === JSON.stringify(["随手记", "新建监控组…", "随手记"]), walk);
    await shot(page, "contacts-add-menu");
    await page.click("#contact-add");
    t("再点「加到监控组…」：菜单收起", (await menu()).length === 0 && (await page.getAttribute("#contact-add", "aria-expanded")) === "false", await menu());
    await openAdd();
    await pickGroup("随手记");
    await landed("#monitor/g2/settings");
    const g2 = await page.evaluate(() => ({hash: location.hash, title: document.getElementById("g-title").textContent, state: document.getElementById("g-save-state").textContent,
      status: document.getElementById("g-status").textContent.trim(), statusW: document.getElementById("g-status").getBoundingClientRect().width, nav: document.getElementById("nav-monitor").getAttribute("href")}));
    let tags = await chips();
    t("选「随手记」：到 #monitor/g2/settings（add 已经从地址里去掉），会话标签里多了「产品群·汽车AI」，底栏「有改动未保存」、组名旁「未保存」",
      g2.hash === "#monitor/g2/settings" && g2.title === "随手记" && JSON.stringify(tags) === JSON.stringify(["文件传输助手", "456@chatroom", "产品群·汽车AI"])
      && g2.state === "有改动未保存" && g2.status === "未保存" && g2.statusW > 0 && g2.nav === "#monitor/g2/settings", {g2, tags});
    await stub(true);
    await go(page, "#monitor/g2/settings");
    await rendered(page);
    tags = await chips();
    t("  重载：标签里没有它（没保存，地址里也没有 add，不会再加一次）", JSON.stringify(tags) === JSON.stringify(["文件传输助手", "456@chatroom"]), tags);
    // 组里已经有这个会话（菜单里点不了；手打地址也一样）：不重复加，也不算改动
    await go(page, "#monitor/g1/settings?add=" + enc("123@chatroom"));
    await rendered(page);
    const same = await page.evaluate(() => ({hash: location.hash, state: document.getElementById("g-save-state").textContent}));
    tags = await chips();
    t("  组里已经有这个会话（#monitor/g1/settings?add=123%40chatroom）：不重复加，不算改动，地址里的 add 照样去掉",
      same.hash === "#monitor/g1/settings" && same.state === "" && tags.filter((x) => x === "产品群·汽车AI").length === 1, {same, tags});

    await go(page, "#contacts/wxid_a");
    await openAdd();
    await pickGroup("新建监控组…");
    await landed("#monitor/new");
    const fresh = await page.evaluate(() => ({hash: location.hash, title: document.getElementById("g-title").textContent}));
    tags = await chips();
    t("选「新建监控组…」：到 #monitor/new（地址里没有 add），新表单的会话里已经有阿杰（名字取自联系人目录）",
      fresh.hash === "#monitor/new" && fresh.title === "新建监控组" && JSON.stringify(tags) === JSON.stringify(["阿杰"]), {fresh, tags});
    await stub(true);
    await hop(page, "#contacts");

    /* 选的组刚在别处删了：弹「这个监控组已经不在了」，回到 #monitor */
    await go(page, "#contacts/" + enc("123@chatroom"));
    await openAdd();
    await page.evaluate(() => { window.__mock.db.groups = window.__mock.db.groups.filter((g) => g.id !== "g2"); });
    await pickGroup("随手记");
    await landed("#monitor", 7000);
    const gone = await page.evaluate(() => ({hash: location.hash, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent,
      shown: [...document.querySelectorAll("#console > [id$='-view']")].filter((v) => !v.hidden).map((v) => v.id).join()}));
    t("选的组（随手记）刚在别处删了：弹「这个监控组已经不在了」，回到 #monitor", gone.hash === "#monitor" && gone.toast === "这个监控组已经不在了" && gone.shown === "monitor-view", gone);

    /* 改着另一个组没保存：离开前先问，取消就留在原处（Review Focus 4）。联系人页上不会还有没保存的组设置——走到联系人页这一步已经问过了 */
    await go(page, "#monitor/g1/settings");
    await rendered(page);
    await stub(false);
    await page.fill("#g-name", "情报群改");
    await page.click("#nav-contacts");
    await settle(page);
    let kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms}));
    t("情报群改了组名没保存，点侧栏「联系人」：先问「放弃修改？」，取消就留在情报群的设置，改动还在",
      kept.hash === "#monitor/g1/settings" && kept.name === "情报群改" && kept.confirms.length === 1 && kept.confirms[0].includes("放弃修改"), kept);
    await stub(true);
    await page.click("#nav-contacts");
    await landed("#contacts");
    await hop(page, "#contacts/" + enc("123@chatroom"));
    await openAdd();
    await pickGroup("随手记");
    await landed("#monitor/g2/settings");
    const asked = await page.evaluate(() => window.__confirms.length);
    await stub(false);
    await page.evaluate(() => history.back());
    await settle(page);
    kept = await page.evaluate(() => ({hash: location.hash, confirms: window.__confirms}));
    tags = await chips();
    t("确认放弃后到联系人页，再「加到监控组…」选随手记：不再问（情报群的改动已经放弃）；进了随手记、带着没保存的会话，按返回先问，取消就留在随手记的设置",
      asked === 1 && kept.hash === "#monitor/g2/settings" && kept.confirms.length === 1 && tags.includes("产品群·汽车AI"), {asked, kept, tags});
    await stub(true);
    await hop(page, "#contacts");

    /* 一个企业微信联系人都没有：不出这一段；联系人库读不到：列表下面写一句 */
    await go(page, "#contacts", "no-openim");
    await listed();
    list = await items();
    t("没有企业微信联系人：只有「群聊」「公众号」两段", list.filter((x) => x.type === "section").map((s) => s.key).join() === "group,official", list.slice(0, 4));
    await go(page, "#contacts", "no-contacts");
    await settle(page);
    const none = await page.evaluate(() => ({n: document.querySelectorAll("#contact-list > li").length,
      hint: document.getElementById("contact-hint").checkVisibility() ? document.getElementById("contact-hint").textContent : ""}));
    t("联系人库读不到（空目录）：列表空着，写「没有读到联系人」", none.n === 0 && none.hint === "没有读到联系人", none);
    // 目录还在读（slow-contacts：GET contacts 800 毫秒才回）：列表下面写「正在读取…」，读到了换成目录、提示收起（不经 go()：它会等到请求回来）
    await page.goto("about:blank");
    await page.goto(`${ORIGIN}/?state=slow-contacts#contacts`);
    await page.waitForFunction(() => window.__mock?.db.contactsAsked > 0, null, {timeout: 3000}).catch(() => {});
    const hintNow = () => page.evaluate(() => ({rows: document.querySelectorAll("#contact-list a.ct-row").length,
      hint: document.getElementById("contact-hint").checkVisibility() ? document.getElementById("contact-hint").textContent : ""}));
    const reading = await hintNow();
    await listed();
    await settle(page);
    const arrived = await hintNow();
    t("目录还在读：列表空着，下面写「正在读取…」；读到之后出了目录，提示收起",
      reading.rows === 0 && reading.hint === "正在读取…" && arrived.rows > 0 && arrived.hint === "", {reading, arrived});

    /* 几千个联系人（Review Focus 3）：首屏只画一块，头像只取露出来的，搜索 300ms 内出结果 */
    avatarHits = 0;
    await go(page, "#contacts", "many");
    await listed();
    const firstScreen = await page.evaluate(() => ({n: document.querySelectorAll("#contact-list > li").length, sentinel: Boolean(document.querySelector("#contact-list > .list-sentinel")),
      groups: document.querySelector('#contact-list [data-section="group"] .ct-count')?.textContent}));
    const hits = avatarHits;
    t("3000 个好友 + 300 个群：首屏 #contact-list > li 不超过 220（一块 200 行），底下有「继续下滑」，群聊段头写 304", firstScreen.n <= 220 && firstScreen.sentinel && firstScreen.groups === "304", firstScreen);
    t("  首屏 /api/avatar 请求不超过 40 个（头像滚到了才取）", hits <= 40, {hits});
    const more = await page.evaluate(async () => {
      const list = document.getElementById("contact-list");
      list.scrollTop = list.scrollHeight;
      for (let i = 0; i < 30 && document.querySelectorAll("#contact-list > li").length <= 210; i++) await new Promise((r) => requestAnimationFrame(r));
      return document.querySelectorAll("#contact-list > li").length;
    });
    t("  滚到底：接着画下一块", more > firstScreen.n && more <= firstScreen.n + 201, {more, first: firstScreen.n});
    const timing = await page.evaluate(async () => {
      const input = document.getElementById("contact-search"), t0 = performance.now();
      input.value = "ajie";
      input.dispatchEvent(new Event("input", {bubbles: true}));
      while (performance.now() - t0 < 2000) {
        await new Promise((r) => requestAnimationFrame(r));
        const rows = [...document.querySelectorAll("#contact-list a.ct-row")];
        if (rows.length && rows.every((a) => a.dataset.id === "wxid_a")) return {ms: Math.round(performance.now() - t0), rows: rows.length};
      }
      return {ms: Infinity};
    });
    t("  搜「ajie」：300ms 内出结果（只剩阿杰）", timing.ms <= 300, timing);
    // 段头在第一块（200 项）后面：展开「群聊」（304 个）之后，「公众号」的段头排在第 306 项。点它展开，重画后焦点还在它上面、它还在眼前，没跳走
    await go(page, "#contacts", "many");
    await listed();
    await page.click('#contact-list [data-section="group"]');
    await settle(page);
    await page.evaluate(async () => {
      const list = document.getElementById("contact-list");
      for (let i = 0; i < 60 && !list.querySelector('[data-section="official"]'); i++) {
        list.scrollTop = list.scrollHeight;
        await new Promise((r) => requestAnimationFrame(r));
      }
      list.querySelector('[data-section="official"]')?.scrollIntoView({block: "center"});
    });
    const before = await page.evaluate(() => document.getElementById("contact-list").scrollTop);
    await page.click('#contact-list [data-section="official"]');
    await settle(page);
    const deep = await page.evaluate(() => {
      const list = document.getElementById("contact-list"), head = list.querySelector('[data-section="official"]');
      const [l, h] = [list.getBoundingClientRect(), head?.getBoundingClientRect()];
      return {focus: document.activeElement?.dataset?.section ?? document.activeElement?.tagName, open: head?.getAttribute("aria-expanded"),
        inView: Boolean(h) && h.top >= l.top - 0.5 && h.bottom <= l.bottom + 0.5, scrollTop: Math.round(list.scrollTop),
        officials: list.querySelectorAll('a.ct-row[data-kind="official"]').length};
    });
    t("  第一块后面的段头（展开群聊后的「公众号」）：点它展开，焦点留在它上面、它还在列表看得见的地方、滚动位置不跳",
      deep.focus === "official" && deep.open === "true" && deep.inView && Math.abs(deep.scrollTop - before) <= 1 && deep.officials === 3, {before, ...deep});
    await page.evaluate((k) => localStorage.removeItem(k), OPEN);

    /* 窄窗口：列表和名片只显示一个，名片顶栏左边「返回」；宽窗口两边都在 */
    await go(page, "#contacts");
    await listed();
    const p0 = await panes();
    await page.click(rowSel("wxid_li4"));
    await landed("#contacts/wxid_li4");
    const p1 = {...await panes(), focus: await page.evaluate(() => document.activeElement?.id)};
    if (narrow) {
      t("窄窗口：一开始只见列表（data-pane=list），没有「返回」", p0.pane === "list" && p0.list > 0 && p0.card === 0 && p0.back === 0, p0);
      t("窄窗口：点一行只见名片（data-pane=card），顶栏左边「返回」，焦点在名字上", p1.pane === "card" && p1.list === 0 && p1.card > 0 && p1.back > 0 && p1.focus === "contact-name", p1);
      await shot(page, "contacts-narrow-card");
      await page.click("#contacts-back");
      await settle(page);
      const p2 = {...await panes(), focus: await page.evaluate(() => document.activeElement?.dataset?.id)};
      t("窄窗口：点「返回」回到列表，焦点回到刚才那一行", p2.pane === "list" && p2.list > 0 && p2.card === 0 && p2.focus === "wxid_li4", p2);
      await page.click(rowSel("wxid_li4"));
      await settle(page);
      t("窄窗口：再点同一行（地址没变）也进名片", (await panes()).pane === "card", await panes());
    } else {
      t("宽窗口：列表和名片并排，没有「返回」", p0.list > 0 && p0.card > 0 && p0.back === 0 && p1.list > 0 && p1.card > 0 && p1.back === 0, {p0, p1});
    }
  },
};

/* ---------- 测试页：假域名上的文件、假媒体 ---------- */
const TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".png": "image/png"};
// 和 weexporter_web.py 的 send() 一样的回应头：页面在测试页里违反 CSP，控制台会报错
const HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
  "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"};

const picture = (w, h, label) => `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">`
  + `<rect width="${w}" height="${h}" fill="#9fb8ad"/><text x="12" y="${h / 2}" font-size="${Math.round(h / 9)}" fill="#fff">${label} ${w}×${h}</text></svg>`;

// 半秒静音的 WAV（8 kHz、16 位、单声道），给语音条播放
const WAV = (() => {
  const n = 4000, buf = Buffer.alloc(44 + n * 2);
  buf.write("RIFF", 0); buf.writeUInt32LE(36 + n * 2, 4); buf.write("WAVEfmt ", 8); buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20); buf.writeUInt16LE(1, 22); buf.writeUInt32LE(8000, 24); buf.writeUInt32LE(16000, 28);
  buf.writeUInt16LE(2, 32); buf.writeUInt16LE(16, 34); buf.write("data", 36); buf.writeUInt32LE(n * 2, 40);
  return buf;
})();

// 一张纯色 PNG（8 位 RGB），给头像、链接缩略图
function png(w, h, [r, g, b]) {
  const chunk = (type, data) => {
    const body = Buffer.concat([Buffer.from(type), data]), len = Buffer.alloc(4), crc = Buffer.alloc(4);
    len.writeUInt32BE(data.length);
    crc.writeUInt32BE(zlib.crc32(body));
    return Buffer.concat([len, body, crc]);
  };
  const head = Buffer.alloc(13);
  head.writeUInt32BE(w, 0); head.writeUInt32BE(h, 4); head[8] = 8; head[9] = 2;
  const line = Buffer.concat([Buffer.from([0]), Buffer.from(Array.from({length: w}, () => [r, g, b]).flat())]);
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk("IHDR", head),
    chunk("IDAT", zlib.deflateSync(Buffer.concat(Array.from({length: h}, () => line)))), chunk("IEND", Buffer.alloc(0))]);
}

// /api/avatar?u=<微信号>（同 weexporter_web.py 的 avatar()）：这几个有头像；wxid_bad 的头像数据是坏的（不是图片，照样说 image/png）；
// 别的没有头像回 404（真控制台也这样，浏览器记 5 分钟，见 listen 的 expectedMiss）；没给 u 回 400
const AVATARS = {wxid_zhang3: [86, 140, 200], wxid_li4: [210, 140, 70], wxid_me: [90, 170, 110], "123@chatroom": [150, 110, 190]};
function avatar(q) {
  const u = q.get("u") ?? "";
  if (!u) return {status: 400, json: {error: "微信号不对。"}};
  if (u === "wxid_bad") return {status: 200, contentType: "image/png", body: Buffer.from("xxxx")};
  if (AVATARS[u]) return {status: 200, contentType: "image/png", body: png(64, 64, AVATARS[u])};
  return {status: 404, json: {error: "没有头像"}};
}

// /api/media?k=img|video|sticker|thumb|finder|voice|file|channels&p=…&v=thumb|full（同 weexporter_web.py 的 media()）。
// k=thumb 是链接卡片的缩略图（p 是网址的 base64url）：网址路径里有 /gone/ 的当作取不到（变体 thumb-404），回 404
function media(q) {
  const k = q.get("k"), full = q.get("v") === "full";
  if (k === "thumb") {
    return Buffer.from(q.get("p") ?? "", "base64url").toString().includes("/gone/") ? {status: 404, json: {error: "取不到"}}
      : {status: 200, contentType: "image/png", body: png(48, 48, [200, 90, 80])};
  }
  if (k === "voice") return {status: 200, contentType: "audio/wav", body: WAV};
  if (k === "file") return {status: 200, contentType: "application/octet-stream", body: "测试架的假文件\n",
    headers: {"Content-Disposition": "attachment; filename*=UTF-8''fake.bin"}};
  if (full && (k === "video" || k === "channels")) return {status: 204, body: ""};  // 不给真视频：播放框照常出来，放不了
  const size = {img: [360, 240], video: [320, 180], sticker: [120, 120], finder: [270, 360], channels: [270, 360]}[k];
  if (!size) return {status: 404, json: {error: "类型不对"}};
  return {status: 200, contentType: "image/svg+xml", body: picture(...size, k)};
}

// 页面一共要了几次 /api/avatar（联系人页几千个联系人时，头像只该取露出来的那些）：检查自己清零、自己读
let avatarHits = 0;
async function serve(route) {
  const url = new URL(route.request().url());
  if (url.origin !== ORIGIN) return route.abort("blockedbyclient");
  if (url.pathname === "/api/media") return route.fulfill(media(url.searchParams));
  if (url.pathname === "/api/avatar") {
    avatarHits++;
    return route.fulfill(avatar(url.searchParams));
  }
  // 别的接口都该走 fetch、被 mock.js 接走；走到这里的（表单提交、EventSource……）照真控制台回 404
  if (url.pathname.startsWith("/api/")) return route.fulfill({status: 404, json: {error: "页面不存在。"}});
  const file = path.join(WEB, url.pathname === "/" ? "index.html" : decodeURIComponent(url.pathname));
  if (!file.startsWith(WEB + path.sep) || !fs.statSync(file, {throwIfNoEntry: false})?.isFile()) {
    return route.fulfill({status: 404, json: {error: "页面不存在。"}});
  }
  route.fulfill({status: 200, headers: HEADERS, contentType: TYPES[path.extname(file)] || "application/octet-stream",
    body: fs.readFileSync(file)});
}

/* ---------- 跑 ---------- */
const results = [];
const errors = [];

// 本来就会 404 的：没有头像的人（真控制台也回 404，页面露出字母方块）、取不到的链接缩略图（换回链接图标）。
// 浏览器为它们在控制台记一条「Failed to load resource」，也不算
const expectedMiss = (url, status) => status === 404 && /^\/api\/(avatar\?|media\?k=thumb&)/.test(url.slice(ORIGIN.length));
function listen(page, name) {
  page.on("pageerror", (e) => errors.push(`${name} · 页面报错：${e.message}`));
  page.on("console", (m) => {
    if (m.type() === "error" && !(/status of 404/.test(m.text()) && expectedMiss(m.location().url ?? "", 404))) errors.push(`${name} · 控制台报错：${m.text()}`);
  });
  page.on("requestfailed", (r) => {
    // 换页、重新载入时没回来的请求被浏览器取消，不算
    if (r.failure()?.errorText !== "net::ERR_ABORTED") errors.push(`${name} · 请求失败：${r.url()}（${r.failure()?.errorText}）`);
  });
  page.on("response", (r) => { if (r.status() >= 400 && !expectedMiss(r.url(), r.status())) errors.push(`${name} · HTTP ${r.status()}：${r.url()}`); });
}

(async () => {
  const names = opts.only ? opts.only.split(",").map((s) => s.trim()).filter(Boolean) : Object.keys(PAGES);
  const unknown = names.filter((n) => !Object.hasOwn(PAGES, n));
  if (unknown.length) usage(`没有这些页：${unknown.join("、")}（有 ${Object.keys(PAGES).join("、")}）`);
  fs.mkdirSync(SHOTS, {recursive: true});

  const browser = await chromium.launch({channel: "chrome"});
  try {
    const context = await browser.newContext({viewport: {width, height}, colorScheme: opts.scheme, timezoneId: "Asia/Taipei",
      locale: "zh-CN", reducedMotion: "reduce"});
    await context.clock.setFixedTime(new Date(NOW));
    await context.addInitScript({path: path.join(__dirname, "mock.js")});
    await context.route("**/*", serve);
    for (const name of names) {
      const page = await context.newPage();
      page.setDefaultTimeout(5000);
      listen(page, name);
      const t = (label, ok, got) => {
        results.push(Boolean(ok));
        console.log(`${ok ? "PASS" : "FAIL"} ${name} · ${label}` + (ok ? "" : `  got: ${JSON.stringify(got)}`));
      };
      try {
        await PAGES[name](page, t);
      } catch (e) {
        t("检查出错", false, e.message.split("\n")[0]);
      }
      await page.close();
    }
  } finally {
    await browser.close();
  }

  for (const e of errors) console.log("ERROR " + e);
  console.log(`CHECKS: ${results.filter(Boolean).length}/${results.length}`);
  console.log(`ERRORS: ${errors.length ? errors.length : "none"}`);
  process.exitCode = results.includes(false) || errors.length ? 1 : 0;
})();
