// 会话（第一阶段的「联系人」，更早叫查询历史）：左边选会话（200 行分块渐进加载 + rAF 搜索合并，按 key 对账、重画不丢焦点），右边这个会话的聊天记录、搜关键词、导出。
// 聊天记录读 /api/messages（结构化记录），用监控页同一套消息流画（stream.js 的只读模式）：旧的在上、新的在下，打开停在最底，滚到顶附近自动往前读一页。
// 监控的「看上下文」走 #chats?chat=…&at=…（见 openContext）；从监控来的，页头有「返回监控」（app.js 的路由管）。
// 右键一行：「查看名片」（联系人目录里有的才有）、「加到监控组…」（同联系人页名片上那个菜单）；「全部会话」没有右键菜单
import {byId, el, toast, api, state, centerIn, avatarNode} from "./core.js";
import {sessionInfo, onSessionsLoaded} from "./sessions.js";
import {renderStream} from "./stream.js";
import {openMenu} from "./menu.js";
import {keyedRows} from "./keyed.js";
import {loadContacts, isContact, contactName, openAddToGroup} from "./contacts.js";

const PAGE = 50;  // 与后端 PAGE_SIZE 一致
const NEAR_TOP = 200;  // 离顶不超过 200px：往前读一页
const PICKER_CHUNK = 200;
let historyChat = "";  // 选中的会话 id（微信号；同名的会话不会认错）；空串 = 全部会话（只能配关键词）
// query：这次查询的条件（往前翻页沿用，带着 at）；items：已加载的消息（旧的在前）；next：下一页的 offset（已加载的条数）；
// focus：要高亮的那条消息 id（「看上下文」进来的）；loaded：这次查询读回来过；olderFailed：往前读一页失败了，滚开顶上再回来才再试。
// seq：每次发请求加一，回来时不是最新的那次就不用（慢的旧查询不会盖掉「看上下文」刚发的）
const hist = {query: null, items: [], next: 0, title: "", hasMore: false, loading: false, loaded: false, focus: "", olderFailed: false, seq: 0};
// 新查询画好了、还没摆过位置（停在最底、把高亮那条放到中间）：消息区藏着量不出来（控制台还没显示、在别的页），露出来再摆
let place = false;

let pickerRows = [];
let pickerShown = PICKER_CHUNK;  // 画到第几行：滚到「继续下滑」加一块，换了搜索词回到一块
let pickerTerm = "";
let pickerRaf = 0;
let pickerObserver = null;

// 会话页的未读数是微信自己的（会话列表读来的那一刻），控制台改不了微信。「全部标为已读」、点开会话只在控制台里清掉：
// 记下会话此刻的未读数，之后只显示比它多出来的（新来的）；微信那边比记的少了（在微信里读过）就忘掉、照微信的显示。
// 记在这台机器的 localStorage（读不出来当没记，丢了就是红数字回来）
const READ_KEY = "wx-chats-read";
let readNotes = loadReadNotes();

function loadReadNotes() {
  try {
    const v = JSON.parse(localStorage.getItem(READ_KEY) ?? "{}");
    if (!v || typeof v !== "object" || Array.isArray(v)) return {};
    return Object.fromEntries(Object.entries(v).filter(([, n]) => Number.isInteger(n) && n > 0));
  } catch {
    return {};
  }
}

function saveReadNotes() {
  try {
    localStorage.setItem(READ_KEY, JSON.stringify(readNotes));
  } catch {}
}

const shownUnread = (s) => Math.max(0, (s.unread || 0) - (readNotes[s.username] || 0));

// 这些会话在控制台里标已读：记下此刻微信的未读数（没有未读的不用记）。画不画由叫的人管
function markChatsRead(sessions) {
  for (const s of sessions) {
    if (!s.username) continue;
    if (s.unread > 0) readNotes[s.username] = s.unread;
    else delete readNotes[s.username];
  }
  saveReadNotes();
}

// 点开一个会话：它的红数字也清掉（同微信点开会话）。清了返回 true
function openedChat(chat) {
  const s = chat && sessionInfo(chat);
  if (!s || shownUnread(s) === 0) return false;
  markChatsRead([s]);
  return true;
}

// 会话列表重读了：微信那边比记的少了（在微信里读过）的忘掉
function forgetReadInWeChat() {
  let changed = false;
  for (const s of state.sessions) {
    if (Object.hasOwn(readNotes, s.username) && (s.unread || 0) < readNotes[s.username]) {
      delete readNotes[s.username];
      changed = true;
    }
  }
  if (changed) saveReadNotes();
}

// 窄窗口里列表和消息只显示一个：list 只见左边的会话，detail 只见消息（顶栏左边「返回」回列表）；宽窗口两边都在，这个属性不起作用。
// moveFocus：焦点跟过去（列表藏起来了，焦点别留在看不见的地方）
const narrow = () => matchMedia("(max-width: 759px)").matches;
function setPane(pane, moveFocus = false) {
  byId("chats-view").dataset.pane = pane;
  if (!moveFocus || !narrow()) return;
  (pane === "detail" ? byId("history-title") : byId("picker-list").querySelector("input:checked"))?.focus();
}

// 监控、旧地址进来的：打开这个会话（chat 是会话 id 或会话名），有 at（Unix 秒）就以这一秒为止的那页、高亮那条，没有就看最新的。筛选条件清掉
export function openContext(chat, at) {
  setPane("detail");  // 先露出消息区再查：定位到那条要量得出高度
  historyChat = chat;
  openedChat(chat);
  byId("history-form").reset();
  byId("picker-search").value = "";
  renderPicker();
  runHistory(false, at ? {at} : {});
}

// 左边的行按会话的微信号对账（「全部会话」是空串，「继续下滑」是它自己）：重画时没变的行原地留着，焦点跟着（keyed.js）
const pickKey = (r) => (r.more ? "\0more" : r.username || r.chat);

// 造一行：单选框留着（焦点在它上面），字、头像、未读数在 fillPickRow 里填。点了读的是单选框现在的值（行会被复用给改了名的同一个会话）
function makePickRow(r) {
  const li = el("li", r.more ? "list-sentinel" : "");
  if (!r.more) {
    const label = el("label", "pick");
    const radio = el("input");
    radio.type = "radio";
    radio.name = "history-chat";
    radio.addEventListener("click", () => setPane("detail", true));  // 点已经选中的那行不触发 change，窄窗口也要进消息
    radio.addEventListener("change", () => {
      historyChat = radio.value;
      if (openedChat(historyChat)) renderPicker();
      if (historyChat || byId("q-keyword").value.trim()) runHistory();
      else showHistoryHint("输入关键词，在全部会话里搜索。");
    });
    label.append(radio);
    li.append(label);
  }
  fillPickRow(li, r);
  return li;
}

// 填（或就地改）一行：选中跟着 historyChat；名字、预览、时间、未读数变了才换单选框后面的那些
const pickFilled = new WeakMap();
function fillPickRow(li, r) {
  if (r.more) {
    const text = `继续下滑加载其余 ${r.left} 个会话…`;
    if (li.textContent !== text) li.textContent = text;
    return;
  }
  const label = li.firstElementChild;
  const radio = label.firstElementChild;
  radio.checked = r.chat === historyChat;
  const sig = JSON.stringify(r);
  if (pickFilled.get(li) === sig) return;
  pickFilled.set(li, sig);
  label.className = "pick" + (r.chat ? "" : " pick-all");
  if (r.username) label.dataset.username = r.username;  // 右键菜单认会话的微信号（「全部会话」没有）
  else delete label.dataset.username;
  radio.value = r.chat;
  const kind = !r.chat ? "all" : r.username === "filehelper" ? "filehelper" : r.is_group ? "group" : "";
  const avatar = avatarNode(r.label, kind, {id: r.username});
  const body = el("span", "wx-row-body");
  const top = el("span", "wx-row-top");
  top.append(el("span", "pick-name", r.label));
  if (r.time) top.append(el("span", "pick-time", r.time));
  body.append(top);
  const bottom = el("span", "wx-row-bottom");
  bottom.append(el("span", "pick-sub", r.sub || " "));
  // 未读数只在行尾（>99 写 99+），不在头像上重复；和监控的组列表一样
  if (r.unread > 0) {
    const n = el("span", "wx-unread", r.unread > 99 ? "99+" : String(r.unread));
    n.setAttribute("aria-hidden", "true");
    bottom.append(n, el("span", "sr-only", `${r.unread} 条未读`));
  }
  body.append(bottom);
  while (radio.nextSibling) radio.nextSibling.remove();
  label.append(avatar, body);
}

// 画前 pickerShown 行（多的在「继续下滑」后面，滚到它再加一块）
function drawPicker() {
  const list = byId("picker-list");
  const n = Math.min(pickerRows.length, pickerShown);
  const rows = pickerRows.slice(0, n);
  if (n < pickerRows.length) rows.push({more: true, left: pickerRows.length - n});
  pickerObserver?.disconnect();
  keyedRows(list, rows, pickKey, makePickRow, fillPickRow);
  const sentinel = list.querySelector(".list-sentinel");
  if (sentinel) ensurePickerObserver().observe(sentinel);
}

function appendNextPickerChunk() {
  if (pickerShown >= pickerRows.length) return;
  pickerShown += PICKER_CHUNK;
  drawPicker();
}

function ensurePickerObserver() {
  if (!pickerObserver) {
    pickerObserver = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) appendNextPickerChunk();
    }, {root: byId("picker-list"), rootMargin: "260px"});
  }
  return pickerObserver;
}

function renderPicker() {
  // 左边的行和查询都按会话 id 认（两个会话可以同名）；旧地址带来的会话名换成 id：会话列表读完前认不出，读完重绘时再换
  if (historyChat) historyChat = sessionInfo(historyChat)?.username || historyChat;
  const term = byId("picker-search").value.trim().toLowerCase();
  const base = [{chat: "", label: "全部会话", sub: "用于跨会话关键词搜索", time: "", username: "", unread: 0, is_group: false}];
  for (const s of state.sessions) {
    if (s.missing) continue;
    const label = s.chat || s.username, id = s.username || label;
    const q = s._q ?? `${label} ${s.username || ""}`.toLowerCase();
    if (!term || q.includes(term) || id === historyChat) {
      base.push({
        chat: id,
        label,
        sub: s.last_message || "",
        time: s.time || "",
        username: s.username || "",
        unread: shownUnread(s),
        is_group: Boolean(s.is_group),
      });
    }
  }
  // 选中的会话不在会话列表里（名片上「看聊天记录」点进来的，很久没聊过）：补一行，名字用联系人目录里的（目录没读过、不在目录里才写 id）
  if (historyChat && !base.some((r) => r.chat === historyChat)) {
    base.splice(1, 0, {chat: historyChat, label: contactName(historyChat) || historyChat, sub: "当前选中的会话", time: "", username: historyChat, unread: 0, is_group: false});
  }
  pickerRows = base;
  // 「全部标为已读」标的是全部会话（不只是搜出来的）：哪个会话都没有红数字才灰掉
  byId("chats-read-all").disabled = !state.sessions.some((s) => !s.missing && shownUnread(s) > 0);
  // 换了搜索词回到第一块；别的重画（会话列表重读了、「看上下文」进来）画回原来那么多：没变的行原地留着，有焦点的那行还在
  if (term !== pickerTerm) {
    pickerTerm = term;
    pickerShown = PICKER_CHUNK;
  }
  drawPicker();
}

// 右键一行（键盘的菜单键、Shift+F10 也是）：「查看名片」只给联系人目录里有的（陌生人、文件传输助手、系统号没有名片，Ruling H），
// 「加到监控组…」每个会话都有；「全部会话」不出菜单。目录没读过先读一次（会话页平时不读它）
async function openRowMenu(event) {
  const row = event.target.closest(".pick[data-username]");
  if (!row) return;
  event.preventDefault();
  const user = row.dataset.username;
  const r = row.getBoundingClientRect();
  const [x, y] = [event.clientX || r.left + 12, event.clientY || r.bottom];
  await loadContacts();
  if (!row.isConnected) return;  // 读目录的时候列表重画了
  const from = row.querySelector("input");
  const items = [{text: "加到监控组…", run: () => openAddToGroup(user, x, y, from)}];
  if (isContact(user)) items.unshift({text: "查看名片", run: () => { location.hash = "#contacts/" + encodeURIComponent(user); }});
  openMenu(items, x, y, {from, label: row.querySelector(".pick-name")?.textContent});
}

function schedulePickerRender() {
  if (pickerRaf) return;
  pickerRaf = requestAnimationFrame(() => {
    pickerRaf = 0;
    renderPicker();
  });
}

function historyQuery() {
  const form = byId("history-form");
  return {chat: historyChat, keyword: form.keyword.value.trim(), start: form.start.value, end: form.end.value, type: form.type.value};
}

function showHistoryHint(text) {
  settle(++hist.seq);  // 还在路上的查询作废
  Object.assign(hist, {query: null, items: [], next: 0, hasMore: false, loaded: false, focus: ""});
  renderStream(byId("history-list"), [], {readonly: true, scope: null});
  syncEdge();
  byId("history-title").textContent = "会话";
  byId("history-count").textContent = "";
  byId("history-empty").textContent = text;
  byId("history-empty").hidden = false;
  syncExport();
}

/* ---------- 读数据：/api/messages 一页 50 条，旧的在前；往前读（more）的 offset 是已加载的条数，拼在上面 ---------- */
// 新查询随时可以发（作废还在路上的）；往前读在有请求在路上、或已经读到头时不发
async function runHistory(more = false, extra = {}) {
  if (more && (hist.loading || !hist.hasMore || !hist.query)) return;
  const query = more ? hist.query : {...historyQuery(), ...extra};
  if (!query.chat && !query.keyword) return showHistoryHint("先在左边选一个会话，或输入关键词搜全部会话。");
  if (query.start && query.end && query.start > query.end) return toast("开始日期不能晚于结束日期。", "error");
  const offset = more ? hist.next : 0;
  const seq = ++hist.seq;
  hist.loading = true;
  syncExport();
  syncEdge(more);
  byId("history-run").disabled = true;
  if (!more) byId("history-count").textContent = "正在读取…";
  try {
    const {at, ...rest} = query;
    const r = await api("messages?" + new URLSearchParams({...rest, offset: String(offset), limit: String(PAGE), ...(at ? {at: String(at)} : {})}));
    if (seq !== hist.seq) return;
    const added = Array.isArray(r.messages) ? r.messages : [];
    // offset 从最新一条往前数：打开之后微信里又来了 k 条，往前读的这一页就和已有的最早那几条重了 k 条，重的不再拼进来（同 records.js 的往前读）。
    // next 照样按这一页的条数往前推：重的那几条也是这一页占掉的位置
    const known = more ? new Set(hist.items.map((m) => m.id)) : null;
    Object.assign(hist, {
      query,
      title: r.title,
      hasMore: Boolean(r.has_more) && added.length > 0,  // 往前读的一页一条都没有：当作读到头（不然停在顶上会一直读）
      next: offset + added.length,
      items: more ? [...added.filter((m) => !known.has(m.id)), ...hist.items] : added,
      loaded: true,
      olderFailed: false,
      focus: more ? hist.focus : (Number.isInteger(r.focus) && added[r.focus]?.id) || "",
    });
    hist.loading = false;
    renderList(!more);
  } catch (error) {
    if (seq !== hist.seq) return;
    if (more) hist.olderFailed = true;  // 停在顶上不一直重试、一直弹错
    else byId("history-count").textContent = "";
    toast(error.message, "error");
  } finally {
    settle(seq);
  }
}

// 最新的那次请求结束了（或作废了）：按钮恢复，顶上那行小字跟着改
function settle(seq) {
  if (seq !== hist.seq) return;
  hist.loading = false;
  byId("history-run").disabled = false;
  syncEdge();
  syncExport();
}

function updateHistoryHeader() {
  const {query, items} = hist;
  const search = Boolean(query.keyword);
  // query.chat 是会话 id，标题用后端给的会话名（hist.title）
  byId("history-title").textContent = search ? `「${query.keyword}」· ${query.chat ? hist.title || query.chat : "全部会话"}` : hist.title;
  // 搜索结果是完整的记录（结构化记录的 text 不截，第一阶段文本行的「每条最多 300 字」不再有）
  byId("history-count").textContent = `已显示 ${items.length} 条` + (hist.hasMore ? "" : items.length ? " · 已到最早" : "");
  byId("history-empty").hidden = items.length > 0;
  // 从来没聊过（比如从名片点「看聊天记录」）和筛得一条不剩分开说
  const filtered = query.keyword || query.start || query.end || query.type;
  byId("history-empty").textContent = filtered ? "没有符合条件的消息。" : "没有聊天记录";
}

// 消息流顶上那行小字：正在往前读写「正在读更早的消息…」，读到头了写「没有更早的了」（这一行总占着位置，换字不挤动下面；同监控页）
function syncEdge(older = false) {
  const text = older ? "正在读更早的消息…" : hist.loaded && !hist.hasMore && hist.items.length ? "没有更早的了" : "";
  const edge = byId("chats-older");
  if (edge.textContent !== text) edge.textContent = text;
}

/* ---------- 消息流（怎么画在 stream.js，只读模式） ---------- */
// fresh：新查询，停在最底（「看上下文」进来的把那条放到中间）；不然是往上拼了一页、或重画（自己是谁认出来了）：
// 眼前那块不动——离底的距离不变（scrollTop = scrollHeight - before）。消息区藏着时量不出位置，不动
function renderList(fresh = false) {
  const box = byId("results-scroll");
  const before = box.scrollHeight - box.scrollTop;
  const keyword = hist.query.keyword;
  updateHistoryHeader();
  syncEdge();
  renderStream(byId("history-list"), hist.items, {readonly: true, search: keyword, mixed: Boolean(keyword),
    scope: JSON.stringify(hist.query), focus: hist.focus});
  if (fresh) place = true;
  if (!box.clientHeight) return;
  if (place) placeFresh();
  else box.scrollTop = box.scrollHeight - before;
  loadOlder();  // 内容不满一屏、或停在顶上附近：接着往前读
}

// 新查询的位置：停在最底，有高亮的那条就放到中间（图片晚到时 centerIn 接着放）
function placeFresh() {
  const box = byId("results-scroll");
  place = false;
  box.scrollTop = box.scrollHeight;
  const row = hist.focus && byId("history-list").querySelector("li.msg.focus");
  if (row) centerIn(box, row);
}

// 离顶不超过 200px（或内容不满一屏）、还有更早的、没在读：往前读一页。上次读失败了要先滚开顶上。
// 消息区藏着（别的页、窄窗口里只见列表）时量不出位置，不动
function loadOlder() {
  const box = byId("results-scroll");
  if (!box.clientHeight) return;
  if (box.scrollTop > NEAR_TOP) hist.olderFailed = false;
  else if (hist.hasMore && !hist.loading && !hist.olderFailed) runHistory(true);
}

function syncExport() {
  for (const id of ["export-md", "export-json"]) byId(id).disabled = hist.loading || !hist.query;
  byId("export-links").disabled = hist.loading || !hist.query?.chat;
}

function download(content, filename, type) {
  const url = URL.createObjectURL(new Blob([content], {type}));
  const link = el("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

async function exportHistory(format) {
  const button = byId("export-" + format);
  button.disabled = true;
  toast("正在导出全部符合条件的记录…");
  try {
    const r = await api("export", {...hist.query, format});
    // JSON 连同媒体文件打成 zip，后端直接存进「下载」，不经过页面
    if (format !== "json") download(r.content, r.filename, "text/markdown");
    toast(`已导出 ${r.count} 条` + (r.truncated ? "（已达上限，更早的没导出）" : "")
      + (r.saved ? `，存到「下载」：${r.filename}` : `：${r.filename}`));
  } catch (error) {
    toast(error.message, "error");
  } finally {
    syncExport();
  }
}

// 整个会话的链接按月列成 Markdown，进群前存过的那段放最前面（见 wechat_links）；大群要读一会儿
async function exportLinks() {
  byId("export-links").disabled = true;
  toast("正在读这个会话的全部消息、找出链接…");
  try {
    const r = await api("export-links", {chat: hist.query.chat});
    download(r.content, r.filename, "text/markdown");
    toast(`已导出 ${r.count} 条链接（${r.unique} 个不重复）` + (r.before ? `，另有进群前 ${r.before} 条` : "") + `：${r.filename}`);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    syncExport();
  }
}

export function init() {
  byId("picker-search").addEventListener("input", schedulePickerRender);
  byId("picker-list").addEventListener("contextmenu", openRowMenu);
  byId("chats-read-all").addEventListener("click", () => {
    markChatsRead(state.sessions);
    renderPicker();
  });
  byId("media-dialog").addEventListener("close", () => byId("media-stage").replaceChildren());
  byId("history-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runHistory();
  });
  byId("chats-back").addEventListener("click", () => setPane("list", true));
  byId("export-md").addEventListener("click", () => exportHistory("md"));
  byId("export-json").addEventListener("click", () => exportHistory("json"));
  byId("export-links").addEventListener("click", exportLinks);
  byId("results-scroll").addEventListener("scroll", loadOlder, {passive: true});
  // 消息区露出来了（控制台显示出来、从别的页回来）：还没摆过位置的新查询这时摆
  new ResizeObserver(() => {
    if (!place || !byId("results-scroll").clientHeight) return;
    placeFresh();
    loadOlder();
  }).observe(byId("results-scroll"));
  // 会话列表和自己是谁（/api/me）读完了：左边的会话跟着重绘；读过的消息当场重画，自己发的换到右边、用上自己的头像（会话页不轮询，不重画要等到下一次查询）
  onSessionsLoaded(() => {
    forgetReadInWeChat();
    renderPicker();
    if (hist.loaded) renderList();
  });
}
