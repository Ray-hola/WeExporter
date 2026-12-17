// 控制台页面检查（只用于开发，不进发行包）：playwright-core 驱动本机 Chrome 打开测试页，逐页看样子和行为。
//
// 用法：node tests/ui/check.cjs [--scheme light|dark] [--width 1280|390] [--only 页名,…]
// 输出：每项一行 PASS / FAIL，报错一条一行 ERROR；最后两行 CHECKS: 通过/总数、ERRORS: none（有报错写条数）。
// 有 FAIL 或报错退出码 1。截图存 tests/ui/shots/<scheme>-<width>/<名字>.png。
//
// 测试页不起 HTTP 服务（沙箱连不上本机回环）：假域名 http://harness.test/ 的请求用 context.route 从仓库 web/ 读文件，
// 回应头和真控制台一样（带同一条 CSP）；/api/* 由 mock.js 接（addInitScript 注入，改写 window.fetch），
// <img>、<audio> 这类不走 fetch 的 /api/media 在这里给假图、假语音。别的域名一律拦下、记成报错（控制台不该连外网）。
// 时钟冻结在台北 2026-12-16 10:00:00（Date 不走，定时器照走），时区 Asia/Taipei，colorScheme 照 --scheme。
//
// 加检查：写进 PAGES 里对应页的函数。每页是 async (page, t) => {}，在一个新标签页里跑；t(说明, 是否通过, 实际看到的) 记一条。
// 先 await go(page, "#地址") 载入；要换一份假数据就 go(page, "#地址", "变体名,…")（见 mock.js 的 VARIANTS）。
// 页面里的假数据、POST 记录：page.evaluate(() => window.__mock.db)、calls(page)。
const fs = require("fs");
const path = require("path");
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
const where = (page) => page.evaluate(() => ({
  hash: location.hash,
  current: [...document.querySelectorAll("#views > a")].filter((a) => a.getAttribute("aria-current") === "page").map((a) => a.id),
  shown: [...document.querySelectorAll("#console > [id$='-view']")].filter((v) => !v.hidden).map((v) => v.id),
}));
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

    /* 左侧栏：六个图标位 */
    const NAMES = ["记录", "联系人", "监控", "视频号", "目的地", "设置"];
    const IDS = ["records", "contacts", "monitor", "channels", "destinations", "settings"];
    const slots = await page.$$eval("#views > a", (links) => links.map((a) => ({
      id: a.id, title: a.title, label: a.getAttribute("aria-label"), href: a.getAttribute("href"), top: a.getBoundingClientRect().top,
      outline: a.querySelectorAll("svg .wx-svg-outline").length, solid: a.querySelectorAll("svg .wx-svg-solid").length,
      // 除了图标、角标、红点、读屏用的字，不该有别的可见内容
      extra: [...a.childNodes].filter((n) => (n.nodeType === 3 && n.textContent.trim()) || (n.nodeType === 1 && !n.matches("svg, .rail-badge, .rail-dot, .sr-only"))).length,
    })));
    t("左侧栏六个图标位，按顺序是 记录、联系人、监控、视频号、目的地、设置", JSON.stringify(slots.map((s) => s.id)) === JSON.stringify(IDS.map((n) => "nav-" + n)), slots.map((s) => s.id));
    t("每个图标位的 title 和 aria-label 就是名字", slots.every((s, i) => s.title === NAMES[i] && s.label === NAMES[i]), slots.map((s) => [s.title, s.label]));
    t("图标位从上到下排（视觉顺序和 DOM 顺序一致）", slots.every((s, i) => i === 0 || s.top > slots[i - 1].top), slots.map((s) => s.top));
    t("每个图标位只有图标，各有一对 wx-svg-outline / wx-svg-solid", slots.every((s) => s.extra === 0 && s.outline > 0 && s.solid > 0), slots.map((s) => [s.extra, s.outline, s.solid]));
    t("图标位链接指向各自的页（设置先指到 #settings）", JSON.stringify(slots.map((s) => s.href)) === JSON.stringify(["#records", "#contacts", "#monitor", "#channels", "#destinations", "#settings"]), slots.map((s) => s.href));

    // 选中显示实心、图标用强调色；没选中显示空心、不用强调色
    const look = await page.evaluate(() => {
      const read = (id) => {
        const a = document.getElementById(id);
        const [outline, solid] = [".wx-svg-outline", ".wx-svg-solid"].map((sel) => getComputedStyle(a.querySelector(sel)));
        return {color: getComputedStyle(a.querySelector("svg")).color, fill: solid.fill, outline: outline.display, solid: solid.display};
      };
      return {on: read("nav-records"), off: read("nav-contacts")};
    });
    t("选中项（记录）的图标颜色和实心填充都等于 --wx-accent，空心那份藏起来", look.on.color === accent && look.on.fill === accent && look.on.solid !== "none" && look.on.outline === "none", {accent, ...look.on});
    t("没选中的（联系人）显示空心、不用强调色", look.off.color !== accent && look.off.solid === "none" && look.off.outline !== "none", {accent, ...look.off});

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
    // [旧地址, 新地址, 落在哪一页, 最后是否就停在新地址]：#inbox/msg/… 进了记录页之后页面自己再把地址收成 #records
    const OLD = [
      ["#inbox", "#records", "records", true],
      [`#inbox/msg/${enc}`, `#records/msg/${enc}`, "records", false],
      ["#inbox/g1", "#monitor/g1", "monitor", true],
      ["#inbox/g1/settings", "#monitor/g1", "monitor", true],
      ["#history", "#contacts", "contacts", true],
      ["#settings/destinations", "#destinations", "destinations", true],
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
    t("页面里点旧地址：换成新地址，按返回回到上一页（旧地址没留在历史里）", there === "#monitor/g1" && back === "#records", {there, back});

    /* 目的地红点：任一目的地最近一次发送失败、发件流打不开，或发件流里有目的地暂停、有搁置的批次时亮（每一页都看得到） */
    const red = await resolve("backgroundColor", "var(--wx-red)");
    const dot = () => page.evaluate(() => {
      const el = document.getElementById("rail-dest-dot");
      return {hidden: el.hidden, shown: el.getBoundingClientRect().width > 0, bg: getComputedStyle(el).backgroundColor,
        outboxGets: window.__mock.gets.outbox ?? 0};
    });
    // 真的推送失败不写进目的地的 last（只有手动「测试」才写），只在发件流（/api/outbox）里：这里都停在记录页（不是目的地页），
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
      t(`目的地红点：目的地的 last 都好，但发件流里${what}，在记录页上红点也亮`, !d.hidden && d.shown && d.bg === red, {red, ...d});
    }
    // 不在目的地页时发件流读得慢：记录页上 15 秒内不再读第二次，满了才读；目的地页上 1.5 秒就读（outboxAt 靠 performance.now 算，往前拨它代替等）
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
    t("目的地红点：记录页上发件流 15 秒才读一次（读过 2 秒后重绘不读、满 15 秒读一次、再重绘不读）", first === 1 && soon === 1 && later === 2 && again === 2, {first, soon, later, again});
    await go(page, "#destinations", "dests-ok");
    await outboxRead();
    const here = (await dot()).outboxGets;
    t("目的地页上发件流还是 1.5 秒读一次（读过 2 秒后重绘又读）", (await jump(2000)) > here, {here});

    /* 记录上的未读角标：全部未读数 */
    await go(page);
    await rendered(page);
    const unread = await page.evaluate(() => ({want: window.__mock.db.messages.filter((m) => !m.read).length,
      shown: !document.getElementById("rail-unread").hidden, text: document.getElementById("rail-unread").textContent}));
    t("「记录」图标上的角标是全部未读数", unread.shown && unread.text === (unread.want > 99 ? "99+" : String(unread.want)), unread);
  },
  // 记录页：左边置顶「全部」+ 每个会话一行（按最新消息倒序），「全部组 ▾」筛选组、只看有未读，右键菜单；右边只读选中会话的消息；通知地址打开那一条
  async records(page, t) {
    const narrow = width < 760;
    const enc = encodeURIComponent;
    // 窗口在不在前台：document.hasFocus 读 window.__focus（没设就用真的），每次载入前按最后一次 setFocus() 设好。
    // 「看到即已读」那一节以前的检查都在不在前台下跑：消息露出满 1 秒就标已读，会让它们数的未读在检查中途变；那一节换成前台
    await page.addInitScript(() => {
      const real = document.hasFocus.bind(document);
      document.hasFocus = () => window.__focus ?? real();
    });
    const setFocus = (on) => page.addInitScript((on) => { window.__focus = on; }, on);
    await setFocus(false);
    // 列表现在的样子：每行的会话 id、名字、行尾未读数、是不是选中
    const rows = () => page.$$eval("#records-chats [data-chat]", (links) => links.map((a) => ({chat: a.dataset.chat,
      name: a.querySelector(".row-name")?.textContent, unread: a.querySelector(".wx-unread")?.textContent ?? "",
      current: a.getAttribute("aria-current") === "true"})));
    // 照假数据自己算：每个会话的最新时间、未读条数（选了组就只算这个组的），按最新倒序
    const want = (group = "", unreadOnly = false) => page.evaluate(([group, unreadOnly]) => {
      const by = new Map();
      for (const m of window.__mock.db.messages.filter((x) => !group || x.groups.includes(group))) {
        const c = by.get(m.chat.id) ?? {chat: m.chat.id, name: m.chat.name || m.chat.id, ts: 0, n: 0};
        c.ts = Math.max(c.ts, m.timestamp);
        c.n += m.read ? 0 : 1;
        by.set(m.chat.id, c);
      }
      return [...by.values()].filter((c) => !unreadOnly || c.n).sort((a, b) => b.ts - a.ts)
        .map((c) => ({chat: c.chat, name: c.name, unread: c.n > 99 ? "99+" : c.n ? String(c.n) : ""}));
    }, [group, unreadOnly]);
    const chatsOf = (list) => JSON.stringify(list.filter((r) => r.chat).map(({chat, name, unread}) => ({chat, name, unread})));
    const totalUnread = (group = "") => page.evaluate((g) => window.__mock.db.messages.filter((m) => !m.read && (!g || m.groups.includes(g))).length, group);
    // 浮层菜单：现在显示的各项；按名字点一项（点完等页面安静）
    const menu = () => page.$$eval(".wx-menu [role^=menuitem]", (items) => items.map((b) => b.textContent.trim()));
    const pick = async (role, name) => {
      await page.locator(".wx-menu").getByRole(role, {name, exact: true}).click();
      await settle(page);
    };
    const filter = async (name, role = "menuitemradio") => {
      await page.click("#chat-filter");
      await pick(role, name);
    };
    const lastCall = async (path) => {
      await page.waitForFunction((p) => window.__calls.at(-1)?.path === p, path, {timeout: 3000}).catch(() => {});
      await settle(page);
      return (await calls(page)).at(-1);
    };
    const row = (chat) => `#records-chats [data-chat="${chat}"]`;
    const panes = () => page.evaluate(() => ({pane: document.getElementById("records-view").dataset.pane,
      list: document.querySelector("#records-view > .wx-list-col").getBoundingClientRect().width,
      detail: document.getElementById("inbox-pane").getBoundingClientRect().width,
      back: document.getElementById("records-back").getBoundingClientRect().width}));

    await go(page, "#records");
    await rendered(page);
    await page.waitForFunction(() => document.querySelectorAll("#records-chats [data-chat]").length > 1, null, {timeout: 3000}).catch(() => {});
    let list = await rows();
    let exp = await want();
    t("列表第一行是「全部」，行尾是全部未读数", list[0]?.chat === "" && list[0]?.name === "全部" && list[0]?.unread === String(await totalUnread()), list[0]);
    t("其后每个会话一行，按最新消息时间倒序；名字空的会话显示会话 id；未读数和假数据一致（没有未读的不出数）", chatsOf(list) === JSON.stringify(exp),
      {got: list.slice(1), want: exp});
    const badge = await page.evaluate(() => ({onAvatar: document.querySelectorAll("#records-chats .wx-avatar-badge").length,
      capsules: document.querySelectorAll("#records-chats .wx-unread").length,
      atEnd: [...document.querySelectorAll("#records-chats .wx-unread")].every((u) => {
        const r = u.getBoundingClientRect(), a = u.closest("[data-chat]").getBoundingClientRect();
        return u.parentElement.matches(".wx-row-bottom") && a.right - r.right < 16;
      })}));
    t("未读数只在行尾（.wx-unread），头像上没有角标", badge.capsules > 0 && badge.onAvatar === 0 && badge.atEnd, badge);
    // 整页的 id 不重复（重了 byId 只拿到第一个，另一处的脚本就接到别人的元素上）
    const dupIds = await page.evaluate(() => {
      const seen = new Set(), dup = new Set();
      for (const node of document.querySelectorAll("[id]")) (seen.has(node.id) ? dup : seen).add(node.id);
      return [...dup];
    });
    t("整页没有重复的 id", dupIds.length === 0, dupIds);
    await shot(page, "records");

    if (narrow) {
      // 窄窗口：默认只见列表；点一行只见消息；浏览器返回、「返回」都回列表；从列表点「全部」行进「全部」的消息
      const first = await panes();
      t("窄窗口：默认只见列表，消息那边藏着", first.pane === "list" && first.list > 0 && first.detail === 0, first);
      await page.click(row("123@chatroom"));
      await settle(page);
      const opened = await panes();
      t("窄窗口：点一行只见消息，顶栏左边出「返回」", opened.pane === "detail" && opened.list === 0 && opened.detail > 0 && opened.back > 0, opened);
      await shot(page, "records-detail");
      await page.goBack();
      await settle(page);
      const popped = {...await panes(), hash: (await where(page)).hash};
      t("窄窗口：在会话里按浏览器返回，回到 #records、只见列表", popped.hash === "#records" && popped.pane === "list" && popped.list > 0 && popped.detail === 0, popped);
      await page.click(row("123@chatroom"));
      await settle(page);
      await page.click("#records-back");
      await settle(page);
      const back = await panes();
      t("窄窗口：点「返回」回到列表", back.pane === "list" && back.list > 0 && back.detail === 0, back);
      await page.click(row(""));
      await settle(page);
      const all = {...await panes(), hash: (await where(page)).hash, title: await page.locator("#inbox-title").textContent()};
      t("窄窗口：从列表点「全部」行（地址回到 #records）只见「全部」的消息", all.hash === "#records" && all.pane === "detail" && all.list === 0 && all.detail > 0
        && all.title === "全部", all);
      await page.click("#records-back");
      await settle(page);
    } else {
      const both = await panes();
      t("宽窗口：列表和消息并排，没有「返回」", both.list > 0 && both.detail > 0 && both.back === 0, both);
    }

    // 组筛选：只剩这个组的会话（未读数也只算这个组的）；所属组删了的会话只在「全部组」里
    await filter("随手记");
    list = await rows();
    exp = await want("g2");
    const label = await page.locator("#chat-filter").textContent();
    t("「全部组 ▾」选「随手记」：只剩这个组的会话，按钮上写组名，「全部」行是这个组的未读数",
      chatsOf(list) === JSON.stringify(exp) && label.includes("随手记") && list[0]?.chat === "" && list[0]?.unread === String(await totalUnread("g2")),
      {got: list, want: exp, label});
    const inGroups = [];
    for (const name of ["情报群", "随手记", "供应链"]) {
      await filter(name);
      inGroups.push(...(await rows()).map((r) => r.chat));
    }
    await filter("全部组");
    list = await rows();
    t("所属组删了的会话（王五）在「全部组」里有，在任何一个组下都没有", !inGroups.includes("wxid_wang5") && list.some((r) => r.chat === "wxid_wang5"), inGroups);
    t("回到「全部组」：会话又全了", chatsOf(list) === JSON.stringify(await want()), list);
    await filter("只看有未读的", "menuitemcheckbox");
    list = await rows();
    exp = await want("", true);
    t("「只看有未读的」：只剩有未读的会话（「全部」照样置顶）", list[0]?.chat === "" && chatsOf(list) === JSON.stringify(exp), {got: list, want: exp});
    await filter("只看有未读的", "menuitemcheckbox");
    t("再点一次「只看有未读的」：没有未读的会话回来了", chatsOf(await rows()) === JSON.stringify(await want()), await rows());

    // 点一行：地址、选中（绿底）、右边只有这个会话的消息
    if (!narrow) {
      const accent = await page.evaluate(() => {
        const probe = document.createElement("i");
        probe.style.color = "var(--wx-accent)";
        document.body.append(probe);
        const got = getComputedStyle(probe).color;
        probe.remove();
        return got;
      });
      await page.click(row("123@chatroom"));
      await settle(page);
      const picked = await page.evaluate((sel) => ({hash: location.hash, current: document.querySelector(sel).getAttribute("aria-current"),
        bg: getComputedStyle(document.querySelector(sel)).backgroundColor, others: document.querySelectorAll('#records-chats [aria-current="true"]').length,
        ids: [...document.querySelectorAll("#inbox-list li.msg")].flatMap((li) => li.dataset.ids.split(" ")).sort(),
        title: document.getElementById("inbox-title").textContent}), row("123@chatroom"));
      const ids = await page.evaluate(() => window.__mock.db.messages.filter((m) => m.chat.id === "123@chatroom").map((m) => m.id).sort());
      t("点一行：地址变成 #records/<会话 id>，只有这一行选中", picked.hash === "#records/" + enc("123@chatroom") && picked.current === "true" && picked.others === 1, picked);
      t("选中行整行绿底（计算样式等于 --wx-accent）", picked.bg === accent, {accent, bg: picked.bg});
      t("右边只有这个会话的消息（全部 6 条），顶栏是会话名", JSON.stringify(picked.ids) === JSON.stringify(ids) && picked.title === "产品群·汽车AI", {got: picked.ids, want: ids, title: picked.title});
      await shot(page, "records-chat");
    }

    // 右键菜单：会话行四项（所属组删了的没有「在监控里打开」），「全部」行一项；Esc、点外面关
    await page.click(row("filehelper"), {button: "right"});
    t("右键会话：标为未读、标为已读、在监控里打开、在联系人里查看", JSON.stringify(await menu()) === JSON.stringify(["标为未读", "标为已读", "在监控里打开", "在联系人里查看"]), await menu());
    await shot(page, "records-menu");
    await page.keyboard.press("Escape");
    t("按 Esc 菜单关掉", (await menu()).length === 0, await menu());
    // 键盘：打开时焦点在第一项，↑↓ Home End 换项（到头绕回）；Esc 关掉、焦点回到右键的那一行
    const focused = () => page.evaluate(() => (document.activeElement?.closest(".wx-menu") ? document.activeElement.textContent
      : document.activeElement?.dataset?.chat ?? document.activeElement?.tagName));
    await page.click(row("filehelper"), {button: "right"});
    const walk = [await focused()];
    for (const key of ["ArrowDown", "End", "ArrowDown", "ArrowUp", "Home"]) {
      await page.keyboard.press(key);
      walk.push(await focused());
    }
    t("菜单键盘：打开时在第一项；↓ 下一项、End 最后一项、最后一项再 ↓ 绕回第一项、第一项 ↑ 绕到最后一项、Home 第一项",
      JSON.stringify(walk) === JSON.stringify(["标为未读", "标为已读", "在联系人里查看", "标为未读", "在联系人里查看", "标为未读"]), walk);
    await page.keyboard.press("Escape");
    const escaped = {open: (await menu()).length, focus: await focused()};
    t("菜单键盘：Esc 关掉菜单，焦点回到右键的那一行", escaped.open === 0 && escaped.focus === "filehelper", escaped);
    await page.click(row("filehelper"), {button: "right"});
    await pick("menuitem", "标为未读");
    let call = await lastCall("/api/inbox-unread");
    t("「标为未读」发 inbox-unread，ids 是这个会话最新一条", call?.path === "/api/inbox-unread" && JSON.stringify(call.body) === JSON.stringify({ids: ["filehelper:12"]}), call);
    t("标为未读之后这一行行尾出 1", (await rows()).find((r) => r.chat === "filehelper")?.unread === "1", await rows());
    await page.click(row("filehelper"), {button: "right"});
    await pick("menuitem", "标为已读");
    call = await lastCall("/api/inbox-read");
    t("「标为已读」发 inbox-read {chat}", call?.path === "/api/inbox-read" && JSON.stringify(call.body) === JSON.stringify({chat: "filehelper"}), call);
    t("标为已读之后这一行没有未读数", (await rows()).find((r) => r.chat === "filehelper")?.unread === "", await rows());
    await page.click(row("wxid_wang5"), {button: "right"});
    t("所属组删了的会话：右键没有「在监控里打开」", JSON.stringify(await menu()) === JSON.stringify(["标为未读", "标为已读", "在联系人里查看"]), await menu());
    await page.mouse.click(5, 5);
    t("点菜单外面，菜单关掉", (await menu()).length === 0, await menu());
    await page.click(row("456@chatroom"), {button: "right"});
    await pick("menuitem", "在监控里打开");
    t("「在监控里打开」去 #monitor/<所属第一个组>", (await where(page)).hash === "#monitor/g2", await where(page));
    await go(page, "#records");
    await page.click(row("456@chatroom"), {button: "right"});
    await pick("menuitem", "在联系人里查看");
    t("「在联系人里查看」去 #contacts?chat=<会话 id>", (await where(page)).hash === "#contacts?chat=" + enc("456@chatroom"), await where(page));
    // 筛着组时，右键「全部」→「全部标为已读」只标这个组的（和顶栏一样）
    await go(page, "#records");
    await filter("随手记");
    await page.click(row(""), {button: "right"});
    await pick("menuitem", "全部标为已读");
    call = await lastCall("/api/inbox-read");
    list = await rows();
    const others = await page.evaluate(() => window.__mock.db.messages.filter((m) => !m.read && !m.groups.includes("g2")).length);
    t("筛着「随手记」：右键「全部」→「全部标为已读」发 inbox-read {group: \"g2\"}，只清这个组，别的组的未读还在",
      JSON.stringify(call?.body) === JSON.stringify({group: "g2"}) && list.every((r) => r.unread === "") && others > 0, {call, list, others});
    await go(page, "#records");
    await page.click(row(""), {button: "right"});
    t("右键「全部」：只有「全部标为已读」", JSON.stringify(await menu()) === JSON.stringify(["全部标为已读"]), await menu());
    await pick("menuitem", "全部标为已读");
    call = await lastCall("/api/inbox-read");
    list = await rows();
    t("「全部标为已读」发 inbox-read {group: \"all\"}，列表上没有未读数了", JSON.stringify(call?.body) === JSON.stringify({group: "all"}) && list.every((r) => r.unread === ""), {call, list});

    // 搜索框：按名字筛会话（「全部」不含这几个字也藏起来）
    await go(page, "#records");
    await page.fill("#records-search", "算力");
    await settle(page);
    const searched = (await rows()).map((r) => r.chat);
    await page.fill("#records-search", "");
    await settle(page);
    t("搜索框输「算力」：只剩「算力观察」；清空后会话都回来", JSON.stringify(searched) === JSON.stringify(["789@chatroom"]) && chatsOf(await rows()) === JSON.stringify(await want()), searched);

    // 看着产品群时选一个不含它的组：回「全部」（地址 #records，不多一条历史）
    await hop(page, "#records/" + enc("123@chatroom"));
    if (narrow) {
      await page.click("#records-back");
      await settle(page);
    }
    const depth = await page.evaluate(() => history.length);
    await filter("随手记");
    await page.waitForFunction(() => location.hash === "#records", null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const moved = await page.evaluate(() => ({hash: location.hash, title: document.getElementById("inbox-title").textContent, depth: history.length}));
    t("看着产品群时选「随手记」（不含它）：回「全部」，地址 #records，不多一条历史", moved.hash === "#records" && moved.title === "全部" && moved.depth === depth, {...moved, before: depth});
    // 筛着组时打开通知地址：组筛选回到「全部组」
    await hop(page, "#records/msg/" + enc("123@chatroom:1031"));
    const reset = await page.evaluate(() => ({label: document.getElementById("chat-filter").textContent.trim(), hash: location.hash}));
    t("筛着「随手记」时打开 #records/msg/<id>：筛选回到「全部组」", reset.label === "全部组" && reset.hash === "#records/" + enc("123@chatroom"), reset);

    // 「只看有未读的」开着时打开一个有未读的会话、把它标成已读：这一行还在、还选中（看到即已读之后打开的会话不能一秒后就从列表里消失）
    await go(page, "#records");
    await filter("只看有未读的", "menuitemcheckbox");
    await page.click(row("456@chatroom"));
    await settle(page);
    if (narrow) {
      await page.click("#records-back");
      await settle(page);
    }
    await page.click(row("456@chatroom"), {button: "right"});
    await pick("menuitem", "标为已读");
    await lastCall("/api/inbox-read");
    const kept = await rows();
    const keptRow = kept.find((r) => r.chat === "456@chatroom");
    t("「只看有未读的」开着：打开的会话标成已读后这一行还在、还选中（别的没有未读的会话照样不列）",
      Boolean(keptRow?.current) && keptRow.unread === "" && !kept.some((r) => r.chat === "filehelper"), kept);

    // 长名字单行省略；超过 99 写 99+
    await go(page, "#records", "long-chat-name,flood");
    await page.waitForFunction(() => document.querySelectorAll("#records-chats [data-chat]").length > 1, null, {timeout: 3000}).catch(() => {});
    const long = await page.evaluate((sel) => {
      const n = document.querySelector(sel + " .row-name");
      const cs = getComputedStyle(n);
      return {nowrap: cs.whiteSpace, ellipsis: cs.textOverflow, cut: n.scrollWidth > n.clientWidth, h: n.getBoundingClientRect().height, lh: parseFloat(cs.lineHeight)};
    }, row("123@chatroom"));
    t("长名字单行，放不下用省略号", long.nowrap === "nowrap" && long.ellipsis === "ellipsis" && long.cut && long.h < long.lh * 1.5, long);
    list = await rows();
    t("未读超过 99 写 99+（「全部」行和那个会话）", list[0]?.unread === "99+" && list.find((r) => r.chat === "filehelper")?.unread === "99+", list.slice(0, 3));

    // 预览：群里别人发的写「发送人：」，一对一和自己发的不写，链接写「[链接] 标题」；时间：今天写时分、昨天写「昨天」、更早写「月/日」
    await go(page, "#records", "row-variety");
    await page.waitForFunction(() => document.querySelectorAll("#records-chats [data-chat]").length > 1, null, {timeout: 3000}).catch(() => {});
    const look = await page.$$eval("#records-chats [data-chat]", (links) => Object.fromEntries(links.map((a) => [a.dataset.chat,
      {sub: a.querySelector(".row-sub")?.textContent, time: a.querySelector(".wx-row-time")?.textContent ?? ""}])));
    t("预览：群里别人发的写「发送人：内容」（算力观察）", look["789@chatroom"]?.sub === "钱八：[视频号] 智驾观察：端到端方案三分钟讲清楚（3:05）", look["789@chatroom"]);
    t("预览：一对一不写发送人（李四）", look.wxid_li4?.sub === "[文件] Q3 财报.pdf（1.5 MB）", look.wxid_li4);
    t("预览：最新一条是链接的写「[链接] 标题」（产品群：赵六：[链接] …），群里自己发的不写发送人（名字空的群）",
      look["123@chatroom"]?.sub === "赵六：[链接] 地平线 2026 Q3 财报解读：J6 系列出货创新高" && look["456@chatroom"]?.sub === "收到",
      {link: look["123@chatroom"], mine: look["456@chatroom"]});
    t("时间：今天写时分（算力观察 09:40）、昨天写「昨天」（文件传输助手）、更早写「月/日」（王五 12/14）",
      look["789@chatroom"]?.time === "09:40" && look.filehelper?.time === "昨天" && look.wxid_wang5?.time === "12/14", look);

    // 顶栏出错提示：最新的错误属于打开的会话时写原因，换到别的会话不写
    await go(page, "#records/" + enc("123@chatroom"), "chat-error");
    await rendered(page);
    const alertOn = await page.evaluate(() => ({hidden: document.getElementById("inbox-alert").hidden, text: document.getElementById("inbox-alert").textContent}));
    await hop(page, "#records/" + enc("789@chatroom"));
    const alertOff = await page.evaluate(() => document.getElementById("inbox-alert").hidden);
    t("出错提示：最新的错误是产品群的，打开产品群时顶栏写原因；换到算力观察不写",
      !alertOn.hidden && alertOn.text.includes("连接失败：对方没有回应") && alertOff, {alertOn, alertOff});

    // 通知地址：#inbox/msg/<更早那条> 打开它所在的会话、往前读到它、滚到眼前并高亮
    const old = "789@chatroom:300";
    await go(page, "#inbox/msg/" + enc(old));
    await page.waitForFunction((id) => [...document.querySelectorAll("#inbox-list li.focus")].some((li) => li.dataset.ids.split(" ").includes(id)), old, {timeout: 3000}).catch(() => {});
    await settle(page);
    const found = await page.evaluate((id) => {
      const li = [...document.querySelectorAll("#inbox-list li.msg")].find((x) => x.dataset.ids.split(" ").includes(id));
      const box = document.getElementById("inbox-scroll").getBoundingClientRect(), r = li?.getBoundingClientRect();
      return {hash: location.hash, focus: li?.classList.contains("focus") ?? false, inView: Boolean(r && r.height && r.top >= box.top && r.bottom <= box.bottom),
        current: document.querySelector('#records-chats [aria-current="true"]')?.dataset.chat, pages: window.__mock.gets.inbox,
        chats: [...new Set([...document.querySelectorAll("#inbox-list li.msg")].flatMap((x) => x.dataset.ids.split(" ").map((i) => i.slice(0, i.lastIndexOf(":")))))]};
    }, old);
    t("#inbox/msg/<更早那条> → 打开它所在的会话（地址 #records/<会话 id>、那一行选中），右边只有这个会话的消息",
      found.hash === "#records/" + enc("789@chatroom") && found.current === "789@chatroom" && found.chats.join() === "789@chatroom", found);
    t("往前读到它（多读了一页），滚到眼前并高亮", found.pages >= 2 && found.focus && found.inView, found);
    await shot(page, "records-focus");
    // 第一页之外、上面还有好几块的那条（算力观察昨天的第 50 条）：往上拼一页读到它，滚到视口中间、高亮
    const mid = "789@chatroom:410";
    await go(page, "#records/msg/" + enc(mid));
    await page.waitForFunction((id) => [...document.querySelectorAll("#inbox-list li.focus")].some((li) => li.dataset.ids.split(" ").includes(id)), mid, {timeout: 3000}).catch(() => {});
    await settle(page);
    const centered = await page.evaluate((id) => {
      const lis = [...document.querySelectorAll("#inbox-list li.msg")];
      const li = lis.find((x) => x.dataset.ids.split(" ").includes(id));
      const box = document.getElementById("inbox-scroll"), r = box.getBoundingClientRect(), b = li?.getBoundingClientRect();
      return {focus: li?.classList.contains("focus") ?? false, above: lis.indexOf(li), older: window.__mock.queries.inbox.filter((q) => "before" in q).length,
        off: b ? Math.round((b.top + b.height / 2) - (r.top + box.clientHeight / 2)) : null};
    }, mid);
    t("#records/msg/<第一页之外的那条> → 往前读一页（带 before）拼在上面，它滚到视口中间（误差 ≤ 2px）、高亮",
      centered.older >= 1 && centered.focus && centered.above >= 5 && Math.abs(centered.off) <= 2, centered);
    await go(page, "#inbox/msg/" + enc("123@chatroom:9999"));
    await page.waitForFunction(() => !document.getElementById("toast").hidden, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    const gone = await page.evaluate(() => ({hash: location.hash, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent,
      current: document.querySelector('#records-chats [aria-current="true"]')?.dataset.chat, title: document.getElementById("inbox-title").textContent}));
    t("#inbox/msg/<不存在的 id> → 提示「这条消息已经清理了」，停在「全部」", gone.toast === "这条消息已经清理了" && gone.hash === "#records" && gone.current === "" && gone.title === "全部", gone);

    // 通知点进来、还在往前找（往前那一页慢 600 毫秒）的时候走开去监控页：不跳回记录、不标已读、不说「清理了」
    for (const [id, what] of [["789@chatroom:300", "找得到的"], ["789@chatroom:1", "找不到的"]]) {
      await page.goto("about:blank");
      await page.goto(`${ORIGIN}/?state=slow-older#inbox/msg/${enc(id)}`);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      await page.evaluate(() => { location.hash = "#monitor"; });
      await page.waitForFunction(() => window.__mock.gets.inbox >= 2, null, {timeout: 3000}).catch(() => {});
      await settle(page);
      const stay = await page.evaluate((x) => ({hash: location.hash, toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent,
        read: window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes(x)), older: window.__mock.gets.inbox}), id);
      const at = await where(page);
      t(`往前找${what}那条时走开去监控页：地址留在监控，没有标已读、没有「清理了」的提示`,
        stay.hash.startsWith("#monitor") && at.shown.join() === "monitor-view" && !stay.read && stay.toast !== "这条消息已经清理了" && stay.older >= 2, {...stay, shown: at.shown});
    }

    /* ---------- 右边的消息流：时间条、名字行、左右气泡、各类型的样子、悬停工具条和右键、星标和红感叹号 ---------- */
    // 打开一个流、等消息画出来；「全部」在窄窗口里要从列表点「全部」行才看得到
    const stream = async (hash = "#records", variant = "") => {
      await go(page, hash, variant);
      await rendered(page);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      if (narrow && hash === "#records") {
        await page.click(row(""));
        await settle(page);
      }
    };
    // 流里现在的样子，按显示的先后：时间条写了什么；每块的 id、左右、名字行、有没有星和红感叹号
    const flow = () => page.$$eval("#inbox-list > li", (lis) => lis.map((li) => (li.classList.contains("wx-stamp") ? {stamp: li.textContent}
      : {ids: li.dataset.ids, side: li.dataset.side, name: li.querySelector(".wx-msg-name")?.textContent ?? null,
        star: Boolean(li.querySelector(".wx-starred")), failed: Boolean(li.querySelector(".wx-failed"))})));
    const block = (id) => `#inbox-list li.msg[data-ids~="${id}"]`;
    const mocked = await page.evaluate(() => Object.fromEntries(window.__mock.db.messages.map((m) => [m.id,
      {ts: m.timestamp, chat: m.chat.name || m.chat.id, sender: m.sender.name}])));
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
    await shot(page, "records-stream");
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
    // 记录里没有图片尺寸：缩略图先占好固定高度，晚到只变宽，往上翻历史时不把眼前挤走（图片 360×240、视频 320×180 原来按比例是 147、124 高）
    const thumbs = await page.$$eval("#inbox-list .media-thumb img", (imgs) => imgs.map((i) => ({card: Boolean(i.closest(".channels-card")),
      h: Math.round(i.getBoundingClientRect().height), w: Math.round(i.getBoundingClientRect().width)})));
    t("缩略图占好固定高度：图片、视频 160px 高（宽不超过 220px），视频号封面 90px 高", thumbs.length >= 3
      && thumbs.every((x) => x.h === (x.card ? 90 : 160) && x.w <= 220), thumbs);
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
      const c = document.querySelector('#inbox-list .part[data-type="link"] .wx-link-card');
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
      return {id: b.ids, got: b.name, want: m.sender === "我" || m.sender === m.chat ? m.chat : `${m.chat} · ${m.sender}`};
    });
    t("「全部」里每块上方写「会话名 · 发送人」（一对一名字只写一次），自己发的只写会话名", named.some((x) => mocked[x.id].sender === "我")
      && named.every((x) => x.got === x.want), named.filter((x) => x.got !== x.want));
    t("自己发的在右边（data-side=out），别人发的在左边", seen.filter((x) => x.ids).every((b) => b.side === (mocked[b.ids.split(" ")[0]].sender === "我" ? "out" : "in")),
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
    await shot(page, "records-stream-hover");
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
    await shot(page, "records-send-failed");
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
    await page.click('label:has(> input[name="records-view"][value="starred"])');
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

    // 单个会话：名字行只写发送人，时间条 3 条；自己发的绿气泡在右边
    await stream("#records/" + enc("123@chatroom"));
    await shot(page, "records-stream-chat");
    seen = await flow();
    const solo = seen.filter((x) => x.ids).map((b) => ({id: b.ids, got: b.name, want: mocked[b.ids].sender === "我" ? null : mocked[b.ids].sender}));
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
    // 顶栏：会话名 + 小字「组 · 目的地」，「全部 / 收藏」两档，「全部标为已读」是图标按钮
    const head = await page.evaluate(() => {
      const title = document.getElementById("inbox-title"), read = document.getElementById("records-read-all"), sub = document.getElementById("records-sub");
      return {radios: [...document.querySelectorAll("#records-view input[type=radio]")].map((r) => `${r.name}:${r.value}`), old: Boolean(document.getElementById("inbox-read-all")),
        read: read && {label: read.getAttribute("aria-label"), text: read.textContent.trim(), icon: Boolean(read.querySelector("svg"))},
        title: title.textContent, cut: title.scrollWidth > title.clientWidth, sub: sub?.textContent ?? null, subShown: Boolean(sub?.checkVisibility())};
    });
    t("顶栏只有「全部」「收藏」两档（name=records-view）；「全部标为已读」是图标按钮 #records-read-all（没有字，aria-label 写明）",
      JSON.stringify(head.radios) === JSON.stringify(["records-view:all", "records-view:starred"]) && !head.old && head.read?.label === "全部标为已读" && head.read.text === "" && head.read.icon, head);
    t("顶栏会话名写全了（没被挤成省略号）", head.title === "产品群·汽车AI" && !head.cut, head);
    if (!narrow) t("顶栏会话名后面小字写所属组和目的地（情报群 · 我的机器人、研究库）", head.sub === "情报群 · 我的机器人、研究库" && head.subShown, head);
    await page.click("#records-read-all");
    call = await lastCall("/api/inbox-read");
    t("点「全部标为已读」图标：发 inbox-read {chat}", JSON.stringify(call?.body) === JSON.stringify({chat: "123@chatroom"}), call);

    // 「看上下文」：去联系人页看这个会话、定位到这一条（at 是它的时间）；那边顶上「返回记录」回记录页
    const context = async () => {
      await page.waitForFunction(() => location.hash.startsWith("#contacts") && document.querySelectorAll("#history-list .wx-msg.focus").length > 0, null, {timeout: 3000}).catch(() => {});
      await settle(page);
      return page.evaluate(() => ({hash: location.hash, shown: [...document.querySelectorAll("#console > [id$='-view']")].filter((v) => !v.hidden).map((v) => v.id),
        title: document.getElementById("history-title").textContent, focus: document.querySelector("#history-list .wx-msg.focus")?.textContent ?? ""}));
    };
    await page.click(block("123@chatroom:1025") + " .wx-msg-name", {button: "right"});
    await pick("menuitem", "看上下文");
    let ctx = await context();
    t("右键「看上下文」：去 #contacts?chat=<会话 id>&at=<这条的时间>，联系人页打开产品群、高亮这一条（图片）",
      ctx.hash === `#contacts?chat=${enc("123@chatroom")}&at=${mocked["123@chatroom:1025"].ts}` && ctx.shown.join() === "contacts-view"
      && ctx.title === "产品群·汽车AI" && ctx.focus.includes("[图片]"), ctx);
    await page.click("#history-back");
    await settle(page);
    const home = await where(page);
    t("从「看上下文」点「返回记录」回到记录页、刚才看的那个会话（#records/<会话 id>）",
      home.hash === "#records/" + enc("123@chatroom") && home.shown.join() === "records-view" && home.current.join() === "nav-records", home);
    await stream("#records/" + enc("123@chatroom"));
    await page.hover(block("123@chatroom:1019"));
    await page.click(block("123@chatroom:1019") + ' .wx-msg-tools [aria-label="看上下文"]');
    ctx = await context();
    t("工具条「看上下文」：同样去联系人页、定位到这一条（引用回复）",
      ctx.hash === `#contacts?chat=${enc("123@chatroom")}&at=${mocked["123@chatroom:1019"].ts}` && ctx.focus.includes("这个数字靠谱吗"), ctx);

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
    await shot(page, "records-new-pill");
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
    const swapRow = await page.evaluate(() => document.querySelector('#records-chats [data-chat="123@chatroom"] .row-sub')?.textContent ?? "");
    t("两条标成已读、又来了两条（未读总数没变）：新消息 2 次轮询内进消息流，左栏会话行的预览也换成新的（不等 10 秒一次的兜底刷新）",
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
    await stream("#records", "interleaved");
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
    await stream("#records", "group-top");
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
    await stream("#records/" + enc("789@chatroom"), "straddle");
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
    await stream("#records/" + enc("789@chatroom"), "slow-refresh");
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
    await stream("#records/" + enc("789@chatroom"));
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
    await stream("#records/" + enc("123@chatroom"), "titleless-link");
    const untitled = await page.evaluate(() => ["123@chatroom:1040", "123@chatroom:1041"].map((id) => {
      const li = document.querySelector(`#inbox-list li.msg[data-ids~="${id}"]`);
      const c = li?.querySelector(".wx-link-card");
      return c ? {title: c.querySelector(".card-title")?.textContent, source: c.querySelector(".card-source")?.textContent, text: li.querySelector(".wx-parts").innerText} : null;
    }));
    t("没有标题的链接：照样是卡片，标题写来源名（汽车之心），没有来源写「链接」，看不到网址（没有 http）",
      untitled[0]?.title === "链接" && untitled[0].source === "网页链接" && untitled[1]?.title === "汽车之心" && untitled.every((c) => c && !/http/i.test(c.text)), untitled);

    // 重发成功（研究库这回好了）：对话框顶上的失败原因收起来；拿回结果后那块的红感叹号也没了
    await stream("#records", "dests-ok");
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
    // 从监控页进一个会话（记录页还没开着，所以数 1 秒是从进会话才开始的）；返回进之前的时刻
    const enter = async (hash, variant = "") => {
      await go(page, "#monitor", variant);
      await rendered(page);
      const from = await nowMs();
      await hop(page, hash);
      await page.waitForFunction(() => document.querySelectorAll("#inbox-list li.msg").length > 0, null, {timeout: 3000}).catch(() => {});
      return from;
    };
    const chat123 = "#records/" + enc("123@chatroom");
    const UNREAD123 = ["1031", "1030", "1025", "1024"].map((n) => "123@chatroom:" + n);   // 假数据里产品群没读的四条

    // 1. 打开有未读的会话：露出的未读，满 1 秒（再攒 300ms）后一条 inbox-read，只带露着的；列表这一行的未读数、角标跟着落下来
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
    list = await rows();
    t("标完之后：会话列表这一行的未读数变成剩下的，别的会话没动", chatsOf(list) === JSON.stringify(await want()) && (list.find((r) => r.chat === "123@chatroom")?.unread ?? "") === (left ? String(left) : ""),
      {list, left});
    const badgeLeft = await page.waitForFunction(() => {
      const n = window.__mock.db.messages.filter((m) => !m.read).length, b = document.getElementById("rail-unread");
      return n === 0 ? b.hidden : b.textContent === (n > 99 ? "99+" : String(n));
    }, null, {timeout: 6000}).then(() => true, () => false);
    t("「记录」图标上的角标跟着减少", badgeLeft, await page.evaluate(() => document.getElementById("rail-unread").textContent));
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
    await go(page, "#monitor");
    await rendered(page);
    await page.evaluate(async ([a, b]) => {
      const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
      location.hash = a;
      for (let n = 0; n < 300 && !document.querySelector("#inbox-list li.msg"); n++) await frame();
      for (let n = 0; n < 3; n++) await frame();   // 露出了几帧，离 1 秒远得很
      location.hash = b;
    }, [chat123, "#records/" + enc("789@chatroom")]);
    await waitSeen(1);
    const w5 = await nowMs();
    await waited(w5, 1800);
    const sent5 = (await seenCalls()).flat();
    t("产品群只看了几帧就换到算力观察：只标算力观察的未读，产品群的一条都没标", sent5.length > 0 && sent5.every((id) => id.startsWith("789@chatroom:")), sent5);

    // 6. 快速滚过去（每一块在眼前不到 1 秒）不标，只标最后停下来露着的。打开停在最底，一路滚到顶：顶上那时往前读一页拼在上面（眼前不动），
    // 拼进来的那页在视口上面，一条都不标
    await go(page, "#monitor", "flood");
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
    }, "#records/filehelper");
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
    await page.waitForFunction(() => document.querySelector('#records-chats [data-chat="123@chatroom"]'), null, {timeout: 4000}).catch(() => {});   // 会话列表下一次轮询才读
    await settle(page);
    const bad = await page.evaluate(() => ({toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent, tone: document.getElementById("toast").dataset.tone,
      unread: document.querySelectorAll('#inbox-list li.msg[data-unread="true"]').length, row: document.querySelector('#records-chats [data-chat="123@chatroom"] .wx-unread')?.textContent ?? "",
      sent: window.__calls.filter((c) => c.path === "/api/inbox-read" && c.body?.ids).length,
      chats: [...document.querySelectorAll("#records-chats [data-chat]")].map((a) => `${a.dataset.chat}:${a.querySelector(".wx-unread")?.textContent ?? ""}`)}));
    t("标已读失败（500）：弹出错误提示，块还是未读、列表上的未读数没变", bad.toast === "服务出了点意外，请重试。" && bad.tone === "error" && bad.unread === 4 && bad.row === "4" && bad.sent === 1, bad);
    await page.evaluate(() => { window.__mock.db.readFails = false; });
    const healed = await page.waitForFunction(() => window.__mock.db.messages.filter((m) => m.chat.id === "123@chatroom" && !m.read).length < 4, null, {timeout: 8000}).then(() => true, () => false);
    await settle(page);
    const retries = await seenCalls();
    t("服务恢复后，下一次轮询让它们重新数：同样的 ids 再发，这回标成了，列表上的数跟着落", healed && retries.length >= 2 && retries.every((ids) => same(ids, retries[0]))
      && chatsOf(await rows()) === JSON.stringify(await want()), {healed, retries});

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

    // 9. 右键会话「标为未读」：要等换一下会话再回来才会又被看到，不是它还露在眼前就马上标回去（宽窗口里列表和消息同时在眼前才遇得到）。
    // 用文件传输助手：它最新一条本来就是已读，这一轮里没报过，tracker 不会因为「报过了」而放过它
    if (!narrow) {
      await enter("#records/filehelper");
      await page.click(row("filehelper"), {button: "right"});
      await pick("menuitem", "标为未读");
      await lastCall("/api/inbox-unread");
      const w9 = await nowMs();
      await waited(w9, 1800);
      const held = {row: (await rows()).find((r) => r.chat === "filehelper")?.unread, block: await page.evaluate(() => document.querySelector('#inbox-list li.msg[data-ids~="filehelper:12"]')?.dataset.unread), sent: await seenCalls()};
      t("看着文件传输助手、右键它「标为未读」：行尾出 1，1.8 秒后还在（没被还露着的那块标回已读）", held.row === "1" && held.block === "true" && held.sent.length === 0, held);
      await page.click(row(""));
      await settle(page);
      await page.click(row("filehelper"));
      await page.waitForFunction(() => window.__calls.some((c) => c.path === "/api/inbox-read" && c.body?.ids?.includes("filehelper:12")), null, {timeout: 6000}).catch(() => {});
      await settle(page);
      t("换一下会话再回到文件传输助手：露着的又会标已读，这一行的 1 没了", (await rows()).find((r) => r.chat === "filehelper")?.unread === "" && (await seenCalls()).flat().includes("filehelper:12"), {rows: await rows(), calls: await seenCalls()});
    }

    // 10. 「只看有未读的」开着：打开有未读的会话，看到即已读标完之后这一行还在、还选中（别的没有未读的会话照样不列）
    await go(page, "#records");
    await filter("只看有未读的", "menuitemcheckbox");
    await page.click(row("456@chatroom"));
    await waitSeen(1);
    await settle(page);
    const kept2 = await rows();
    t("「只看有未读的」开着：打开名字空的群，看到即已读标完（这一行的未读数没了）后这一行还在、还选中",
      Boolean(kept2.find((r) => r.chat === "456@chatroom")?.current) && kept2.find((r) => r.chat === "456@chatroom")?.unread === "" && !kept2.some((r) => r.chat === "filehelper"), kept2);

    // 11. 从别的页回到记录：进来就读一次会话列表，不等下一次轮询（轮询要隔 2 秒、还得等到记录页显示出来才读；以前这一两秒里左栏只有「全部」一行，回来看到的数也是上次的）。
    // 先等一次轮询刚走完再换地址：下面 500 毫秒里不会有轮询，能读到的只可能是进页面时自己去读的
    await setFocus(false);
    await go(page, "#monitor/g1");
    await rendered(page);
    const justPolled = async () => {
      const n = await page.evaluate(() => window.__mock.gets.state);
      await page.waitForFunction((n) => window.__mock.gets.state > n, n, {timeout: 4000}).catch(() => {});
      await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 100)));  // 这次轮询的回应画完
    };
    const comeBack = async () => {  // 地址换成 #records 后 500 毫秒内，列表有没有变成假数据现在的样子
      await justPolled();
      const before = await page.evaluate(() => window.__mock.gets["inbox-chats"] ?? 0);
      await page.evaluate(() => { location.hash = "#records"; });
      const target = JSON.stringify(await want());
      const ok = await page.waitForFunction((target) => JSON.stringify([...document.querySelectorAll("#records-chats [data-chat]")].filter((a) => a.dataset.chat).map((a) => ({chat: a.dataset.chat,
        name: a.querySelector(".row-name")?.textContent, unread: a.querySelector(".wx-unread")?.textContent ?? ""}))) === target, target, {timeout: 500}).then(() => true, () => false);
      await settle(page);
      return {ok, reads: (await page.evaluate(() => window.__mock.gets["inbox-chats"] ?? 0)) - before, rows: await rows()};
    };
    const first11 = await comeBack();
    t("从监控页第一次进记录：500 毫秒内左栏就是全部会话（不等 2 秒一次的轮询），会话列表只读了一次（没有重复读）",
      first11.ok && first11.reads === 1, {...first11, want: await want()});
    // 回监控页待着的时候别处读完了产品群、算力观察的消息：回来后列表上的未读数马上是新的，不是上次留下的（先等列表读全，再走）
    await page.waitForFunction(() => document.querySelectorAll("#records-chats [data-chat]").length > 1, null, {timeout: 5000}).catch(() => {});
    await hop(page, "#monitor/g1");
    await page.evaluate(() => { for (const m of window.__mock.db.messages) if (m.chat.id === "123@chatroom" || m.chat.id === "789@chatroom") m.read = true; });
    const back11 = await comeBack();
    t("回监控页、别处读完了两个会话，再回记录：500 毫秒内列表上的未读数就是新的（旧数不留到下一次刷新），会话列表只读了一次",
      back11.ok && back11.reads === 1 && !back11.rows.some((r) => ["123@chatroom", "789@chatroom"].includes(r.chat) && r.unread), back11);
  },
  // 监控页：左边监控组列表，右边选中组的设置（顶栏「监控中」开关、五块分组表单、底栏）；窄窗口先列表后设置
  async monitor(page, t) {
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
    const rows = () => page.$$eval("#group-list .row-button", (as) => as.map((a) => ({gid: a.dataset.group, name: a.querySelector(".row-name")?.textContent,
      sub: a.querySelector(".row-sub")?.textContent, dot: a.querySelector(".live-dot")?.dataset.on ?? null, current: a.getAttribute("aria-current")})));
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
        chips: [...document.querySelectorAll("#g-chats .chip > span")].map((s) => s.textContent)};
    });

    /* 打开 #monitor：宽窗口选中第一个组、地址变成 #monitor/g1；窄窗口停在列表 */
    await load("#monitor");
    const accent = await paint("backgroundColor", "var(--wx-accent)");
    if (!narrow) await landed("#monitor/g1");
    let list = await rows();
    t("组列表三行，按 mock 的顺序：情报群、随手记、供应链", JSON.stringify(list.map((r) => [r.gid, r.name])) === JSON.stringify([["g1", "情报群"], ["g2", "随手记"], ["g3", "供应链"]]), list);
    t("每行写会话数和状态：监控中的「N 个会话 · 监控中」带绿点，已暂停的写「已暂停」带灰点（和 mock 一致）",
      JSON.stringify(list.map((r) => [r.sub, r.dot])) === JSON.stringify([["3 个会话 · 监控中", "true"], ["2 个会话 · 监控中", "true"], ["已暂停", "false"]]), list);
    const at = await where(page);
    if (narrow) {
      t("#monitor（窄窗口）：停在 #monitor，只有列表，没选中哪个组、设置不显示",
        at.hash === "#monitor" && at.shown.join() === "monitor-view" && at.current.join() === "nav-monitor" && await visible("#group-list")
        && !await visible("#group-editor") && list.every((r) => r.current === "false"), {at, list});
    } else {
      const [l, e] = [await rect("#group-list"), await rect("#group-editor")];
      t("#monitor（宽窗口）：选中第一个组，地址变成 #monitor/g1，第一行选中、右边是它的设置，列表和设置并排",
        at.hash === "#monitor/g1" && at.shown.join() === "monitor-view" && at.current.join() === "nav-monitor" && list[0].current === "true" && list.slice(1).every((r) => r.current === "false")
        && await visible("#g-title") && (await page.locator("#g-title").textContent()) === "情报群" && l && e && l.right <= e.left + 1, {at, list, l, e});
    }
    // 组头像：浅色底 + 文件夹图标，颜色都来自 CSS 变量（图标是 currentColor，不写死色值）
    const av = await page.evaluate(() => {
      const box = document.querySelector('#group-list [data-group="g1"] .wx-avatar');
      const cs = getComputedStyle(box);
      return {hue: box.dataset.hue, color: cs.color, bg: cs.backgroundColor, folder: box.classList.contains("folder"),
        fills: [...box.querySelectorAll("svg *")].map((n) => n.getAttribute("fill") ?? n.getAttribute("stroke") ?? "")};
    });
    const [hue, hueBg] = [await paint("color", `var(--wx-hue-${av.hue})`), await paint("backgroundColor", `var(--wx-hue-${av.hue})`)];
    t("组头像：浅色底（不是色板的饱和色）、图标用色板色，图标 fill 是 currentColor、没写死色值", av.folder && av.color === hue && av.bg !== hueBg && av.fills.length > 0 && av.fills.every((f) => f === "currentColor"), {hue, hueBg, ...av});

    // 窄窗口：点一行进设置
    if (narrow) {
      await page.locator('#group-list [data-group="g1"]').click();
      await landed("#monitor/g1");
    }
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
    list = await rows();
    const off = await page.evaluate(() => ({checked: document.getElementById("monitor-run").checked, status: document.getElementById("g-status").textContent}));
    t("拨完：开关是关的，状态点写「已暂停」，列表上这一行跟着变成「已暂停」", !off.checked && off.status === "已暂停" && list[0].sub === "已暂停" && list[0].dot === "false", {off, row: list[0]});
    await page.locator("#monitor-run").click();
    await posted("group-run", 2);
    await page.waitForFunction(() => document.querySelector('#group-list [data-group="g1"] .row-sub')?.textContent === "3 个会话 · 监控中", null, {timeout: 3000}).catch(() => {});
    toggled = await posts("group-run");
    list = await rows();
    t("再拨开：group-run 发 running: true，这一行回到「3 个会话 · 监控中」",
      JSON.stringify(toggled.at(-1).body) === JSON.stringify({id: "g1", running: true}) && list[0].sub === "3 个会话 · 监控中" && list[0].dot === "true", {last: toggled.at(-1), row: list[0]});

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

    await hop(page, "#monitor/g2");
    const f2 = await fields();
    t("g2 的表单照 mock 填好：只转发文字和链接、包含「配额」、排除「广告」、间隔 60 秒、弹通知、视频号自动下载关、只发到拉取口",
      JSON.stringify(f2) === JSON.stringify({name: "随手记", types: ["text", "link"], include: "配额", exclude: "广告", senders: "", poll: "60", notify: true, archive: true, channels: false,
        dests: ["pull1"], chips: ["文件传输助手", "456@chatroom"]}), f2);
    const g2 = await rows();
    t("换到 g2：列表里 g2 选中、顶栏组名跟着变", g2[1].current === "true" && g2[0].current === "false" && (await page.locator("#g-title").textContent()) === "随手记", g2);

    /* 选中行：整行绿底（--wx-accent）；宽窗口里点列表换组 */
    const bg = await page.evaluate(() => getComputedStyle(document.querySelector('#group-list [aria-current="true"]')).backgroundColor);
    t("选中的行是 --wx-accent 的绿底", bg === accent, {bg, accent});
    if (!narrow) {
      await page.locator('#group-list [data-group="g3"]').click();
      await landed("#monitor/g3");
      const g3 = await rows();
      t("点列表里的「供应链」：地址 #monitor/g3、这一行选中、设置换成它的（已暂停，开关是关的）",
        g3[2].current === "true" && (await page.locator("#g-title").textContent()) === "供应链" && !(await page.locator("#monitor-run").isChecked()), g3);
    }

    /* 改了没保存：去点「记录」、或在页面里换成旧地址，都先问；取消后还在这个组、改动还在 */
    await hop(page, "#monitor/g1");
    await stub(false);
    await page.fill("#g-name", "情报群改");
    const dirty = await page.evaluate(() => ({text: document.getElementById("g-save-state").textContent, save: !document.getElementById("g-save").disabled}));
    t("改了组名：底栏写「有改动未保存」，「保存」可点", dirty.text === "有改动未保存" && dirty.save, dirty);
    const foot2 = await measureFoot();
    t("提示文字出现时底栏不跳：「保存并提取历史」「保存」的横向位置不动，提示在它们前面（宽窗口在左边，窄窗口在上一行）",
      foot2.state.shown && Math.abs(foot2.bf.left - foot.bf.left) <= 1.5 && Math.abs(foot2.save.left - foot.save.left) <= 1.5 && Math.abs(foot2.del.left - foot.del.left) <= 1.5
      && (narrow ? foot2.state.bottom <= foot2.bf.top + 1 : foot2.state.right <= foot2.bf.left + 1), {before: foot, after: foot2});
    await page.evaluate(() => document.getElementById("nav-records").click());
    await settle(page);
    let kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms}));
    t("改了组名不保存，点「记录」→ 出确认框；取消后仍在 #monitor/g1，改动还在",
      kept.confirms.length === 1 && kept.confirms[0].includes("还没保存") && kept.hash === "#monitor/g1" && kept.name === "情报群改", kept);
    await page.evaluate(() => { location.hash = "#inbox/g1/settings"; });
    await page.waitForFunction(() => window.__confirms.length >= 2, null, {timeout: 3000}).catch(() => {});
    await settle(page);
    kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms, shown: !document.getElementById("monitor-view").hidden}));
    t("改了没保存，把地址换成旧地址 #inbox/g1/settings → 同样先问；取消后仍在 #monitor/g1，改动还在",
      kept.confirms.length === 2 && kept.hash === "#monitor/g1" && kept.name === "情报群改" && kept.shown, kept);
    await stub(true);
    await page.evaluate(() => document.getElementById("nav-contacts").click());
    await landed("#contacts");
    const left = await where(page);
    t("确认放弃修改后才离开：去了联系人页，监控页的设置收起来", left.hash === "#contacts" && left.shown.join() === "contacts-view" && (await confirms()).length === 1, {left, confirms: await confirms()});

    /* 保存并提取历史：已有的组没改动直接打开对话框；改了的先存再打开；进度行在设置里 */
    await load("#monitor/g1");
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
    await hop(page, "#monitor/g2");
    await hop(page, "#monitor/g1");
    await page.waitForFunction(() => !document.getElementById("backfill-row").hidden, null, {timeout: 3000}).catch(() => {});
    const row = await page.evaluate(() => ({inEditor: Boolean(document.querySelector("#group-editor #backfill-row #bf-row-progress")), shown: !document.getElementById("backfill-row").hidden,
      text: document.getElementById("bf-row-text").textContent, open: document.getElementById("bf-row-open").textContent}));
    t("提取历史的进度行在监控页右栏（#group-editor 里，带 #bf-row-progress），有任务时显示进度文字和「查看并确认」",
      row.inEditor && row.shown && row.text.includes("提取历史：扫好了") && row.open === "查看并确认", row);
    await hop(page, "#monitor/g2");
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
    await landed("#monitor/g4n");
    list = await rows();
    const create = await posts("group-save");
    t("保存并开始：发 group-save（名称、会话）、再发 group-run 开始监控，地址 #monitor/g4n，列表多一行「新组」并选中",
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
    t("新建的「保存并提取历史」：存好、换到 #monitor/g5n（新组2），然后打开提取历史对话框",
      bf.hash === "#monitor/g5n" && bf.open && bf.group === "新组2" && bf.title === "新组2" && (await posts("group-save")).length === 2, bf);
    await page.locator("#bf-close").click();
    // 放弃新建：不问，回到 #monitor
    await hop(page, "#monitor/new");
    await stub(false);
    await page.locator("#g-delete").click();
    await landed(narrow ? "#monitor" : "#monitor/g1");
    t("「放弃新建」：没有确认框，回到监控页（宽窗口选中第一个组，窄窗口回列表）", (await confirms()).length === 0 && (await where(page)).shown.join() === "monitor-view", {confirms: await confirms(), at: await where(page)});

    /* 删除：问一句，group-delete，列表少一行 */
    await hop(page, "#monitor/g3");
    await stub(true);
    await page.locator("#g-delete").click();
    await posted("group-delete", 1);
    await landed(narrow ? "#monitor" : "#monitor/g1");
    list = await rows();
    const del = await posts("group-delete");
    t("删除「供应链」：确认框问一句，发 group-delete {id: g3}，列表少一行，回到监控页",
      (await confirms()).length === 1 && (await confirms())[0].includes("供应链") && JSON.stringify(del.map((c) => c.body)) === JSON.stringify([{id: "g3"}])
      && !list.some((r) => r.gid === "g3") && (await where(page)).shown.join() === "monitor-view", {confirms: await confirms(), del, list});

    /* 搜索：按组名过滤 */
    await load("#monitor");
    const listed = (n) => page.waitForFunction((k) => document.querySelectorAll("#group-list .row-button").length === k, n, {timeout: 3000}).catch(() => {});  // 搜索在下一帧才筛
    await page.fill("#group-search", "供应");
    await listed(1);
    list = await rows();
    t("搜索「供应」：只剩「供应链」一行", JSON.stringify(list.map((r) => r.name)) === JSON.stringify(["供应链"]), list);
    await page.fill("#group-search", "");
    await listed(3);
    t("清空搜索：三行回来", (await rows()).length === 3, await rows());

    /* 窄窗口：先列表后设置，「返回」回列表；宽窗口里没有「返回」 */
    if (narrow) {
      await load("#monitor");
      await page.locator('#group-list [data-group="g2"]').click();
      await landed("#monitor/g2");
      let pane = await page.evaluate(() => ({list: document.getElementById("group-list").getClientRects().length > 0, editor: document.getElementById("group-editor").getClientRects().length > 0,
        back: document.getElementById("g-back").getClientRects().length > 0, pane: document.getElementById("monitor-view").dataset.pane}));
      t("窄窗口：点一行 → #monitor/g2，只见设置（列表藏起来），顶栏有「返回」", pane.editor && !pane.list && pane.back && pane.pane === "detail", pane);
      await page.fill("#g-name", "随手记改");
      await page.locator("#g-back").click();
      await settle(page);
      kept = await page.evaluate(() => ({hash: location.hash, name: document.getElementById("g-name").value, confirms: window.__confirms}));
      t("窄窗口：改了没保存点「返回」→ 先问；取消后还在 #monitor/g2、改动还在", kept.confirms.length === 1 && kept.hash === "#monitor/g2" && kept.name === "随手记改", kept);
      await stub(true);
      await page.locator("#g-back").click();
      await landed("#monitor");
      pane = await page.evaluate(() => ({list: document.getElementById("group-list").getClientRects().length > 0, editor: document.getElementById("group-editor").getClientRects().length > 0,
        pane: document.getElementById("monitor-view").dataset.pane, focus: document.activeElement?.dataset?.group}));
      t("窄窗口：确认后「返回」回到列表 #monitor，设置藏起来，焦点回到刚才那一行", pane.list && !pane.editor && pane.pane === "list" && pane.focus === "g2", pane);
      await shot(page, "monitor-list");
    }

    /* 四种目的地类型（多一个前哨链接网关）：每种一个图标，图形各不一样 */
    await load("#monitor/g1", "all-dest-types");
    await page.waitForFunction(() => document.querySelectorAll("#g-dests li").length === 4, null, {timeout: 3000}).catch(() => {});
    const kinds = await page.$$eval("#g-dests li", (lis) => lis.map((li) => ({id: li.dataset.dest, type: li.querySelector(".dest-icon")?.dataset.type, d: li.querySelector(".dest-icon svg path")?.getAttribute("d") ?? ""})));
    t("四种目的地类型（webhook、WeImporter、拉取口、前哨链接网关）每行一个图标，图形各不一样",
      JSON.stringify(kinds.map((k) => k.type)) === JSON.stringify(["webhook", "weimporter", "pull", "qianshao"]) && kinds.every((k) => k.d) && new Set(kinds.map((k) => k.d)).size === 4, kinds);

    /* 一个组都没有：列表写提示，宽窗口右边是引导，点「新建监控组」去 #monitor/new */
    await load("#monitor", "no-groups");
    const none = await page.evaluate(() => ({hash: location.hash, rows: document.querySelectorAll("#group-list .row-button").length, hint: document.getElementById("group-empty").hidden ? "" : document.getElementById("group-empty").textContent,
      guide: document.getElementById("monitor-empty").getClientRects().length > 0, editor: document.getElementById("group-editor").getClientRects().length > 0}));
    t("没有监控组：停在 #monitor，列表是空的并写提示；宽窗口右边显示「新建监控组」的引导，窄窗口只见列表",
      none.hash === "#monitor" && none.rows === 0 && none.hint.includes("还没有监控组") && !none.editor && none.guide === !narrow, none);
    await shot(page, "monitor-empty");
    if (!narrow) {
      await page.locator("#monitor-empty a").click();
      await landed("#monitor/new");
      t("点引导里的「新建监控组」→ #monitor/new，出空表单", (await page.locator("#g-title").textContent()) === "新建监控组" && await visible("#group-editor"), await where(page));
    }

    /* 出错提示：窄栏变红的那个错误是这个组的，设置顶栏下面写原因（和原来记录页顶栏的出错提示同一句话），「最近活动」跟着展开；
       通知、旧地址 #inbox/<组> 都落在这里，用户一眼看到错在哪 */
    const alertOf = () => page.evaluate(() => {
      const a = document.getElementById("g-alert"), head = document.querySelector("#group-editor > .editor-head"), box = document.getElementById("g-activity-box");
      return {exists: Boolean(a), hidden: a?.hidden ?? true, shown: Boolean(a) && a.checkVisibility(), text: a?.textContent ?? "", role: a?.getAttribute("role"), cls: a?.className,
        under: Boolean(a) && a.previousElementSibling === head && Math.abs(a.getBoundingClientRect().top - head.getBoundingClientRect().bottom) <= 1,
        open: box.open, errorRow: document.querySelector('#activity-list li[data-kind="error"]')?.checkVisibility() ?? false};
    });
    await load("#records", "chat-error");
    await hop(page, "#inbox/g1");
    await landed("#monitor/g1");
    await page.waitForFunction(() => !document.getElementById("g-alert")?.hidden, null, {timeout: 3000}).catch(() => {});
    const errOn = await alertOf();
    t("最新的错误是 g1 的：旧地址 #inbox/g1 落在 #monitor/g1，设置顶栏正下方出红条（role=alert、用 .inbox-alert），写「出错了（时间）：会话 · 原因」",
      (await where(page)).hash === "#monitor/g1" && errOn.shown && errOn.role === "alert" && errOn.cls === "inbox-alert" && errOn.under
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
    await load("#monitor/g1", "chat-error");
    await hop(page, "#monitor/g2");
    const errOther = await alertOf();
    t("同一个错误换到别的组（g2）：红条不出", errOther.exists && errOther.hidden && errOther.text === "", errOther);
    await load("#inbox/g1");
    await landed("#monitor/g1");
    const errNone = await alertOf();
    t("没有出错的活动：g1 没有红条，「最近活动」默认收起", errNone.exists && errNone.hidden && errNone.text === "" && !errNone.open, errNone);
  },
  // 目的地页：目的地列表 + 拉取口（都是原来设置里的，元素 id 不变）
  async destinations(page, t) {
    // 拉取口的设置是进这一页时重读的（loadFeedSettings）：先停在记录页，把假数据里的拉取口关掉，再进来
    await go(page, "#records");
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
  // 联系人页（原来的查询历史）：左边选会话、右边出历史；从记录右键「在联系人里查看」「看上下文」进来，顶上有回记录的链接；旧地址 #history… 跳成 #contacts…
  async contacts(page, t) {
    const enc = encodeURIComponent;
    const want = ["全部会话", "产品群·汽车AI", "算力观察", "李四", "智驾供应链交流群（2）", "456@chatroom", "文件传输助手", "周七", "王五"];
    // 左边每一行：值（会话名，空串是「全部会话」）、名字、是不是选中
    const rows = () => page.$$eval("#picker-list .pick", (labels) => labels.map((l) => ({chat: l.querySelector("input").value,
      name: l.querySelector(".pick-name").textContent, on: l.querySelector("input").checked})));
    const listed = () => page.waitForFunction(() => document.querySelectorAll("#picker-list .pick").length > 1, null, {timeout: 3000}).catch(() => {});
    const loaded = async () => {  // 历史出来了（至少一条消息）、页面安静
      await page.waitForFunction(() => document.querySelectorAll("#history-list .wx-msg").length > 0, null, {timeout: 3000}).catch(() => {});
      await settle(page);
    };
    // 右边现在的样子：标题、消息条数、回记录的链接、导出按钮
    const right = () => page.evaluate(() => {
      const back = document.getElementById("history-back");
      const r = back.getBoundingClientRect();
      return {title: document.getElementById("history-title").textContent, msgs: document.querySelectorAll("#history-list .wx-msg").length,
        back: {shown: !back.hidden && r.width > 0, href: back.getAttribute("href"), text: back.textContent.trim()},
        exportOn: ["export-md", "export-json", "export-links"].every((id) => !document.getElementById(id).disabled)};
    });
    const mocked = (chat) => page.evaluate((c) => window.__mock.db.messages.filter((m) => m.chat.id === c).length, chat);
    // 窄窗口里列表和历史只显示一个（#contacts-view 的 data-pane），历史顶栏左边出「返回」；宽窗口两边都在、「返回」藏着
    const narrow = width < 760;
    const panes = () => page.evaluate(() => {
      const w = (node) => node.getBoundingClientRect().width;
      return {pane: document.getElementById("contacts-view").dataset.pane, list: w(document.querySelector("#contacts-view > .wx-list-col")),
        detail: w(document.querySelector("#contacts-view > .results")), back: w(document.getElementById("contacts-back"))};
    });
    const showing = (p, pane, backOn) => narrow
      ? p.pane === pane && (pane === "list" ? p.list > 0 && p.detail === 0 : p.list === 0 && p.detail > 0) && (backOn ? p.back > 0 : p.back === 0)
      : p.list > 0 && p.detail > 0 && p.back === 0;
    /* 打开：页头叫「联系人」，左边全部会话 + 每个会话一行，右边等你选 */
    await go(page, "#contacts");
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
    t("#contacts：只有「联系人」高亮，只显示 #contacts-view", at.current.join() === "nav-contacts" && at.shown.join() === "contacts-view", at);
    let list = await rows();
    t("左边第一行「全部会话」（跨会话搜关键词用，一开始选中它），其后是微信里的每个会话（名字空的退到会话 id），都没选中",
      JSON.stringify(list.map((r) => r.name)) === JSON.stringify(want) && list.map((r) => r.on).join() === [true, ...want.slice(1).map(() => false)].join(), list);
    let side = await right();
    t("页头写「联系人」（不再是「查询历史」），没选会话时没有回记录的链接、导出按钮点不了", side.title === "联系人" && !side.back.shown && !side.exportOn, side);
    // 未读数只在行尾的红胶囊里（>99 写 99+），头像上没有角标；数和会话列表（假数据）一致
    const caps = await page.evaluate(() => ({onAvatar: document.querySelectorAll("#picker-list .wx-avatar-badge").length,
      capsules: [...document.querySelectorAll("#picker-list .wx-unread")].map((u) => ({n: u.textContent, name: u.closest(".pick").querySelector(".pick-name").textContent,
        atEnd: u.parentElement.matches(".wx-row-bottom") && u.closest(".pick").getBoundingClientRect().right - u.getBoundingClientRect().right < 16}))}));
    t("未读数在行尾（.wx-unread），头像上没有角标：产品群 4、算力观察 2、李四 2、456@chatroom 1",
      caps.onAvatar === 0 && caps.capsules.every((c) => c.atEnd)
      && JSON.stringify(caps.capsules.map((c) => [c.name, c.n])) === JSON.stringify([["产品群·汽车AI", "4"], ["算力观察", "2"], ["李四", "2"], ["456@chatroom", "1"]]), caps);
    let p = await panes();
    t(narrow ? "窄窗口：一开始只显示左边的会话列表（data-pane=list），「返回」不在" : "宽窗口：列表和历史两边都在，「返回」藏着", showing(p, "list", false), p);
    await shot(page, "contacts-empty");

    /* 选一个会话出历史 */
    await page.locator("#picker-list .pick", {hasText: "产品群·汽车AI"}).click();
    await loaded();
    p = await panes();
    t(narrow ? "窄窗口：点一行，换成只显示历史（data-pane=detail），顶栏左边出「返回」" : "宽窗口：点一行，两边照旧都在", showing(p, "detail", true), p);
    side = await right();
    const sent = (await calls(page)).filter((c) => c.path === "/api/history").at(-1)?.body;
    t("选「产品群·汽车AI」：发 history {chat: 会话名}，右边出这个会话的全部消息，标题是会话名，导出按钮能点",
      sent?.chat === "产品群·汽车AI" && side.msgs === await mocked("123@chatroom") && side.title === "产品群·汽车AI" && side.exportOn && !side.back.shown, {sent, side});
    // 选中行：整行绿底白字（共用的列表行）。窄窗口里列表这时藏着、量不到，先点「返回」回到列表
    let toList = true;
    if (narrow) {
      await page.click("#contacts-back");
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
    await shot(page, "contacts");
    if (narrow) {
      await page.locator("#picker-list .pick", {hasText: "产品群·汽车AI"}).click();  // 还选着的那行：不触发 change，也要进历史
      const again = await panes();
      t("窄窗口：点「返回」回到会话列表；再点还选着的那一行也进历史", toList && showing(again, "detail", true), {p, again});
    }

    /* 从记录右键「在联系人里查看」进来：左边选中的是这个会话（用会话 id 找到名字），顶上有回记录的链接 */
    for (const [chat, name] of [["123@chatroom", "产品群·汽车AI"], ["456@chatroom", "456@chatroom"]]) {
      await go(page, "#records");
      await rendered(page);
      await page.waitForFunction(() => document.querySelectorAll("#records-chats [data-chat]").length > 1, null, {timeout: 3000}).catch(() => {});
      await page.click(`#records-chats [data-chat="${chat}"]`, {button: "right"});
      await page.locator(".wx-menu").getByRole("menuitem", {name: "在联系人里查看", exact: true}).click();
      await listed();
      await loaded();
      const there = await where(page);
      list = await rows();
      side = await right();
      t(`记录里右键「${name}」→「在联系人里查看」：去 #contacts?chat=<会话 id>，只显示联系人页`,
        there.hash === "#contacts?chat=" + enc(chat) && there.current.join() === "nav-contacts" && there.shown.join() === "contacts-view", there);
      t(`  左边只选中「${name}」这一行，没有多出一行「当前选中的会话」`,
        list.length === want.length && list.filter((r) => r.on).map((r) => r.name).join() === name, list.filter((r) => r.on || r.name === chat));
      t("  右边出这个会话的历史，标题是会话名；顶上有「返回记录」，指回记录",
        side.msgs === await mocked(chat) && side.title === name && side.back.shown && side.back.href === "#records" && side.back.text.includes("返回记录"), side);
      p = await panes();
      t(narrow ? "  窄窗口：直接显示历史，顶栏只有「返回记录」，不叠一个回列表的「返回」" : "  宽窗口：两边都在", showing(p, "detail", false), p);
    }
    await shot(page, "contacts-from-records");
    await page.click("#history-back");
    await settle(page);
    const back = await where(page);
    t("点「返回记录」回到记录页", back.hash === "#records" && back.shown.join() === "records-view" && back.current.join() === "nav-records", back);

    /* 旧地址 #history?chat=…&at=…：换成 #contacts?…，定位到那条 */
    const stamp = await page.evaluate(() => window.__mock.T0 - 12 * 60);  // 产品群里那条图片：09:48
    await go(page, `#history?chat=${enc("123@chatroom")}&at=${stamp}`);
    await listed();
    await loaded();
    const ctx = await where(page);
    side = await right();
    const focus = await page.evaluate(() => {
      const row = document.querySelector("#history-list .wx-msg.focus"), box = document.getElementById("results-scroll");
      if (!row) return null;
      const [r, b] = [row.getBoundingClientRect(), box.getBoundingClientRect()];
      return {text: row.textContent, inView: r.top >= b.top - 1 && r.bottom <= b.bottom + 1, count: document.querySelectorAll("#history-list .focus").length};
    });
    t("#history?chat=…&at=… 换成 #contacts?chat=…&at=…，落在联系人页", ctx.hash === `#contacts?chat=${enc("123@chatroom")}&at=${stamp}` && ctx.shown.join() === "contacts-view" && ctx.current.join() === "nav-contacts", ctx);
    t("  定位到 at 那一秒的那条（图片），在视野里，只高亮这一条", focus?.text.includes("[图片]") && focus.inView && focus.count === 1, focus);
    t("  左边选中「产品群·汽车AI」，标题是会话名，顶上有回记录的链接", side.title === "产品群·汽车AI" && side.back.shown && side.back.href === "#records"
      && (await rows()).filter((r) => r.on).map((r) => r.name).join() === "产品群·汽车AI", {side, rows: (await rows()).filter((r) => r.on)});
    p = await panes();
    t(narrow ? "  窄窗口：直接显示历史（定位要量得出高度），顶栏只有「返回记录」" : "  宽窗口：两边都在", showing(p, "detail", false), p);
    await shot(page, "contacts-context");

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

// /api/media?k=img|video|sticker|finder|voice|file|channels&p=…&v=thumb|full（同 weexporter_web.py 的 media()）
function media(q) {
  const k = q.get("k"), full = q.get("v") === "full";
  if (k === "voice") return {status: 200, contentType: "audio/wav", body: WAV};
  if (k === "file") return {status: 200, contentType: "application/octet-stream", body: "测试架的假文件\n",
    headers: {"Content-Disposition": "attachment; filename*=UTF-8''fake.bin"}};
  if (full && (k === "video" || k === "channels")) return {status: 204, body: ""};  // 不给真视频：播放框照常出来，放不了
  const size = {img: [360, 240], video: [320, 180], sticker: [120, 120], finder: [270, 360], channels: [270, 360]}[k];
  if (!size) return {status: 404, json: {error: "类型不对"}};
  return {status: 200, contentType: "image/svg+xml", body: picture(...size, k)};
}

async function serve(route) {
  const url = new URL(route.request().url());
  if (url.origin !== ORIGIN) return route.abort("blockedbyclient");
  if (url.pathname === "/api/media") return route.fulfill(media(url.searchParams));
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

function listen(page, name) {
  page.on("pageerror", (e) => errors.push(`${name} · 页面报错：${e.message}`));
  page.on("console", (m) => { if (m.type() === "error") errors.push(`${name} · 控制台报错：${m.text()}`); });
  page.on("requestfailed", (r) => {
    // 换页、重新载入时没回来的请求被浏览器取消，不算
    if (r.failure()?.errorText !== "net::ERR_ABORTED") errors.push(`${name} · 请求失败：${r.url()}（${r.failure()?.errorText}）`);
  });
  page.on("response", (r) => { if (r.status() >= 400) errors.push(`${name} · HTTP ${r.status()}：${r.url()}`); });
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
