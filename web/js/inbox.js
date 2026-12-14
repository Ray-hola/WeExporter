// 收件箱（首页）：左栏「全部」+ 各监控组（未读数、在跑的绿点）+「新建监控组」；右栏选中的组（或全部）的消息，
// 点「组设置」换成这个组的编辑页（group-editor.js）。地址：#inbox、#inbox/<组id>、#inbox/<组id>/settings、#inbox/msg/<消息id>
import {byId, el, toast, api, changed, state, groups, ready, pill, fmtPoll, recentError, render, centerIn, webUrl, foldToggle, isLong, setLocal, taipei} from "./core.js";
import {linkify, mediaNode} from "./history.js";
import {destKind} from "./destinations.js";
import {openEditor, closeEditor, leaveOk} from "./group-editor.js";
import {openBackfill, setBackfillGroup} from "./backfill.js";

const PAGE = 50;
// 当前看的：group 空串 = 全部；items 是已加载的消息（新的在前）；seq 防止换了组、视图后旧请求的结果画上来
// edits / pending：本地改动（标已读、收藏、手动发）的次数和还没回来的个数。刷新和它们重叠过，回来的那份可能是旧的，丢掉
const box = {group: "", view: "unread", items: [], hasMore: false, loaded: false, loading: false, error: "",
  unread: {all: 0}, seq: 0, edits: 0, pending: 0, refreshing: false, polls: 0, signal: "", missing: 0, focus: ""};
let editing = null;   // 右栏在编辑的组 id（"new" 是新建）；null = 显示消息
let runBusy = false;

/* ---------- 路由（app.js 调） ---------- */
// moveFocus：从别处点进来的（不是刚打开页面）。打开组设置时焦点到「返回消息」，从组设置回来时到消息的标题
export function routeInbox(rest, moveFocus = false) {
  if (rest.startsWith("msg/")) return showMessage(decode(rest.slice(4)));
  const [gid = "", sub = ""] = rest.split("/");
  if (sub === "settings") {
    editing = gid;
    setBackfillGroup("");  // 提取历史的进度行在消息那页上，组设置里不用读
    byId("inbox-pane").hidden = true;
    openEditor(gid, moveFocus);
    renderFolders();
    return;
  }
  const wasEditing = editing !== null;
  closeEditor();
  editing = null;
  byId("inbox-pane").hidden = false;
  select(gid, box.view);
  if (moveFocus && wasEditing) byId("inbox-title").focus();
}

const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

// 换组或视图：清空重新读（读到之前列表是空的，不显示上一个组的消息）。还在路上的旧请求作废（seq 变了），loading 一并清掉
function select(gid, view) {
  Object.assign(box, {group: gid, view, items: [], hasMore: false, loaded: false, loading: false, error: "", missing: 0, focus: ""});
  box.seq++;
  setBackfillGroup(gid);
  for (const radio of document.querySelectorAll("input[name=inbox-view]")) radio.checked = radio.value === view;
  renderHead();
  renderFolders();
  renderList();
  if (state.connected) load();
}

// 通知点进来（#inbox/msg/<id>）：打开「全部」，读完后滚到那条、高亮、标已读；地址换回 #inbox，下次点同一条也能再跳
function showMessage(id) {
  closeEditor();
  editing = null;
  byId("inbox-pane").hidden = false;
  history.replaceState(null, "", "#inbox");
  select("", "all");
  box.focus = id;
}

/* ---------- 读数据 ---------- */
function inboxPath(before) {
  const q = new URLSearchParams({group: box.group, view: box.view, limit: String(PAGE)});
  if (before) q.set("before", String(before));
  return "inbox?" + q;
}

// 一页可能多于 PAGE 条（同一秒的不拆开）；下一页从这一页最后一条的时间往前取
async function load(more = false) {
  const seq = more ? box.seq : ++box.seq;
  box.loading = true;
  syncMore();
  try {
    const r = await api(inboxPath(more ? box.items.at(-1)?.timestamp : null));
    if (seq !== box.seq) return;
    const known = new Set(box.items.map((m) => m.id));
    box.items = more ? box.items.concat(r.items.filter((m) => !known.has(m.id))) : r.items;
    Object.assign(box, {hasMore: Boolean(r.has_more), loaded: true, error: "", unread: r.unread ?? box.unread});
  } catch (error) {
    if (seq !== box.seq) return;
    if (more) toast(error.message, "error");
    else box.error = error.message;  // 读不到就写在列表里，下一次轮询再试
  } finally {
    if (seq === box.seq) {
      box.loading = false;
      renderHead();
      renderFolders();
      renderList();
      if (box.loaded) focusPending();
    }
  }
}

// 轮询时（有新消息、新投递，或每 10 秒）把第一页拿回来合进已加载的：新的加在前面，已有的换成最新状态。
// 同一时间只有一个刷新在路上；回来时换了组、视图，或本地又改过，这份就不用（signal 清空，下次轮询再拿）
async function refresh() {
  if (box.loading || !box.loaded || box.refreshing) return;
  const {seq, edits} = box;
  box.refreshing = true;
  let r;
  try {
    r = await api(inboxPath());
  } catch {
    return;  // 连不上时顶栏会说，这里不再提示
  } finally {
    box.refreshing = false;
  }
  if (seq !== box.seq || box.loading) return;
  if (edits !== box.edits || box.pending) {
    box.signal = "";
    return;
  }
  box.unread = r.unread ?? box.unread;
  const fresh = new Map(r.items.map((m) => [m.id, m]));
  if (box.items.length && r.items.length && !box.items.some((m) => fresh.has(m.id))) {
    box.items = r.items;  // 和已加载的接不上（来了一整页新的）：从头来
    box.hasMore = Boolean(r.has_more);
  } else {
    // 这一页范围里、却不在结果里的：在别处读过（未读视图）或取消了收藏（收藏视图）
    const floor = r.has_more ? r.items.at(-1).timestamp : -Infinity;
    const gone = (m) => !fresh.has(m.id) && m.timestamp >= floor;
    const known = new Set(box.items.map((m) => m.id));
    box.items = r.items.filter((m) => !known.has(m.id)).concat(box.items.map((m) => fresh.get(m.id)
      ?? (gone(m) && box.view === "unread" ? {...m, read: true} : gone(m) && box.view === "starred" ? {...m, starred: false} : m)))
      .sort((a, b) => b.timestamp - a.timestamp || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0));
  }
  renderHead();
  renderFolders();
  renderList();
}

// 本地改动发给服务端：前后各记一次，和它重叠的刷新回来都作废（见 refresh）
async function mutate(send) {
  box.edits++;
  box.pending++;
  try {
    return await send();
  } finally {
    box.pending--;
    box.edits++;
  }
}

/* ---------- 每次轮询后 ---------- */
export function renderInbox() {
  if (!state.connected || !ready() || byId("inbox-view").hidden) return;
  // 地址里的组不在了（删了、或地址不对）：回「全部」。连着两次才算，免得被保存前发出的那次轮询骗了
  if (box.group && editing === null && !groups().some((g) => g.id === box.group)) {
    if (++box.missing >= 2) location.replace("#inbox");
  } else {
    box.missing = 0;
  }
  renderHead();
  renderFolders();
  if (editing !== null) return;
  if (!box.loaded && !box.loading) return void load();
  renderList();
  // 有刷新在路上就等它回来再说（signal 不记，变化不会漏掉）
  if (box.refreshing || box.loading) return;
  const signal = JSON.stringify([state.view.unread, state.view.monitor?.activity?.[0]]);
  if (signal !== box.signal || ++box.polls % 5 === 0) {
    box.signal = signal;
    refresh();
  }
}

/* ---------- 左栏 ---------- */
function renderFolders() {
  const all = groups();
  const current = editing ?? box.group;
  if (!changed("folders", [all.map(({id, name, running}) => [id, name, running]), box.unread, current])) return;
  const rows = [folderRow("", "全部", false, current === ""),
    ...all.map((g) => folderRow(g.id, g.name, g.running, current === g.id))];
  const add = el("button", "row-button folder folder-new");
  add.type = "button";
  add.id = "group-new";
  add.setAttribute("aria-current", current === "new" ? "true" : "false");
  const top = el("span", "row-top");
  top.append(el("span", "row-name", "新建监控组"));
  add.append(top);
  add.addEventListener("click", () => {  // 已经在新建页上就不问：问了也不跳，还会把「有没改的」清掉
    if (location.hash !== "#inbox/new/settings" && leaveOk()) location.hash = "#inbox/new/settings";
  });
  const li = el("li");
  li.append(add);
  byId("folder-list").replaceChildren(...rows, li);
}

function folderRow(gid, name, running, current) {
  const button = el("button", "row-button folder");
  button.type = "button";
  button.dataset.group = gid;
  button.setAttribute("aria-current", current ? "true" : "false");
  const top = el("span", "row-top");
  top.append(el("span", "row-name", name));
  if (running) {
    const dot = el("i", "live-dot");
    dot.title = "在监控";
    top.append(dot);
  }
  const n = box.unread[gid || "all"] ?? 0;
  if (n) {
    const count = el("span", "row-count", String(n));
    count.setAttribute("aria-label", `${n} 条未读`);
    top.append(count);
  }
  button.append(top);
  // 已经在这个组的消息里就不动；在编辑页里点它是回到消息（改了没保存先问）
  button.addEventListener("click", () => { if (leaveOk()) location.hash = gid ? "#inbox/" + gid : "#inbox"; });
  const li = el("li");
  li.append(button);
  return li;
}

/* ---------- 右栏头部 ---------- */
function renderHead() {
  const g = groups().find((x) => x.id === box.group);
  // 地址里的组不在（等两次轮询再回「全部」）：先写明找不到
  byId("inbox-title").textContent = g ? g.name : !box.group ? "全部" : state.connected ? "找不到这个组" : "";
  const status = byId("inbox-status");
  status.hidden = !g;
  if (g) pill(status, g.running ? "running" : "idle", g.running ? `监控中 · 每 ${fmtPoll(g.poll_sec_effective ?? g.poll_sec ?? 30)}` : "已暂停");
  // 「全部」没有暂停、提取历史和组设置
  const run = byId("inbox-run");
  run.hidden = byId("inbox-settings").hidden = byId("inbox-backfill").hidden = !g;
  run.textContent = g?.running ? "暂停" : "开始";
  run.disabled = runBusy;
  // 顶栏变红的那个错误是这个组的：在这里写明
  const err = recentError();
  const alert = byId("inbox-alert");
  alert.hidden = !g || err?.group !== g.id;
  const reason = alert.hidden ? "" : `出错了（${err.time}）：` + (err.chat ? `${err.chat} · ` : "") + err.detail;
  if (alert.textContent !== reason) alert.textContent = reason;  // 只在变了时写，读屏不会每次轮询重念
  byId("inbox-read-all").disabled = !(box.unread[box.group || "all"] ?? 0);
}

async function toggleRun() {
  const g = groups().find((x) => x.id === box.group);
  if (!g) return;
  runBusy = true;
  renderHead();
  try {
    setLocal("monitor", await api("group-run", {id: g.id, running: !g.running}));
    toast(g.running ? "已暂停。" : g.destinations.length ? "开始监控了。" : "开始监控了。没选目的地，新消息只收进收件箱。");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    runBusy = false;
    render();
  }
}

// 组里只标这个组的；「全部」里标所有
async function readAll() {
  const {seq, group} = box;
  try {
    const r = await mutate(() => api("inbox-read", {group: group || "all"}));
    box.unread = r.unread ?? box.unread;
    renderHead();
    renderFolders();
    if (seq !== box.seq) return;  // 等的时候换了组或视图：新列表不归这次管
    for (const m of box.items) m.read = true;
    if (box.view === "unread") select(group, "unread");
    else renderList();
  } catch (error) {
    toast(error.message, "error");
  }
}

/* ---------- 消息列表 ---------- */
// 同一个人连着发的（group.id 相同）合成一块，放在这块最新那条的位置；块里按发的先后排
function toBlocks(items) {
  const byKey = new Map();
  for (const m of items) {
    const key = m.group?.id || m.id;
    if (!byKey.has(key)) byKey.set(key, []);
    byKey.get(key).push(m);
  }
  return [...byKey].map(([key, parts]) => {
    parts.sort((a, b) => (a.group?.index ?? 0) - (b.group?.index ?? 0) || a.timestamp - b.timestamp);
    return {key, parts, newest: parts.reduce((x, y) => (y.timestamp > x.timestamp ? y : x))};
  });
}

const listKey = () => [box.group, box.view, box.items, box.focus,
  groups().map((g) => [g.id, g.name, g.destinations.length])];

function renderList() {
  const blocks = toBlocks(box.items);
  const empty = byId("inbox-empty");
  empty.hidden = blocks.length > 0 || (!box.loaded && !box.error);
  empty.textContent = emptyText();
  syncMore();
  if (!changed("inbox-list", listKey())) return;
  const rows = [];
  let day = "";
  for (const b of blocks) {
    const label = dayLabel(b.newest.timestamp);
    if (label !== day) {
      day = label;
      rows.push(el("li", "day", label));
    }
    rows.push(blockRow(b));
  }
  byId("inbox-list").replaceChildren(...rows);
}

function emptyText() {
  if (box.error) return `读不到收件箱：${box.error}`;
  if (!groups().length) return "还没有监控组。点「新建监控组」，选要盯的会话；之后抓到的消息都在这里。";
  if (box.view === "unread") return "没有未读消息。点「全部」看已经读过的。";
  if (box.view === "starred") return "还没有收藏的消息。在消息下面点「收藏」，就会出现在这里。";
  return box.group ? "这个组还没有抓到消息。开始监控后，过了过滤的新消息会出现在这里。" : "还没有抓到消息。开始监控后，新消息会出现在这里。";
}

function syncMore() {
  const more = byId("inbox-more");
  more.hidden = !box.hasMore;
  more.disabled = box.loading;
}

// 今天、昨天，更早的写日期；都按台北的日子算（台北没有夏令时，昨天就是往前 86400 秒）
function dayLabel(ts) {
  const date = taipei(ts).date;
  const now = Date.now() / 1000;
  return date === taipei(now).date ? "今天" : date === taipei(now - 86400).date ? "昨天" : date;
}

function blockRow(b) {
  const {parts} = b;
  const li = el("li", "msg");
  const ids = parts.map((m) => m.id);
  li.dataset.ids = ids.join(" ");
  li.dataset.ts = String(b.newest.timestamp);
  li.dataset.groups = [...new Set(parts.flatMap((m) => m.groups ?? []))].join(" ");
  li.dataset.unread = String(parts.some((m) => !m.read));
  if (box.focus && ids.includes(box.focus)) li.classList.add("focus");
  const main = el("div", "msg-main");
  const meta = metaLine(parts[0], li.dataset.groups);
  if (li.dataset.unread === "true") meta.prepend(el("span", "sr-only unread-flag", "未读"));  // 未读的点读屏念不出来
  main.append(meta);
  for (const m of parts) main.append(partNode(m));
  main.append(actions(b));
  li.append(main, deliveries(b));
  // 点开这一块（包括打开原文、看上下文、点图）都算读过
  li.addEventListener("click", () => markRead(b, li));
  return li;
}

// 时间 · 会话 · 发送者；「全部」里标上属于哪些组
function metaLine(m, groupIds) {
  const meta = el("div", "msg-meta");
  const time = el("time", "", taipei(m.timestamp).time);
  time.dateTime = m.time || "";
  meta.append(time, el("b", "", m.chat?.name || m.chat?.id || ""));
  const sender = m.sender?.name || "";
  if (sender && sender !== m.chat?.name) meta.append(el("span", "msg-sender", sender));
  if (!box.group && groupIds) {
    const names = groupIds.split(" ").map((id) => groups().find((g) => g.id === id)?.name).filter(Boolean);
    if (names.length) {
      const tags = el("span", "msg-groups");
      tags.append(...names.map((name) => el("span", "tag", name)));
      meta.append(tags);
    }
  }
  return meta;
}

const CARDS = new Set(["link", "music", "card", "miniprogram", "note"]);  // 有标题的卡片：标题、摘要、来源
const THUMB_ONLY = new Set(["image", "video", "emoji"]);  // 有缩略图就不再写「[图片]」这行字

function partNode(m) {
  const part = el("div", "part");
  part.dataset.id = m.id;
  const text = textNode(m);
  const media = mediaFor(m, text);
  if (m.yuanbao) part.append(yuanbaoNode(m));
  else if (m.type === "channels" || m.type === "channels_live") part.append(...channelsCard(m, media));
  else if (CARDS.has(m.type) && m[m.type]?.title) part.append(linkCard(m));
  else part.append(text);
  if (media && m.type !== "channels") part.append(media);
  // 正文里的视频号分享链接：下载状态，点进视频号页（要登录的直接去「设置 → 账号」）
  if (m.links?.some((l) => l.kind === "channels")) {
    const state = el("a", "ch-state", "视频号下载：" + (m.channels_state || "未下载"));
    state.href = m.channels_state === "要登录" ? "#settings/account" : "#channels";
    state.dataset.state = m.channels_state || "";
    part.append(state);
  }
  return part;
}

// 图片、视频、文件、语音、表情、视频号封面：控制台取文件的地址里带着种类和 token，交给查询历史那套缩略图。
// 图片、视频、表情有缩略图就不再写「[图片]」这行字，缩略图取不到再把字露出来
function mediaFor(m, text) {
  const media = m.media;
  if (!media) return null;
  const q = new URLSearchParams((media.url || "").split("?")[1] || "");
  if (!q.get("k") || !q.get("p")) {
    const absent = {image: "img", video: "video", file: "file"}[media.kind];
    return media.available === false && absent ? mediaNode("absent", absent) || null : null;
  }
  const node = mediaNode(q.get("k"), q.get("p"), text) || null;
  if (node && THUMB_ONLY.has(m.type)) {
    text.hidden = true;
    node.querySelector?.("img")?.addEventListener("error", () => { text.hidden = false; });
  }
  return node;
}

function textNode(m) {
  const text = m.text || "";
  const body = el("p", "body");
  body.append(...linkify(text, ""));
  if (!isLong(text)) return body;
  const wrap = el("div", "fold");
  wrap.append(body, foldToggle(wrap, "text:" + m.id, "fold-toggle", ["展开全文", "收起"]));
  return wrap;
}

function linkCard(m) {
  const d = m[m.type];
  const url = webUrl(m.links?.find((l) => l.from === "card")?.url) || webUrl(d.url);
  const card = el(url ? "a" : "div", "card");
  if (url) Object.assign(card, {href: url, target: "_blank", rel: "noopener noreferrer"});
  card.append(el("span", "card-title", d.title));
  if (d.description) card.append(el("span", "card-desc", d.description));
  const source = d.source || d.app_name;
  if (source) card.append(el("span", "card-source", source));
  return card;
}

const duration = (sec) => `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;

// 视频号卡片：封面、作者、文案、时长。聊天里的卡片没有分享链接，下载不了（视频号页能下的是分享链接）
function channelsCard(m, cover) {
  const c = m[m.type] || {};
  const card = el("div", "card channels-card");
  if (cover) card.append(cover);
  const text = el("div", "card-text");
  text.append(el("span", "card-title", c.author || "视频号"));
  if (c.description) text.append(el("span", "card-desc", c.description));
  const bits = [m.type === "channels_live" ? "视频号直播" : "视频号"];
  if (c.duration) bits.push(duration(c.duration));
  else if (c.image_count) bits.push(`${c.image_count} 张图`);
  text.append(el("span", "card-source", bits.join(" · ")));
  card.append(text);
  if (m.links?.some((l) => l.kind === "channels")) return [card];
  return [card, el("p", "ch-note", "卡片没有分享链接，下载不了")];
}

// 元宝在微信里的回复：显示它的总结，长的收起、可展开
function yuanbaoNode(m) {
  const yb = m.yuanbao;
  const wrap = el("div", "yb");
  const head = el("div", "yb-head");
  head.append(el("span", "yb-label", "元宝总结"));
  const asked = yb.channels?.[0];
  if (asked?.author) head.append(el("span", "yb-about", `视频号「${asked.author}」` + (asked.description ? `：${asked.description}` : "")));
  wrap.append(head);
  if (!yb.answer) {
    wrap.append(el("p", "yb-error", "元宝的回复页打不开" + (yb.error ? `：${yb.error}` : "") + "。点「打开原文」去看。"));
    return wrap;
  }
  wrap.append(el("p", "yb-answer", yb.answer));
  if (isLong(yb.answer, 90, 3)) wrap.append(foldToggle(wrap, "yb:" + m.id, "yb-toggle", ["展开", "收起"]));
  else wrap.dataset.open = "true";
  return wrap;
}

/* ---------- 投递结果 ---------- */
// 每个目的地一行，状态跟着发件流：排队中 → 已发 / 已被取走（拉取口）/ 失败：原因（搁置了，到「设置 → 目的地」里重试）。
// 老行没有 state，按 ok 补成已发 / 失败。块里几条状态不一样：有失败算失败，有在排队算排队中
const DELIVERY = {failed: "失败", queued: "排队中", sent: "已发", taken: "已被取走"};
const RANK = Object.keys(DELIVERY);
function deliveries(b) {
  const side = el("div", "dlvs");
  const byDest = new Map();
  for (const d of b.parts.flatMap((m) => m.deliveries ?? [])) {
    const st = Object.hasOwn(DELIVERY, d.state ?? "") ? d.state : d.ok ? "sent" : "failed";
    const prev = byDest.get(d.id);
    if (!prev || RANK.indexOf(st) < RANK.indexOf(prev.state)) byDest.set(d.id, {name: d.name || d.id, state: st, detail: d.detail, time: d.time});
  }
  for (const d of byDest.values()) {
    const line = el("span", "dlv");
    line.dataset.state = d.state;
    line.dataset.ok = String(d.state !== "failed");
    line.title = [d.detail, d.time].filter(Boolean).join(" · ");
    line.append(el("i"), el("span", "", d.state === "failed" ? `失败：${d.detail || "原因不明"} → ${d.name}` : `${DELIVERY[d.state]} → ${d.name}`));
    side.append(line);
  }
  if (!byDest.size) {
    // 这条所在的组（组里只看当前组）一个目的地都没有
    const ids = box.group ? [box.group] : [...new Set(b.parts.flatMap((m) => m.groups ?? []))];
    const mine = groups().filter((g) => ids.includes(g.id));
    if (mine.length && mine.every((g) => !g.destinations.length)) side.append(el("span", "dlv", "没有目的地"));
  }
  return side;
}

/* ---------- 操作 ---------- */
function actions(b) {
  const bar = el("div", "msg-actions");
  const url = [...b.parts.flatMap((m) => (m.links ?? []).map((l) => l.url)), ...b.parts.map((m) => m[m.type]?.url)].map(webUrl).find(Boolean);
  if (url) {
    const open = el("a", "btn link act-open", "打开原文");
    Object.assign(open, {href: url, target: "_blank", rel: "noopener noreferrer"});
    bar.append(open);
  }
  const action = (text, className, fn) => {
    const button = el("button", "btn link " + className, text);
    button.type = "button";
    button.addEventListener("click", fn);
    bar.append(button);
    return button;
  };
  // 看上下文：查询历史打开这个会话、以这一块最新那条为止的那页，高亮它
  action("看上下文", "act-context", () => {
    location.hash = `#history?chat=${encodeURIComponent(b.newest.chat?.name || b.newest.chat?.id || "")}&at=${b.newest.timestamp}`;
  });
  const star = action(b.parts.some((m) => m.starred) ? "取消收藏" : "收藏", "act-star", () => setStar(b, star));
  action("发到…", "act-send", () => openSend(b));
  return bar;
}

async function markRead(b, li) {
  const ids = b.parts.filter((m) => !m.read).map((m) => m.id);
  if (!ids.length) return;
  for (const m of b.parts) m.read = true;
  li.dataset.unread = "false";
  li.querySelector(".unread-flag")?.remove();
  changed("inbox-list", listKey());  // 只改了这一行，不整个重画
  try {
    const r = await mutate(() => api("inbox-read", {ids}));
    box.unread = r.unread ?? box.unread;
    renderFolders();
    renderHead();
  } catch (error) {
    toast(error.message, "error");
  }
}

async function setStar(b, button) {
  const on = !b.parts.some((m) => m.starred);
  try {
    await mutate(async () => {
      for (const m of b.parts) await api("inbox-star", {id: m.id, on});
    });
    for (const m of b.parts) m.starred = on;
    button.textContent = on ? "取消收藏" : "收藏";
    changed("inbox-list", listKey());
    toast(on ? "已收藏，「收藏」里能找到。收件箱不会自动清掉它（存下的 JSON 照样按日期清）。" : "已取消收藏。");
  } catch (error) {
    toast(error.message, "error");
  }
}

// 通知点进来的那条：在已加载的里就滚过去、标已读；不在就说比已加载的更早（后面没有了就是已经被清理了）
function focusPending() {
  const id = box.focus;
  if (!id) return;
  const li = [...byId("inbox-list").children].find((x) => x.dataset.ids?.split(" ").includes(id));
  if (!li) {
    box.focus = "";
    toast(box.hasMore ? "这条消息比已加载的更早：往下点「加载更早」找。" : "这条消息不在收件箱里了（可能已经清理掉）。");
    return;
  }
  centerIn(byId("inbox-scroll"), li);
  const b = toBlocks(box.items).find((x) => x.parts.some((m) => m.id === id));
  markRead(b, li);
}

/* ---------- 发到…（对话框） ---------- */
let sending = null;  // 要发的那一块

function openSend(b) {
  sending = b;
  const list = state.view.destinations ?? [];
  byId("send-what").textContent = b.parts.length > 1 ? `连着的 ${b.parts.length} 条` : "";
  byId("send-dests").replaceChildren(...list.map((d, i) => {
    const label = el("label", "check");
    const radio = el("input");
    Object.assign(radio, {type: "radio", name: "send-dest", value: d.id, checked: i === 0});
    label.append(radio, el("span", "", d.name), el("span", "quiet", destKind(d)));
    const li = el("li");
    li.append(label);
    return li;
  }));
  byId("send-empty").hidden = list.length > 0;
  byId("send-go").disabled = !list.length;
  byId("send-result").hidden = true;
  byId("send-dialog").showModal();
}

async function send() {
  const dest = document.querySelector("input[name=send-dest]:checked")?.value;
  if (!dest || !sending) return;
  const go = byId("send-go");
  const result = byId("send-result");
  go.disabled = true;
  result.hidden = false;
  result.dataset.tone = "";
  result.textContent = "正在发…";
  try {
    const out = [];
    await mutate(async () => {
      for (const m of sending.parts) out.push(await api("inbox-send", {id: m.id, dest}));
    });
    const bad = out.find((r) => !r.ok);
    result.dataset.tone = bad ? "error" : "";
    result.textContent = bad ? `发送失败：${bad.detail}` : `已发到「${out[0].name}」：${out.at(-1).detail}`;
    if (bad) toast(`发到「${bad.name}」失败：${bad.detail}`, "error");
  } catch (error) {
    result.dataset.tone = "error";
    result.textContent = error.message;
  } finally {
    go.disabled = false;
    refresh();  // 拿回带上这次投递的结果（正好有刷新在路上就等下一次轮询）
    box.signal = "";
  }
}

export function init() {
  for (const radio of document.querySelectorAll("input[name=inbox-view]")) {
    radio.addEventListener("change", () => select(box.group, radio.value));
  }
  byId("inbox-more").addEventListener("click", () => load(true));
  byId("inbox-read-all").addEventListener("click", readAll);
  byId("inbox-run").addEventListener("click", toggleRun);
  byId("inbox-settings").addEventListener("click", () => { location.hash = `#inbox/${box.group}/settings`; });
  byId("inbox-backfill").addEventListener("click", () => openBackfill(box.group));
  byId("send-go").addEventListener("click", send);
  byId("send-close").addEventListener("click", () => byId("send-dialog").close());
  byId("send-dialog").addEventListener("close", () => { sending = null; });
}
