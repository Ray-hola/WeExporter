// 收件箱（首页）：左栏搜索 +「+」新建 + 扁平 64px 头像列表（「全部」与各监控组）；
// 右栏微信 4.x 聊天气泡、原生文件卡片、链接/视频号卡片，采用 Keyed DOM 增量对账保持 <img>/<audio> 跨轮询不闪烁不重置。
// 点右上「⋯」组设置换成这个组的编辑页（group-editor.js）。地址：#inbox、#inbox/<组id>、#inbox/<组id>/settings、#inbox/msg/<消息id>
import {
  byId, el, toast, api, changed, state, groups, ready, pill, fmtPoll, recentError,
  render, centerIn, webUrl, foldToggle, isLong, setLocal, taipei,
  avatarNode, fileCardNode, fmtBytes,
} from "./core.js";
import {linkify, mediaNode, linkGlyphSvg} from "./history.js";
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
let folderTerm = "";
let folderRaf = 0;

// Keyed DOM 缓存：保持未变的消息 <li>（及其内部已解码 <img> 与正在播放的 <audio>）跨轮询原地复用
const blockCache = new Map();
const dayCache = new Map();
let renderedScope = "";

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

/* ---------- 左栏（260px 扁平 64px 微信列表行） ---------- */
function renderFolders() {
  const all = groups();
  const current = editing ?? box.group;
  const lastCheck = (state.view.monitor?.last_check || "").slice(0, 5);
  const activity = state.view.monitor?.activity ?? [];
  const addBtn = byId("folder-add");
  if (addBtn) addBtn.setAttribute("aria-current", current === "new" ? "true" : "false");

  const sig = [
    all.map((g) => [g.id, g.name, g.running, g.chats?.length ?? 0]),
    box.unread,
    current,
    folderTerm,
    lastCheck,
    activity[0]?.time || "",
  ];
  if (!changed("folders", sig)) return;

  const liveCount = all.filter((g) => g.running).length;
  const allSub = !all.length ? "点右上角 + 新建监控组" : liveCount ? `${liveCount} 个组在监控` : `${all.length} 个监控组 · 已暂停`;
  const rows = [];

  if (!folderTerm || "全部".includes(folderTerm)) {
    rows.push(folderRow({
      gid: "",
      name: "全部",
      sub: allSub,
      time: liveCount ? lastCheck : "",
      running: liveCount > 0,
      current: current === "",
    }));
  }

  for (const g of all) {
    if (folderTerm && !g.name.toLowerCase().includes(folderTerm) && g.id !== current) continue;
    const latestAct = activity.find((a) => a.group === g.id);
    const chatCount = g.chats?.length ?? 0;
    const sub = latestAct?.detail
      ? (latestAct.chat ? `${latestAct.chat}: ${latestAct.detail}` : latestAct.detail)
      : `${chatCount} 个会话 · ${g.running ? "监控中" : "已暂停"}`;
    const time = (latestAct?.time || (g.running ? lastCheck : "")).slice(0, 5);
    rows.push(folderRow({
      gid: g.id,
      name: g.name,
      sub,
      time,
      running: Boolean(g.running),
      current: current === g.id,
    }));
  }

  byId("folder-list").replaceChildren(...rows);
}

function folderRow({gid, name, sub, time, running, current}) {
  const button = el("button", "row-button folder");
  button.type = "button";
  button.dataset.group = gid;
  button.setAttribute("aria-current", current ? "true" : "false");

  const n = box.unread[gid || "all"] ?? 0;
  const avatar = avatarNode(name, gid ? "group" : "all", {unread: n});
  if (n > 0) button.append(el("span", "sr-only", `${n} 条未读`));

  const body = el("span", "wx-row-body");
  const top = el("span", "wx-row-top");
  top.append(el("span", "row-name", name));
  if (time) top.append(el("span", "wx-row-time", time));

  const bottom = el("span", "wx-row-bottom");
  bottom.append(el("span", "row-sub", sub));
  if (running && gid) {
    const dot = el("i", "live-dot");
    dot.title = "在监控";
    bottom.append(dot);
  }
  body.append(top, bottom);

  button.append(avatar, body);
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
  // 窄栏状态变红的那个错误是这个组的：在这里写明
  const err = recentError();
  const alert = byId("inbox-alert");
  alert.hidden = !g || err?.group !== g.id;
  const reason = alert.hidden ? "" : `出错了（${err.time}）：` + (err.chat ? `${err.chat} · ` : "") + err.detail;
  if (alert.textContent !== reason) alert.textContent = reason;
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
    if (seq !== box.seq) return;
    for (const m of box.items) m.read = true;
    if (box.view === "unread") select(group, "unread");
    else renderList();
  } catch (error) {
    toast(error.message, "error");
  }
}

/* ---------- 消息列表（P7 Keyed DOM 对账 + 微信 4.x 聊天气泡与卡片） ---------- */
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

const blockContentSig = (b) => b.parts.map((m) =>
  `${m.id}:${m.type || ""}:${m.channels_state || ""}:${Boolean(m.yuanbao?.answer)}:${m.yuanbao?.error || ""}:${m.media?.url || ""}:${m.media?.available ?? ""}`,
).join("|");

const blockDlvSig = (b, groupSig) => b.parts.flatMap((m) => m.deliveries ?? [])
  .map((d) => `${d.id}:${d.state ?? d.ok}:${d.time || ""}:${d.detail || ""}:${d.name || ""}`)
  .join("|") + "::" + groupSig;

function reconcileChildren(container, desired) {
  let cursor = container.firstChild;
  for (const node of desired) {
    if (cursor === node) {
      cursor = cursor.nextSibling;
    } else {
      container.insertBefore(node, cursor);
    }
  }
  while (cursor) {
    const next = cursor.nextSibling;
    cursor.remove();
    cursor = next;
  }
}

function renderList() {
  const scope = `${box.group}\n${box.view}`;
  if (scope !== renderedScope) {
    renderedScope = scope;
    blockCache.clear();
    dayCache.clear();
  }

  const blocks = toBlocks(box.items);
  const empty = byId("inbox-empty");
  empty.hidden = blocks.length > 0 || (!box.loaded && !box.error);
  const nextEmpty = empty.hidden ? "" : emptyText();
  if (empty.textContent !== nextEmpty) empty.textContent = nextEmpty;
  syncMore();

  const groupSig = groups().map((g) => `${g.id}:${g.name}:${g.destinations.length}`).join("|");
  const desired = [];
  const seenBlocks = new Set();
  const seenDays = new Set();
  let day = "";
  let dayOccur = 0;

  for (const b of blocks) {
    const label = dayLabel(b.newest.timestamp);
    if (label !== day) {
      day = label;
      const dayKey = `${label}#${dayOccur++}`;
      seenDays.add(dayKey);
      let dayEl = dayCache.get(dayKey);
      if (!dayEl) {
        dayEl = el("li", "day", label);
        dayCache.set(dayKey, dayEl);
      } else if (dayEl.textContent !== label) {
        dayEl.textContent = label;
      }
      desired.push(dayEl);
    }

    seenBlocks.add(b.key);
    const contentSig = blockContentSig(b);
    const dlvSig = blockDlvSig(b, groupSig);
    const unread = b.parts.some((m) => !m.read);
    const starred = b.parts.some((m) => Boolean(m.starred));
    const focused = Boolean(box.focus && b.parts.some((m) => m.id === box.focus));
    const groupIds = [...new Set(b.parts.flatMap((m) => m.groups ?? []))].join(" ");

    let entry = blockCache.get(b.key);
    if (!entry || entry.contentSig !== contentSig) {
      entry = {block: b, contentSig, dlvSig, groupSig, groupIds, unread, starred, focused, li: null};
      entry.li = buildBlockRow(entry);
      blockCache.set(b.key, entry);
    } else {
      entry.block = b;
      if (entry.unread !== unread) {
        entry.unread = unread;
        syncUnreadDom(entry.li, unread);
      }
      if (entry.focused !== focused) {
        entry.focused = focused;
        entry.li.classList.toggle("focus", focused);
      }
      if (entry.starred !== starred) {
        entry.starred = starred;
        const starBtn = entry.li.querySelector(".act-star");
        if (starBtn) starBtn.textContent = starred ? "取消收藏" : "收藏";
      }
      if (entry.groupIds !== groupIds || (!box.group && entry.groupSig !== groupSig)) {
        entry.groupIds = groupIds;
        entry.li.dataset.groups = groupIds;
        const oldMeta = entry.li.querySelector(".msg-meta");
        const nextMeta = metaLine(b.parts[0], groupIds);
        if (unread) nextMeta.prepend(el("span", "sr-only unread-flag", "未读"));
        oldMeta?.replaceWith(nextMeta);
      }
      if (entry.dlvSig !== dlvSig) {
        entry.dlvSig = dlvSig;
        entry.li.querySelector(".dlvs")?.replaceWith(deliveries(b));
      }
      entry.groupSig = groupSig;
    }
    desired.push(entry.li);
  }

  for (const key of blockCache.keys()) {
    if (!seenBlocks.has(key)) blockCache.delete(key);
  }
  for (const key of dayCache.keys()) {
    if (!seenDays.has(key)) dayCache.delete(key);
  }

  reconcileChildren(byId("inbox-list"), desired);
}

function syncUnreadDom(li, unread) {
  li.dataset.unread = String(unread);
  const meta = li.querySelector(".msg-meta");
  const flag = meta?.querySelector(".unread-flag");
  if (unread && meta && !flag) meta.prepend(el("span", "sr-only unread-flag", "未读"));
  else if (!unread && flag) flag.remove();
}

function emptyText() {
  if (box.error) return `读不到收件箱：${box.error}`;
  if (!groups().length) return "还没有监控组。点左栏右上角「+」新建监控组，选要盯的会话；之后抓到的消息都在这里。";
  if (box.view === "unread") return "没有未读消息。点右上角「全部」查看已读消息。";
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

function buildBlockRow(entry) {
  const {block: b} = entry;
  const {parts} = b;
  const m0 = parts[0];
  const isOut = m0.sender?.name === "我";
  const li = el("li", "msg wx-msg");
  const ids = parts.map((m) => m.id);
  li.dataset.ids = ids.join(" ");
  li.dataset.ts = String(b.newest.timestamp);
  li.dataset.groups = entry.groupIds;
  li.dataset.unread = String(entry.unread);
  li.dataset.side = isOut ? "out" : "in";
  if (entry.focused) li.classList.add("focus");

  const senderLabel = isOut ? "我" : (m0.sender?.name || m0.chat?.name || m0.chat?.id || "微");
  const avatarKind = isOut ? "self" : (m0.chat?.kind === "filehelper" ? "filehelper" : "");
  const avatar = avatarNode(senderLabel, avatarKind, {small: true});

  const col = el("div", "wx-msg-col msg-main");
  const meta = metaLine(m0, entry.groupIds);
  if (entry.unread) meta.prepend(el("span", "sr-only unread-flag", "未读"));
  col.append(meta);

  const partsWrap = el("div", "wx-parts");
  for (const m of parts) partsWrap.append(partNode(m));
  col.append(partsWrap);

  const foot = el("div", "wx-msg-foot");
  foot.append(actions(entry), deliveries(b));
  col.append(foot);

  li.append(avatar, col);
  // 点开这一块（包括打开原文、看上下文、点图）都算读过
  li.addEventListener("click", () => markRead(entry));
  return li;
}

// 会话 · 发送者 · 时间；「全部」里标上属于哪些组
function metaLine(m, groupIds) {
  const meta = el("div", "msg-meta");
  const chatTitle = m.chat?.name || m.chat?.id || "";
  if (chatTitle) meta.append(el("b", "", chatTitle));
  const sender = m.sender?.name || "";
  if (sender && sender !== "我" && sender !== chatTitle) meta.append(el("span", "msg-sender", sender));
  const time = el("time", "", taipei(m.timestamp).time);
  time.dateTime = m.time || "";
  meta.append(time);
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

const CARDS = new Set(["link", "music", "card", "miniprogram", "note"]);
const THUMB_ONLY = new Set(["image", "video", "emoji"]);
const FILE_TEXT_RE = /^\[文件\]\s*(.+?)(?:（(\d+(?:\.\d+)?\s*(?:B|KB|MB|GB))）)?\s*$/s;

function parseFileFallback(text) {
  const m = FILE_TEXT_RE.exec(text || "");
  if (!m) return {name: (text || "").replace(/^\[文件\]\s*/, "").trim(), sizeText: ""};
  return {
    name: m[1].trim(),
    sizeText: (m[2] || "").replace(/\s*KB$/i, "K").replace(/\s*MB$/i, "M").replace(/\s*GB$/i, "G"),
  };
}

function partNode(m) {
  const part = el("div", "part");
  part.dataset.id = m.id;

  if (m.yuanbao) {
    const bare = el("div", "wx-bubble bare");
    bare.append(yuanbaoNode(m));
    part.append(bare);
  } else if (m.type === "file") {
    const fb = parseFileFallback(m.text);
    const name = m.file?.name || fb.name || "微信文件";
    const sizeText = fmtBytes(m.file?.size) || fb.sizeText;
    const ext = m.file?.ext || "";
    const q = new URLSearchParams((m.media?.url || "").split("?")[1] || "");
    const href = q.get("k") === "file" && q.get("p") ? m.media.url : "";
    const bare = el("div", "wx-bubble bare");
    bare.append(fileCardNode({name, sizeText, href, ext}));
    part.append(bare);
    if (!href && m.media?.available === false) {
      const absent = mediaNode("absent", "file");
      if (absent) part.append(absent);
    }
  } else if (m.type === "channels" || m.type === "channels_live") {
    const cover = mediaFor(m, null);
    const [card, note] = channelsCard(m, cover);
    const bare = el("div", "wx-bubble bare");
    bare.append(card);
    part.append(bare);
    if (note) part.append(note);
  } else if (CARDS.has(m.type) && m[m.type]?.title) {
    const bare = el("div", "wx-bubble bare");
    bare.append(linkCard(m));
    part.append(bare);
  } else if (m.type === "quote" && m.quote) {
    const replyText = m.quote.reply || (m.text || "").split("\n  ↳ ")[0] || "";
    const bubble = el("div", "wx-bubble");
    bubble.append(richTextNode(replyText, "text:" + m.id));
    part.append(bubble);
    const q = m.quote.quoted;
    if (q?.text || q?.sender) {
      part.append(el("div", "wx-quote", (q.sender ? `${q.sender}：` : "") + (q.text || "")));
    }
  } else if (THUMB_ONLY.has(m.type)) {
    const fallbackBubble = el("div", "wx-bubble");
    const text = textNode(m);
    fallbackBubble.append(text);
    const media = mediaFor(m, fallbackBubble);
    if (media) {
      const bare = el("div", "wx-bubble bare");
      bare.append(media);
      part.append(bare, fallbackBubble);
    } else {
      part.append(fallbackBubble);
    }
  } else {
    const bubble = el("div", "wx-bubble");
    const text = textNode(m);
    bubble.append(text);
    const media = mediaFor(m, text);
    if (media) bubble.append(media);
    part.append(bubble);
  }

  // 正文里的视频号分享链接：下载状态，点进视频号页（要登录的直接去「设置 → 账号」）
  if (m.links?.some((l) => l.kind === "channels")) {
    const st = el("a", "ch-state", "视频号下载：" + (m.channels_state || "未下载"));
    st.href = m.channels_state === "要登录" ? "#settings/account" : "#channels";
    st.dataset.state = m.channels_state || "";
    part.append(st);
  }
  return part;
}

// 图片、视频、文件、语音、表情、视频号封面：控制台取文件的地址里带着种类和 token，交给查询历史那套缩略图
function mediaFor(m, textContainer) {
  const media = m.media;
  if (!media) return null;
  const q = new URLSearchParams((media.url || "").split("?")[1] || "");
  if (!q.get("k") || !q.get("p")) {
    const absent = {image: "img", video: "video", file: "file"}[media.kind];
    return media.available === false && absent ? mediaNode("absent", absent) || null : null;
  }
  const node = mediaNode(q.get("k"), q.get("p"), textContainer) || null;
  if (node && textContainer && THUMB_ONLY.has(m.type)) {
    textContainer.hidden = true;
    node.querySelector?.("img")?.addEventListener("error", () => { textContainer.hidden = false; });
  }
  return node;
}

function richTextNode(text, foldKey) {
  const body = el("p", "body");
  body.append(...linkify(text, ""));
  if (!isLong(text)) return body;
  const wrap = el("div", "fold");
  wrap.append(body, foldToggle(wrap, foldKey, "fold-toggle", ["展开全文", "收起"]));
  return wrap;
}

function textNode(m) {
  return richTextNode(m.text || "", "text:" + m.id);
}

function linkCard(m) {
  const d = m[m.type];
  const url = webUrl(m.links?.find((l) => l.from === "card")?.url) || webUrl(d.url);
  const card = el(url ? "a" : "div", "card");
  if (url) Object.assign(card, {href: url, target: "_blank", rel: "noopener noreferrer"});
  card.append(el("span", "card-title", d.title));
  const mid = el("div", "card-mid");
  mid.append(el("span", "card-desc", d.description || url || "点击查看详情"), linkGlyphSvg());
  card.append(mid);
  const source = d.source || d.app_name || (m.type === "miniprogram" ? "微信小程序" : m.type === "note" ? "笔记" : "网页链接");
  if (source) card.append(el("span", "card-source", source));
  return card;
}

const duration = (sec) => `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;

// 视频号卡片：封面、作者、文案、时长。聊天里的卡片没有分享链接，下载不了（视频号页能下的是分享链接）
function channelsCard(m, cover) {
  const c = m[m.type] || {};
  const card = el("div", "card channels-card");
  const grid = el("div", "card-body-grid");
  if (cover) grid.append(cover);
  const text = el("div", "card-text");
  text.append(el("span", "card-title", c.author || "视频号"));
  if (c.description) text.append(el("span", "card-desc", c.description));
  grid.append(text);
  card.append(grid);
  const bits = [m.type === "channels_live" ? "视频号直播" : "视频号"];
  if (c.duration) bits.push(duration(c.duration));
  else if (c.image_count) bits.push(`${c.image_count} 张图`);
  card.append(el("span", "card-source", bits.join(" · ")));
  if (m.links?.some((l) => l.kind === "channels")) return [card, null];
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
    const ids = box.group ? [box.group] : [...new Set(b.parts.flatMap((m) => m.groups ?? []))];
    const mine = groups().filter((g) => ids.includes(g.id));
    if (mine.length && mine.every((g) => !g.destinations.length)) side.append(el("span", "dlv", "仅收件箱"));
  }
  return side;
}

/* ---------- 操作 ---------- */
function actions(entry) {
  const b0 = entry.block;
  const bar = el("div", "msg-actions");
  const url = [...b0.parts.flatMap((m) => (m.links ?? []).map((l) => l.url)), ...b0.parts.map((m) => m[m.type]?.url)].map(webUrl).find(Boolean);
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
  action("看上下文", "act-context", () => {
    const b = entry.block;
    location.hash = `#history?chat=${encodeURIComponent(b.newest.chat?.name || b.newest.chat?.id || "")}&at=${b.newest.timestamp}`;
  });
  const star = action(entry.starred ? "取消收藏" : "收藏", "act-star", () => setStar(entry, star));
  action("发到…", "act-send", () => openSend(entry.block));
  return bar;
}

async function markRead(entry) {
  const b = entry.block;
  const ids = b.parts.filter((m) => !m.read).map((m) => m.id);
  if (!ids.length) return;
  for (const m of b.parts) m.read = true;
  entry.unread = false;
  syncUnreadDom(entry.li, false);
  try {
    const r = await mutate(() => api("inbox-read", {ids}));
    box.unread = r.unread ?? box.unread;
    renderFolders();
    renderHead();
  } catch (error) {
    toast(error.message, "error");
  }
}

async function setStar(entry, button) {
  const b = entry.block;
  const on = !b.parts.some((m) => m.starred);
  try {
    await mutate(async () => {
      for (const m of b.parts) await api("inbox-star", {id: m.id, on});
    });
    for (const m of b.parts) m.starred = on;
    entry.starred = on;
    button.textContent = on ? "取消收藏" : "收藏";
    toast(on ? "已收藏，「收藏」里能找到。收件箱不会自动清掉它（存下的 JSON 照样按日期清）。" : "已取消收藏。");
  } catch (error) {
    toast(error.message, "error");
  }
}

// 通知点进来的那条：在已加载的里就滚过去、标已读；不在就说比已加载的更早（后面没有了就是已经被清理了）
function focusPending() {
  const id = box.focus;
  if (!id) return;
  const entry = [...blockCache.values()].find((e) => e.block.parts.some((m) => m.id === id));
  if (!entry) {
    box.focus = "";
    toast(box.hasMore ? "这条消息比已加载的更早：往下点「加载更早」找。" : "这条消息不在收件箱里了（可能已经清理掉）。");
    return;
  }
  centerIn(byId("inbox-scroll"), entry.li);
  markRead(entry);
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
  byId("folder-search").addEventListener("input", (event) => {
    const val = event.target.value.trim().toLowerCase();
    if (folderRaf) cancelAnimationFrame(folderRaf);
    folderRaf = requestAnimationFrame(() => {
      folderRaf = 0;
      folderTerm = val;
      renderFolders();
    });
  });
  byId("folder-add").addEventListener("click", () => {
    if (location.hash !== "#inbox/new/settings" && leaveOk()) location.hash = "#inbox/new/settings";
  });
  byId("inbox-more").addEventListener("click", () => load(true));
  byId("inbox-read-all").addEventListener("click", readAll);
  byId("inbox-run").addEventListener("click", toggleRun);
  byId("inbox-settings").addEventListener("click", () => { location.hash = `#inbox/${box.group}/settings`; });
  byId("inbox-backfill").addEventListener("click", () => openBackfill(box.group));
  byId("send-go").addEventListener("click", send);
  byId("send-close").addEventListener("click", () => byId("send-dialog").close());
  byId("send-dialog").addEventListener("close", () => { sending = null; });
}
