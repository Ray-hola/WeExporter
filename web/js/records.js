// 记录（原来的收件箱）：左栏置顶「全部」+ 每个会话一行（/api/inbox-chats，按最新消息倒序），「全部组 ▾」筛组、只看有未读，右键菜单；
// 右栏是选中会话（或「全部」）的消息流，同微信：旧的在上、新的在下，打开停在最底，滚到顶往前读一页。怎么画在 stream.js。
// 地址：#records（全部）、#records/<会话 id>、#records/msg/<消息 id>（打开它所在的会话、滚到它）。窄窗口里列表和消息只显示一个（#records-view 的 data-pane）
import {byId, el, toast, api, changed, state, groups, ready, recentError, centerIn, avatarNode, taipei} from "./core.js";
import {openMenu, closeMenu, menuTrigger} from "./menu.js";
import {renderStream, openSend, initSend} from "./stream.js";
import {createSeenTracker, watchSeen} from "./seen.js";

const PAGE = 50;
const GONE = "这条消息已经清理了";
const NEAR_BOTTOM = 48;   // 离底不超过一行（48px）就算在最底：来了新消息跟着到底
const NEAR_TOP = 200;     // 离顶不超过 200px：往前读一页
// 当前看的：chat 空串 = 全部（所有会话混在一起）；group 是「全部组 ▾」选的组（空串 = 全部组），会话列表和消息都只算这个组的；
// unreadOnly：列表只列有未读的会话；view 是「全部 / 收藏」；items 是已加载的消息（旧的在前）；seq 防止换了会话、视图后旧请求的结果画上来
// edits / pending：本地改动（标已读、标未读、收藏、手动发）的次数和还没回来的个数。刷新和它们重叠过，回来的那份可能是旧的，丢掉
// chats：左栏的会话（null = 还没读到）；chatSeq 让换了筛选之后还在路上的会话列表作废。focus 是高亮的那条，seek 是通知点进来、还在往前找的那条
// rearm：看到的一批没标成（请求失败），下一次轮询让露着的块重新数 1 秒（见 markSeen）
// stick：人在消息流最底（来了新消息跟着到底）；fresh：往上翻着的时候新到的条数（底部「N 条新消息」）；olderFailed：往前读一页失败了，下一次刷新成功之前不自己再读
const box = {chat: "", group: "", unreadOnly: false, view: "all", items: [], hasMore: false, loaded: false, loading: false, error: "",
  unread: {all: 0}, seq: 0, edits: 0, pending: 0, refreshing: false, polls: 0, signal: "", missing: 0, focus: "", seek: "",
  chats: null, chatSeq: 0, chatsBusy: false, rearm: false, stick: true, fresh: 0, olderFailed: false};
let chatTerm = "";
let chatRaf = 0;
// 眼前那几块 {scroll, blocks}：眼前第一块和它下面两块（li、data-ids、上沿离消息区上沿多远）、记下时的 scrollTop
// （往上拼一页、图片晚到时把它们放回原处，见 restore）；lastTop：上一次看到（或这里设下）的 scrollTop，比它小才是往上滚了（见 noteView）
let anchor = null;
let lastTop = 0;
// 看到即已读（spec 5.3）：消息在消息流里露出一半以上、停留 1 秒、窗口在前台，就算看到，攒一批标已读（seen.js）。
// 每页一个 tracker 和一个观察器（init 里造）：块画出来就 observe、拿走就 unobserve，换会话、视图、组时 reset
let tracker = null;
let seen = null;
const blockHooks = {
  onBlockAdded: (li) => seen.observe(li),
  onBlockChanged: (li) => seen.observe(li),   // 标成已读（或被标回未读）：observe 按它现在的 data-unread 重新对一遍
  onBlockRemoved: (li) => seen.unobserve(li),
};
let openAll = false;  // 刚在列表里点了「全部」行、地址正要从会话回到 #records：这一次进「全部」的消息，不回列表（见 routeRecords）

/* ---------- 路由（app.js 调） ---------- */
// rest 是 #records/ 后面那段：空 = 全部，msg/<消息 id>，其余是会话 id（URI 编码）。moveFocus：从别处点进来的（不是刚打开页面）
export function routeRecords(rest, moveFocus = false) {
  closeMenu();
  if (rest.startsWith("msg/")) showMessage(decode(rest.slice(4)));
  else {
    const chat = decode(rest);
    select(chat, box.view);
    // 窄窗口：进会话、从列表点「全部」行，只见消息；别的回到 #records 的走法（浏览器返回、换组筛选、找不到通知那条）回列表
    setPane(chat || openAll ? "detail" : "list", moveFocus);
    openAll = false;
  }
  // 进来就读一次会话列表，不等下一次轮询：别的页上记录页是藏着的、轮询不读它，列表还是上次的（或还没有）；已经在读的（showMessage 换组那次）不重复读
  if (state.connected && !box.chatsBusy) loadChats();
}

const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

// 换会话或视图：清空重新读（读到之前列表是空的，不显示上一个会话的消息）。还在路上的旧请求作废（seq 变了），loading 一并清掉；
// 看到即已读也重来：没满 1 秒的、报过的都清掉。读到了停在最底（stick），「N 条新消息」清零
function select(chat, view) {
  Object.assign(box, {chat, view, items: [], hasMore: false, loaded: false, loading: false, error: "", focus: "", seek: "", rearm: false,
    stick: true, fresh: 0, olderFailed: false});
  anchor = null;
  lastTop = 0;
  box.seq++;
  tracker.reset();
  for (const radio of document.querySelectorAll("input[name=records-view]")) radio.checked = radio.value === view;
  renderHead();
  renderChats();
  renderList();
  if (state.connected) load();
}

// 通知点进来（#records/msg/<id>）：打开这条所在的会话（消息 id 是「会话 id:序号」），一页页往前读到它、滚过去、高亮（停够 1 秒自然标已读）；
// 地址换成这个会话的。筛着别的组时这条可能不在里面：组筛选回到「全部组」
function showMessage(id) {
  const cut = id.lastIndexOf(":");
  const chat = cut > 0 ? id.slice(0, cut) : "";
  history.replaceState(null, "", chat ? "#records/" + encodeURIComponent(chat) : "#records");
  setPane(chat ? "detail" : "list");
  if (box.group) {
    box.group = "";
    loadChats();
  }
  select(chat, "all");
  if (chat) Object.assign(box, {focus: id, seek: id});
  else toast(GONE);
}

// 窄窗口里列表和消息只显示一个：list 只见列表，detail 只见消息（顶栏左边「返回」回列表）；宽窗口两边都在，这个属性不起作用。
// moveFocus：焦点跟过去（列表藏起来了，焦点别留在看不见的地方）
const narrow = () => matchMedia("(max-width: 759px)").matches;
function setPane(pane, moveFocus = false) {
  byId("records-view").dataset.pane = pane;
  if (!moveFocus || !narrow()) return;
  (pane === "detail" ? byId("inbox-title") : byId("records-chats").querySelector('[aria-current="true"]'))?.focus();
}

/* ---------- 读数据 ---------- */
function inboxPath(before) {
  const q = new URLSearchParams({chat: box.chat, group: box.group, view: box.view, limit: String(PAGE)});
  if (before) q.set("before", String(before));
  return "inbox?" + q;
}

// 「只看有未读的」不带 unread=1、在 renderChats 里筛：打开着的会话读完了也要留在列表上
const chatsPath = () => "inbox-chats?" + new URLSearchParams({group: box.group});

// 一页可能多于 PAGE 条（同一秒的不拆开）。接口给的一页新的在前：翻过来；往前读（more）从已加载里最早那条的时间往前取，拼在上面
async function load(more = false) {
  const seq = more ? box.seq : ++box.seq;
  box.loading = true;
  syncMore();
  try {
    const r = await api(inboxPath(more ? box.items[0]?.timestamp : null));
    if (seq !== box.seq) return;
    const known = new Set(box.items.map((m) => m.id));
    const page = r.items.slice().reverse().filter((m) => !more || !known.has(m.id));
    box.items = more ? page.concat(box.items) : page;
    // 往前读的一页一条新的都没有：再读也一样，当作读到头（不然停在顶上会一直读、通知那条会一直找）
    Object.assign(box, {hasMore: Boolean(r.has_more) && (!more || page.length > 0), loaded: true, error: "", unread: r.unread ?? box.unread});
  } catch (error) {
    if (seq !== box.seq) return;
    if (more) {
      box.seek = "";  // 往前找通知那一条时读不下去了：不再接着找
      box.olderFailed = true;
      toast(error.message, "error");
    } else {
      box.error = error.message;  // 读不到就写在列表里，下一次轮询再试
    }
  } finally {
    if (seq === box.seq) {
      box.loading = false;
      renderHead();
      renderChats();
      renderList();
      if (box.loaded) seekPending();
      loadOlder();   // 读完还在顶上附近（不满一屏、拼进来的一页很短）：接着往前读
    }
  }
}

// 左栏的会话：进页面、换了组筛选、本地标了已读未读之后读一次；平时跟着 refresh 一起刷新
async function loadChats() {
  const seq = ++box.chatSeq;
  box.chatsBusy = true;
  try {
    const r = await api(chatsPath());
    if (seq !== box.chatSeq) return;
    box.chats = r.chats;
    box.unread = r.unread ?? box.unread;
  } catch {
    // 连不上时顶栏会说；还没读到过的，下一次轮询再读
  } finally {
    if (seq === box.chatSeq) {
      box.chatsBusy = false;
      renderHead();
      renderChats();
    }
  }
}

// 轮询时（收件箱写过一次、未读数或最新活动变了，或每 10 秒）把第一页和会话列表一起拿回来：消息合进已加载的，新的接在下面，已有的换成最新状态。
// 往上翻着（不在最底）的时候，接在最下面的新消息记进「N 条新消息」。
// 同一时间只有一个刷新在路上；回来时换了会话、视图，或本地又改过，这份就不用（signal 清空，下次轮询再拿）；只换了列表筛选的，只丢会话列表
async function refresh() {
  if (box.loading || !box.loaded || box.refreshing) return;
  const {seq, edits, chatSeq} = box;
  box.refreshing = true;
  let r, list;
  try {
    [r, list] = await Promise.all([api(inboxPath()), api(chatsPath())]);
  } catch {
    return;  // 连不上时顶栏会说，这里不再提示
  } finally {
    box.refreshing = false;
  }
  if (seq !== box.seq) return;
  // 往前读一页还在路上（回来会改 items），或本地又改过：这份不用，signal 清空，下一次轮询再拿（不然新消息要等 10 秒一次的兜底刷新）
  if (box.loading || edits !== box.edits || box.pending) {
    box.signal = "";
    return;
  }
  if (chatSeq === box.chatSeq) box.chats = list.chats;
  box.unread = r.unread ?? box.unread;
  const fresh = new Map(r.items.map((m) => [m.id, m]));
  const known = new Set(box.items.map((m) => m.id));
  const newest = box.items.at(-1)?.timestamp ?? -Infinity;
  const arrived = r.items.filter((m) => !known.has(m.id) && m.timestamp >= newest).length;  // 接在最下面的
  if (box.items.length && r.items.length && !box.items.some((m) => fresh.has(m.id))) {
    // 和已加载的接不上（来了一整页新的）：从头来，当作重新打开——眼前那块已经不在了，停在最底，不数「N 条新消息」
    Object.assign(box, {items: r.items.slice().reverse(), hasMore: Boolean(r.has_more), stick: true, fresh: 0});
  } else {
    // 这一页范围里、却不在结果里的：取消了收藏（收藏视图）
    const floor = r.has_more ? r.items.at(-1).timestamp : -Infinity;
    const gone = (m) => !fresh.has(m.id) && m.timestamp >= floor;
    box.items = box.items.map((m) => fresh.get(m.id) ?? (gone(m) && box.view === "starred" ? {...m, starred: false} : m))
      .concat(r.items.filter((m) => !known.has(m.id)))
      .sort((a, b) => a.timestamp - b.timestamp || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  }
  if (!box.stick) box.fresh += arrived;
  box.olderFailed = false;   // 连得上了：停在顶上附近的，往前读那一页再试
  renderHead();
  renderChats();
  renderList();
  loadOlder();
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
export function renderRecords() {
  if (!state.connected || !ready() || byId("records-view").hidden) return;
  // 筛着的组不在了（删了）：回「全部组」。连着两次才算，免得被保存前发出的那次轮询骗了
  if (box.group && !groups().some((g) => g.id === box.group)) {
    if (++box.missing >= 2) setGroup("");
  } else {
    box.missing = 0;
  }
  if (box.rearm) {
    box.rearm = false;
    rearmSeen();
  }
  renderHead();
  renderChats();
  if (!box.chats && !box.chatsBusy) loadChats();
  if (!box.loaded && !box.loading) return void load();
  renderList();
  // 有刷新在路上就等它回来再说（signal 不记，变化不会漏掉）
  if (box.refreshing || box.loading) return;
  // inbox_ver：后端每写一次收件箱就加 1。只看未读数的话，看到即已读和新消息撞在同一次轮询之间（标已读的、新来的个数一样）看不出变化，新消息要等兜底刷新
  const signal = JSON.stringify([state.view.inbox_ver, state.view.unread, state.view.monitor?.activity?.[0]]);
  if (signal !== box.signal || ++box.polls % 5 === 0) {
    box.signal = signal;
    refresh();
  }
}

/* ---------- 左栏：置顶「全部」+ 每个会话一行（64px 微信列表行） ---------- */
// 「全部组 ▾」选了组：会话列表和消息都只算这个组的；看着的会话不在这个组里就回「全部」
function setGroup(gid) {
  if (gid === box.group) return;
  box.group = gid;
  box.missing = 0;
  loadChats();
  const c = box.chats?.find((x) => x.id === box.chat);
  if (gid && c && !c.groups.includes(gid)) location.replace("#records");  // 筛选不进历史：按返回不会回到筛掉的会话
  else select(box.chat, box.view);
}

function setUnreadOnly(on) {
  box.unreadOnly = on;
  renderChats();
}

function renderChats() {
  const label = (groups().find((g) => g.id === box.group)?.name ?? "全部组") + (box.unreadOnly ? " · 有未读" : "");
  const filter = byId("chat-filter-label");
  if (filter.textContent !== label) filter.textContent = label;

  const list = box.chats ?? [];
  // 打开着的会话总是留着（读完了、名字不含搜的字也在），免得选中的行从眼前消失
  const keep = (c) => c.id === box.chat
    || ((!box.unreadOnly || c.unread > 0) && (!chatTerm || (c.name || c.id).toLowerCase().includes(chatTerm)));
  const rows = list.filter(keep).map(chatRow);
  if (!chatTerm || "全部".includes(chatTerm)) rows.unshift(allRow(list));
  if (!changed("records-chats", [rows, box.chat])) return;
  byId("records-chats").replaceChildren(...rows.map(rowNode));
}

// 会话行：最新一条的预览，群里写「发送人：内容」
const chatRow = (c) => ({chat: c.id, name: c.name || c.id, kind: c.kind === "filehelper" ? "filehelper" : "",
  sub: preview(c.last, c.kind === "group"), time: rowTime(c.timestamp), unread: c.unread});

// 「全部」行：列表里最新那个会话的最新一条，写「会话名：内容」；行尾是总未读数（筛着组就是这个组的）
function allRow(list) {
  const top = list[0];
  const sub = top ? `${top.name || top.id}：${preview(top.last, false)}` : !box.chats ? ""
    : groups().length ? "还没有抓到消息" : "先去「监控」新建监控组";
  return {chat: "", name: "全部", kind: "all", sub, time: top ? rowTime(top.timestamp) : "", unread: box.unread[box.group || "all"] ?? 0};
}

// 列表上的预览：链接写「[链接] 标题」，别的取第一行；withSender 时前面加「发送人：」（自己发的不加）
function preview(m, withSender) {
  if (!m) return "";
  const body = m.type === "link" && m.link?.title ? `[链接] ${m.link.title}` : (m.text || "").split("\n")[0];
  const who = m.sender?.name;
  return withSender && who && who !== "我" ? `${who}：${body}` : body;
}

// 列表上的时间（台北的日子）：今天写时分，昨天写「昨天」，今年更早写「月/日」，往年写「年/月/日」
function rowTime(ts) {
  const {date, time} = taipei(ts);
  const now = Date.now() / 1000;
  const today = taipei(now).date;
  if (date === today) return time;
  if (date === taipei(now - 86400).date) return "昨天";
  const [y, mo, d] = date.split("-");
  return `${y === today.slice(0, 4) ? "" : y + "/"}${Number(mo)}/${Number(d)}`;
}

// 一行：头像、名字、时间、预览、行尾未读数（>99 写 99+，不在头像上重复）。点了打开（链接换地址），右键出菜单（见 init）
function rowNode({chat, name, kind, sub, time, unread}) {
  const a = el("a", "row-button");
  a.href = chat ? "#records/" + encodeURIComponent(chat) : "#records";
  a.dataset.chat = chat;
  a.setAttribute("aria-current", chat === box.chat ? "true" : "false");

  const body = el("span", "wx-row-body");
  const top = el("span", "wx-row-top");
  top.append(el("span", "row-name", name));
  if (time) top.append(el("span", "wx-row-time", time));
  const bottom = el("span", "wx-row-bottom");
  bottom.append(el("span", "row-sub", sub));
  if (unread > 0) {
    const n = el("span", "wx-unread", unread > 99 ? "99+" : String(unread));
    n.setAttribute("aria-hidden", "true");
    bottom.append(n, el("span", "sr-only", `${unread} 条未读`));
  }
  body.append(top, bottom);
  a.append(avatarNode(name, kind), body);
  const li = el("li");
  li.append(a);
  return li;
}

// 右键会话：标为未读、标为已读、在监控里打开（所属的第一个组；没有组不出）、在联系人里查看；右键「全部」：全部标为已读
function openChatMenu(event) {
  const row = event.target.closest("[data-chat]");
  if (!row) return;
  event.preventDefault();
  const id = row.dataset.chat;
  const c = box.chats?.find((x) => x.id === id);
  const items = !id ? [{text: "全部标为已读", run: readGroup}] : [
    c?.last && {text: "标为未读", run: () => mark("inbox-unread", {ids: [c.last.id]}, (m) => m.id === c.last.id, false)},
    {text: "标为已读", run: () => mark("inbox-read", {chat: id}, (m) => m.chat?.id === id, true)},
    c?.groups?.length && {text: "在监控里打开", run: () => { location.hash = "#monitor/" + encodeURIComponent(c.groups[0]); }},
    {text: "在联系人里查看", run: () => { location.hash = "#contacts?chat=" + encodeURIComponent(id); }},
  ].filter(Boolean);
  // 键盘（菜单键、Shift+F10）打开的没有鼠标位置：放在这一行左下
  const r = row.getBoundingClientRect();
  openMenu(items, event.clientX || r.left + 12, event.clientY || r.bottom, {from: row, label: row.querySelector(".row-name")?.textContent});
}

// 「全部组 ▾」：选一个组（单选），下面「只看有未读的」（勾选）
function openFilterMenu(event) {
  const button = event.currentTarget;
  if (menuTrigger() === button) return closeMenu(true);
  const r = button.getBoundingClientRect();
  openMenu([
    {text: "全部组", role: "menuitemradio", checked: !box.group, run: () => setGroup("")},
    ...groups().map((g) => ({text: g.name, role: "menuitemradio", checked: box.group === g.id, run: () => setGroup(g.id)})),
    "-",
    {text: "只看有未读的", role: "menuitemcheckbox", checked: box.unreadOnly, run: () => setUnreadOnly(!box.unreadOnly)},
  ], r.left, r.bottom + 4, {trigger: button, label: "筛选会话"});
}

/* ---------- 右栏头部 ---------- */
function renderHead() {
  const c = box.chats?.find((x) => x.id === box.chat);
  const name = !box.chat ? "全部" : c?.name || box.items.find((m) => m.chat?.id === box.chat)?.chat?.name || box.chat;
  const title = byId("inbox-title");
  if (title.textContent !== name) title.textContent = name;
  // 窄栏状态变红的那个错误是这个会话的：在这里写明
  const err = recentError();
  const alert = byId("inbox-alert");
  alert.hidden = !box.chat || !err?.chat || err.chat !== name;
  const reason = alert.hidden ? "" : `出错了（${err.time}）：` + err.detail;
  if (alert.textContent !== reason) alert.textContent = reason;
  const sub = byId("records-sub");
  const where = headSub(c);
  if (sub.textContent !== where) sub.textContent = where;
  sub.hidden = !where;
  byId("records-read-all").disabled = !(box.chat ? c?.unread : box.unread[box.group || "all"]);
}

// 会话名后面的小字：所属的组 · 这些组发到哪些目的地（没有目的地写「仅记录」）；「全部」里筛着组时写这个组的，没有组不写
function headSub(c) {
  const ids = box.chat ? c?.groups ?? [] : box.group ? [box.group] : [];
  const mine = groups().filter((g) => ids.includes(g.id));
  if (!mine.length) return "";
  const dests = [...new Set(mine.flatMap((g) => g.destinations))]
    .map((id) => state.view.destinations?.find((d) => d.id === id)?.name).filter(Boolean);
  return mine.map((g) => g.name).join("、") + " · " + (dests.length ? dests.join("、") : "仅记录");
}

// 标已读、标未读（右键菜单、顶栏「全部标为已读」、看到即已读）：发出去，回来后已加载的里 hit 的那些跟着改，会话列表重读。
// 返回成没成；失败照旧弹错误提示
async function mark(path, payload, hit, read) {
  try {
    const r = await mutate(() => api(path, payload));
    box.unread = r.unread ?? box.unread;
    for (const m of box.items) if (hit(m)) m.read = read;
  } catch (error) {
    toast(error.message, "error");
    return false;
  }
  if (!read) tracker.hold(payload.ids);   // 主动标成未读的：别因为它还露在眼前，又被「看到即已读」标回去
  loadChats();
  renderHead();
  renderList();
  return true;
}

// 看到的一批（攒了 300ms）：走和右键「标为已读」同一条路，回来后这几条本地标已读（块的 data-unread 变 false，观察器跟着撤）、会话列表和角标落下来。
// 标失败了：tracker 已经当它们报过了，记下来，下一次轮询重新数（rearmSeen）；这期间换了会话（seq 变了）的不用，换会话时 tracker 已重来
async function markSeen(ids) {
  const {seq} = box;
  const sent = new Set(ids);
  if (!await mark("inbox-read", {ids}, (m) => sent.has(m.id), true) && seq === box.seq) box.rearm = true;
}

// 让 tracker 忘掉报过的（reset），再把露着的块对一遍（observe 会按它现在露不露出重新 visible），它们重新数 1 秒
function rearmSeen() {
  tracker.reset();
  for (const li of byId("inbox-list").querySelectorAll("li.msg")) seen.observe(li);
}

// 顶栏「全部标为已读」：看着一个会话时标这个会话的；「全部」里标筛着的组（全部组就是所有）
function readAll() {
  const {chat} = box;
  if (chat) mark("inbox-read", {chat}, (m) => m.chat?.id === chat, true);
  else readGroup();
}

// 「全部」的全部标为已读（顶栏、右键「全部」行）：筛着组只标这个组的，全部组就是所有
function readGroup() {
  const {group} = box;
  mark("inbox-read", {group: group || "all"}, (m) => !group || Boolean(m.groups?.includes(group)), true);
}

/* ---------- 消息流（怎么画在 stream.js） ---------- */
// 画完把眼前那块放回原处（在最底就贴到底）：上面拼进一页、下面来了新消息，眼前都不跳
function renderList() {
  const empty = byId("inbox-empty");
  empty.hidden = box.items.length > 0 || (!box.loaded && !box.error);
  const nextEmpty = empty.hidden ? "" : emptyText();
  if (empty.textContent !== nextEmpty) empty.textContent = nextEmpty;
  syncMore();
  renderStream(byId("inbox-list"), box.items, {mixed: !box.chat, scope: `${box.chat}\n${box.group}\n${box.view}`, focus: box.focus, onAction, ...blockHooks});
  keepView();
  syncFresh();
}

/* ---------- 滚动：停在最底跟着新消息，往上翻着不跳（底部「N 条新消息」），滚到顶往前读一页 ---------- */
// 位置都是这里自己补的（消息区 CSS 关了 overflow-anchor：WebKit 没有 scroll anchoring，两边一个样）。
// 消息区藏着（别的页、窄窗口里只见列表）时量不出位置，这几个都不动
const scrollArea = () => byId("inbox-scroll");

// 眼前第一块（底边在消息区上沿下面的第一块）和它下面两块：各自的 li、data-ids、上沿离消息区上沿多远，和这时的 scrollTop。
// 多记两块是因为眼前第一块可能被重画：一组跨在两页中间，往前读进来的几条并进这组；「全部」里一组来了补发，整块挪到最底
function firstInView() {
  const area = scrollArea();
  const top = area.getBoundingClientRect().top;
  const lis = [...byId("inbox-list").querySelectorAll("li.msg")];
  const i = lis.findIndex((x) => x.getBoundingClientRect().bottom > top);
  if (i < 0) return null;
  return {scroll: area.scrollTop, blocks: lis.slice(i, i + 3).map((li) => ({li, ids: li.dataset.ids, top: li.getBoundingClientRect().top - top}))};
}

// 记下之后上面的内容变了高（缩略图晚到、往上拼了一页、重画）：照人滚过的距离，记下的那块该在 top + (scroll − scrollTop)，
// 不在就是上面变了高，差多少补进 scrollTop。人自己滚的那段照旧（变高和往上滚落在同一帧也只补变高的那部分）。
// 对的是记下的几块里头一块还在原处的（同一个元素还在流里、data-ids 没变）：眼前第一块被重画了就用它下面那块
function restore(at) {
  const area = scrollArea();
  const b = at?.blocks.find((x) => x.li.isConnected && x.li.dataset.ids === x.ids);
  if (!b) return;
  const shift = b.li.getBoundingClientRect().top - area.getBoundingClientRect().top - (b.top + at.scroll - area.scrollTop);
  if (Math.abs(shift) >= 0.5) area.scrollTop += shift;
}

// 人自己滚了（或这里改了位置）之后：先把上面变高的补回去，再记下在不在最底、眼前第一块；回到最底「N 条新消息」就没了。
// 离开最底只认往上滚（补之前比）：贴到底之后、滚动事件来之前图片晚到把内容撑长了（离底远了，可人没往上滚），还算在最底，接着贴底
function noteView() {
  const area = scrollArea();
  if (!area.clientHeight) return;
  const scrolledUp = area.scrollTop < lastTop;
  restore(anchor);
  const atBottom = area.scrollHeight - area.scrollTop - area.clientHeight <= NEAR_BOTTOM;
  if (atBottom || scrolledUp) box.stick = atBottom;
  lastTop = area.scrollTop;
  anchor = firstInView();
  if (box.stick && box.fresh) {
    box.fresh = 0;
    syncFresh();
  }
}

// 内容变了之后（重画、往上拼了一页、图片晚到、消息区变了大小）：在最底就贴到底；往上翻着的，把眼前那块放回原处
function keepView() {
  const area = scrollArea();
  if (!area.clientHeight) return;
  if (box.stick) area.scrollTop = area.scrollHeight;
  else restore(anchor);
  lastTop = area.scrollTop;
  anchor = firstInView();
}

// 离顶不超过 200px（或内容不满一屏）、还有更早的、没在读：往前读一页。通知点进来正在往前找的那条自己一页页读；上次读失败了等下一次刷新成功
function loadOlder() {
  const area = scrollArea();
  if (area.clientHeight && area.scrollTop <= NEAR_TOP && box.loaded && box.hasMore && !box.loading && !box.seek && !box.olderFailed) load(true);
}

// 底部「N 条新消息」：往上翻着的时候新到的条数，没有就藏起来。焦点在它上面时它藏了：焦点放回消息区，别掉到页面最外面
function syncFresh() {
  const pill = byId("records-new");
  const text = box.fresh ? `${box.fresh} 条新消息` : "";
  const count = byId("records-new-count");
  if (count.textContent !== text) count.textContent = text;
  if (!box.fresh && document.activeElement === pill) scrollArea().focus({preventScroll: true});
  pill.hidden = !box.fresh;
}

// 点「N 条新消息」：平滑回到最底（到了 noteView 把它藏起来）
function toBottom() {
  const area = scrollArea();
  area.scrollTo({top: area.scrollHeight, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"});
}

// 工具条、右键菜单上点的：收藏（再点取消）；发到…、红感叹号（对话框在 stream.js，发的时候记本地改动，发完拿回带这次投递的结果）
function onAction(kind, block) {
  if (kind === "star") return setStar(block);
  if (kind === "send") {
    openSend(block, {mutate, onDone: () => {
      refresh();  // 正好有刷新在路上就等下一次轮询
      box.signal = "";
    }});
  }
}

function emptyText() {
  if (box.error) return `读不到记录：${box.error}`;
  if (!groups().length && !box.chat) return "还没有监控组。去「监控」新建监控组，选要盯的会话；之后抓到的消息都在这里。";
  if (box.view === "starred") return "还没有收藏的消息。鼠标移到消息上点「收藏」（或右键），就会出现在这里。";
  if (box.chat) return box.group ? "这个会话在筛着的组里没有消息。" : "这个会话里还没有消息。";
  return box.group ? "这个组还没有抓到消息。开始监控后，过了过滤的新消息会出现在这里。" : "还没有抓到消息。开始监控后，新消息会出现在这里。";
}

// 消息流顶上那行小字：正在往前读写「正在读更早的消息…」，读到头了写「没有更早的了」（这一行总占着位置，换字不挤动下面）
function syncMore() {
  const text = box.loaded && box.loading ? "正在读更早的消息…" : box.loaded && !box.hasMore && box.items.length ? "没有更早的了" : "";
  const edge = byId("inbox-older");
  if (edge.textContent !== text) edge.textContent = text;
}

async function setStar(block) {
  const ids = new Set(block.parts.map((m) => m.id));
  const on = !block.parts.some((m) => m.starred);
  try {
    await mutate(async () => {
      for (const id of ids) await api("inbox-star", {id, on});
    });
    for (const m of box.items) if (ids.has(m.id)) m.starred = on;
    renderList();
    toast(on ? "已收藏，「收藏」里能找到。记录不会自动清掉它（存下的 JSON 照样按日期清）。" : "已取消收藏。");
  } catch (error) {
    toast(error.message, "error");
  }
}

const blockOf = (id) => [...byId("inbox-list").querySelectorAll("li.msg")].find((li) => li.dataset.ids.split(" ").includes(id));

// 通知点进来的那条：在已加载的里就滚到视口中间（露着满 1 秒就是看到了，自然标已读）；还有更早的就接着往前读一页（拼在上面，找的时候停在最底，
// 拼进来的那些不会露出来被标已读）；读到头也没有就是已经清理了，说一声、回「全部」。往前读的时候人走开了（换了页、换了地址）就不找了：不再跳地址
function seekPending() {
  const id = box.seek;
  if (!id) return;
  if (byId("records-view").hidden || location.hash !== "#records/" + encodeURIComponent(box.chat)) {
    box.seek = "";
    return;
  }
  const li = blockOf(id);
  if (li) {
    box.seek = "";
    centerIn(scrollArea(), li);
    noteView();   // 位置是这里定的：在不在最底、眼前那块按现在的算，别等滚动事件
  } else if (box.hasMore) {
    load(true);
  } else {
    Object.assign(box, {seek: "", focus: ""});
    toast(GONE);
    location.replace("#records");
  }
}

export function init() {
  for (const radio of document.querySelectorAll("input[name=records-view]")) {
    radio.addEventListener("change", () => select(box.chat, radio.value));
  }
  byId("records-search").addEventListener("input", (event) => {
    const val = event.target.value.trim().toLowerCase();
    if (chatRaf) cancelAnimationFrame(chatRaf);
    chatRaf = requestAnimationFrame(() => {
      chatRaf = 0;
      chatTerm = val;
      renderChats();
    });
  });
  byId("chat-filter").addEventListener("click", openFilterMenu);
  const list = byId("records-chats");
  list.addEventListener("click", (event) => {
    const row = event.target.closest("[data-chat]");
    if (!row || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    // 「全部」行：地址要从会话回到 #records 的记一下（见 routeRecords）；地址不变的没有 hashchange，这里直接进消息
    openAll = !row.dataset.chat && location.hash !== "#records";
    setPane("detail", true);
  });
  list.addEventListener("contextmenu", openChatMenu);
  byId("records-back").addEventListener("click", () => setPane("list", true));
  // 看到即已读：窗口在前台才标；回到前台（切回来、点回窗口）时，满了 1 秒等着的那些这时报
  tracker = createSeenTracker({isActive: () => document.visibilityState === "visible" && document.hasFocus(), onSeen: markSeen});
  seen = watchSeen(scrollArea(), tracker);
  document.addEventListener("visibilitychange", () => tracker.resume());
  window.addEventListener("focus", () => tracker.resume());
  // 滚动：记下位置、到顶附近往前读；内容或消息区变了大小（图片晚到、窗口变了、窄窗口里从列表回到消息）：在最底贴到底，不然眼前那块不动
  scrollArea().addEventListener("scroll", () => {
    noteView();
    loadOlder();
  }, {passive: true});
  const resized = new ResizeObserver(() => {
    keepView();
    loadOlder();
  });
  resized.observe(byId("inbox-list"));
  resized.observe(scrollArea());
  // 缩略图、表情加载完（load 不冒泡，在捕获阶段接）：当场补位置。这里比通知那条的 centerIn 先注册、先跑，
  // 它再重新居中只是纯滚动，noteView 不会把同一段变高补第二遍
  scrollArea().addEventListener("load", () => keepView(), true);
  byId("records-new").addEventListener("click", toBottom);
  byId("records-read-all").addEventListener("click", readAll);
  initSend();
}
