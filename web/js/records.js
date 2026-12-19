// 监控页右边的消息流（第一阶段的记录页搬来，左栏在 monitor.js）：选中的组（或「全部」）收进来的消息，同微信：旧的在上、新的在下，
// 打开停在最底，滚到顶往前读一页。怎么画在 stream.js。顶栏：组名、「N 个会话 · 发到…」、「全部会话 ▾」筛会话、「全部 / 收藏」、全部标为已读、齿轮。
// 地址由 monitor.js 解析后交给 showStream：#monitor（全部）、#monitor/<组 id>，筛会话加 ?chat=<会话 id>；#monitor/msg/<消息 id>（通知点进来，打开「全部」筛到它的会话、滚到它）
import {byId, el, toast, api, state, groups, ready, recentError, centerIn, avatarNode, setLocal} from "./core.js";
import {chatName, onSessionsLoaded} from "./sessions.js";
import {openMenu, closeMenu, menuTrigger} from "./menu.js";
import {renderStream, openSend, initSend} from "./stream.js";
import {createSeenTracker, watchSeen} from "./seen.js";

const PAGE = 50;
const GONE = "这条消息已经不在监控记录里了";
const SEEN_FAILS = 3;     // 看到即已读连着失败几次就停下（spec 10.3）
const NEAR_BOTTOM = 48;   // 离底不超过一行（48px）就算在最底：来了新消息跟着到底
const NEAR_TOP = 200;     // 离顶不超过 200px：往前读一页
// 当前看的：group 空串 = 「全部」（所有组收进来的），否则是这个组；chat 空串 = 不筛会话；view 是「全部 / 收藏」；
// items 是已加载的消息（旧的在前）；seq 防止换了组、会话、视图后旧请求的结果画上来；gen 每换一次范围（或收起）加 1，「全部会话 ▾」读回来时看它还是不是这一次
// edits / pending：本地改动（标已读、标未读、收藏、手动发）的次数和还没回来的个数。刷新和它们重叠过，回来的那份可能是旧的，丢掉
// chats：「全部会话 ▾」读到的这个组的会话（null = 还没读：打开下拉时才读）；chatSeq 让换了范围之后还在路上的那次作废。
// focus 是高亮的那条，seek 是通知点进来、还在往前找的那条；rearm：看到的一批没标成（请求失败），下一次轮询让露着的块重新数 1 秒（见 markSeen）
// stick：人在消息流最底（来了新消息跟着到底）；fresh：往上翻着的时候新到的条数（底部「N 条新消息」）；olderFailed：往前读一页失败了，下一次刷新成功之前不自己再读。
// unread 是页面自己记的各组未读数（读消息、标已读未读的回复里带的）；signal：页面知道的 [inbox_rev, 总未读数]（null = 下一次轮询一定刷新）；polls、polledView：数轮询（见 renderRecords）。
// seenFails：看到即已读连着失败了几次，到 SEEN_FAILS 就停下自动标；unsent：停下之后没标成的（最后失败的那批、停着时看到的），点「重试」马上发
const box = {group: "", chat: "", view: "all", items: [], hasMore: false, loaded: false, loading: false, error: "",
  unread: {all: 0}, seq: 0, gen: 0, edits: 0, pending: 0, refreshing: false, polls: 0, signal: null, polledView: null, focus: "", seek: "",
  chats: null, chatSeq: 0, rearm: false, stick: true, fresh: 0, olderFailed: false, seenFails: 0, unsent: new Set()};
let active = false;   // 消息流显示着（showStream 之后、hideStream 之前）
let patched = () => {};   // 标完已读未读之后叫一声，带回复里的各组未读数：左栏就地改数（monitor.js 的 patchUnread，app.js 接上）
let unfiltering = () => {};   // 「全部会话 ▾」选回「全部会话」、地址要换之前叫一声：窄窗口里留在消息里（monitor.js 的 keepStream，app.js 接上）
// 眼前那几块 {scroll, blocks}：眼前第一块和它下面两块（li、data-ids、上沿离消息区上沿多远）、记下时的 scrollTop
// （往上拼一页、图片晚到时把它们放回原处，见 restore）；lastTop：上一次看到（或这里设下）的 scrollTop，比它小才是往上滚了（见 noteView）
let anchor = null;
let lastTop = 0;
// 看到即已读（spec 5.3）：消息在消息流里露出一半以上、停留 1 秒、窗口在前台，就算看到，攒一批标已读（seen.js）。
// 一个 tracker 和一个观察器（init 里造）：块画出来就 observe、拿走就 unobserve，换组、会话、视图时 reset
let tracker = null;
let seen = null;
const blockHooks = {
  onBlockAdded: (li) => seen.observe(li),
  onBlockChanged: (li) => seen.observe(li),   // 标成已读（或被标回未读）：observe 按它现在的 data-unread 重新对一遍
  onBlockRemoved: (li) => seen.unobserve(li),
};

/* ---------- 显示、收起（monitor.js 的路由调） ---------- */
// group：组 id，空串是「全部」；chat：筛到的会话 id，空串是不筛；msg：通知点进来的那条消息 id（有它就打开「全部」、筛到它的会话，group、chat 不看）。
// 每次都从头读（同第一阶段换会话）：回到消息停在最底
export function showStream({group = "", chat = "", msg = ""} = {}) {
  closeMenu();
  active = true;
  byId("monitor-stream").hidden = false;
  if (msg) return showMessage(msg);
  select(group, chat, box.view);
}

// 换成组设置、引导，或离开监控页：在路上的请求作废，通知那条不再找，看到即已读的计时都丢掉
export function hideStream() {
  byId("monitor-stream").hidden = true;
  if (!active) return;
  closeMenu();
  active = false;
  Object.assign(box, {loading: false, seek: "", rearm: false});
  box.seq++;
  box.gen++;
  tracker.reset();
}

// 通知点进来（#monitor/msg/<id>）：一条消息可能同时在好几个组里，打开「全部」、筛到它所在的会话（消息 id 是「会话 id:序号」），
// 一页页往前读到它、滚过去、高亮（停够 1 秒自然标已读）；地址换成 #monitor?chat=<会话 id>
function showMessage(id) {
  const cut = id.lastIndexOf(":");
  const chat = cut > 0 ? id.slice(0, cut) : "";
  history.replaceState(null, "", chat ? "#monitor?chat=" + encodeURIComponent(chat) : "#monitor");
  select("", chat, "all");
  if (chat) Object.assign(box, {focus: id, seek: id});
  else toast(GONE);
}

// 换组、会话或视图：清空重新读（读到之前列表是空的，不显示上一个的消息）。还在路上的旧请求作废（seq 变了），loading 一并清掉；
// 看到即已读也重来：没满 1 秒的、报过的都清掉，连着失败停下了的也恢复（spec 10.3）。读到了停在最底（stick），「N 条新消息」清零
function select(group, chat, view) {
  Object.assign(box, {group, chat, view, items: [], hasMore: false, loaded: false, loading: false, error: "", focus: "", seek: "", rearm: false,
    stick: true, fresh: 0, olderFailed: false, chats: null, seenFails: 0});
  box.unsent.clear();
  anchor = null;
  lastTop = 0;
  box.seq++;
  box.gen++;
  box.chatSeq++;
  tracker.reset();
  for (const radio of document.querySelectorAll("input[name=records-view]")) radio.checked = radio.value === view;
  renderHead();
  renderList();
  if (state.connected) load();
}

/* ---------- 读数据 ---------- */
function inboxPath(before) {
  const q = new URLSearchParams({chat: box.chat, group: box.group, view: box.view, limit: String(PAGE)});
  if (before) q.set("before", String(before));
  return "inbox?" + q;
}

// 一页可能多于 PAGE 条（同一秒的不拆开）。接口给的一页新的在前：翻过来；往前读（more）从已加载里最早那条的时间往前取，拼在上面
async function load(more = false) {
  const seq = more ? box.seq : ++box.seq;
  const rev = state.view.inbox_rev;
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
    if (!more) Object.assign(box, {signal: [rev, box.unread.all], polls: 0});   // 刚读的第一页就是最新的：下一次轮询照常比
  } catch (error) {
    if (seq !== box.seq) return;
    if (more) {
      box.seek = "";  // 往前找通知那一条时读不下去了：不再接着找
      box.olderFailed = true;
      toast(error.message, "error");
    } else {
      box.error = error.message;  // 读不到就写在消息区里，下一次轮询再试
    }
  } finally {
    if (seq === box.seq) {
      box.loading = false;
      renderHead();
      renderList();
      if (box.loaded) seekPending();
      loadOlder();   // 读完还在顶上附近（不满一屏、拼进来的一页很短）：接着往前读
    }
  }
}

// 「全部会话 ▾」的会话（这个组的，「全部」里是所有收进过消息的）：打开下拉时读；开着的时候刷新了、或标了已读未读又没法就地改（见 syncChats），再读一次改下拉里的数
async function loadChats() {
  const seq = ++box.chatSeq;
  try {
    const r = await api("inbox-chats?" + new URLSearchParams({group: box.group}));
    if (seq !== box.chatSeq) return null;
    box.chats = r.chats;
    return r.chats;
  } catch (error) {
    if (seq === box.chatSeq) toast(error.message, "error");
    return null;
  }
}

// 轮询时（收进了新消息、别处改了已读，或每 5 次轮询，见 renderRecords）把第一页拿回来：消息合进已加载的，新的接在下面，已有的换成最新状态。
// 往上翻着（不在最底）的时候，接在最下面的新消息记进「N 条新消息」。
// 同一时间只有一个刷新在路上；回来时换了组、会话、视图，或本地又改过，这份就不用（signal 清空，下次轮询再拿）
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
  if (seq !== box.seq) return;
  // 往前读一页还在路上（回来会改 items），或本地又改过：这份不用，signal 清空，下一次轮询再拿（不然新消息要等兜底刷新）
  if (box.loading || edits !== box.edits || box.pending) {
    box.signal = null;
    return;
  }
  box.unread = r.unread ?? box.unread;
  if (box.signal) box.signal = [box.signal[0], box.unread.all];   // 总数以这份为准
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
  renderList();
  loadOlder();
  syncChatMenu();   // 左栏的组摘要由 monitor.js 按同样的三种情况自己重读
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
  if (!active || !state.connected || !ready() || byId("monitor-view").hidden) return;
  if (box.rearm) {
    box.rearm = false;
    rearmSeen();
  }
  renderHead();
  if (!box.loaded && !box.loading) return void load();
  renderList();
  // 有刷新在路上就等它回来再说（signal 不记，变化不会漏掉）
  if (box.refreshing || box.loading) return;
  // 信号是 [inbox_rev, unread]（spec 10.2），和页面知道的比：inbox_rev 只在收进新消息、消息进了新的组时变（标已读、标未读、收藏不动它）；
  // 总未读数页面自己标完已读就记成回复里的（见 mark），对不上是别处改了已读。再加每 5 次轮询兜底一次（投递结果、收藏靠它）。
  // inbox_ver 每写一次库都变（自己标已读也变），不再用它。轮询每次换一个新的 state.view，换了才算一次轮询（别的时候也会来画）
  const polled = state.view !== box.polledView;
  box.polledView = state.view;
  const signal = [state.view.inbox_rev, Number(state.view.unread)];
  if (!box.signal || signal[0] !== box.signal[0] || signal[1] !== box.signal[1] || (polled && ++box.polls >= 5)) {
    Object.assign(box, {signal, polls: 0});
    refresh();
  }
}

/* ---------- 顶栏 ---------- */
// 筛到的会话的名字：下拉读到的、已加载的消息里的、会话列表里的，都没有就是会话 id
const chatLabel = () => box.chats?.find((c) => c.id === box.chat)?.name || box.items.find((m) => m.chat?.id === box.chat)?.chat?.name
  || chatName(box.chat) || box.chat;

function renderHead() {
  const g = groups().find((x) => x.id === box.group);
  setText(byId("monitor-title"), box.group ? g?.name ?? "" : "全部");
  const sub = byId("monitor-sub");
  const where = headSub(g);
  setText(sub, where);
  sub.hidden = !where;
  setText(byId("monitor-chat-filter-label"), box.chat ? chatLabel() : "全部会话");
  // 齿轮去这个组的设置；「全部」没有
  const gear = byId("monitor-gear");
  gear.hidden = !box.group;
  const to = box.group ? `#monitor/${encodeURIComponent(box.group)}/settings` : "#monitor";
  if (gear.getAttribute("href") !== to) gear.setAttribute("href", to);
  // 组暂停了：顶上一条细提示和「开始监控」（按钮在 monitor.js 里接）
  byId("monitor-paused").hidden = !(g && !g.running);
  // 看到即已读连着失败停下了：一行「标已读失败，已暂停自动标记」和「重试」
  byId("monitor-seen-paused").hidden = box.seenFails < SEEN_FAILS;
  // 窄栏状态变红的那个错误是这个组的（筛着会话的，是这个会话的）：在这里写明，同组设置顶栏的那句
  const err = recentError();
  const mine = Boolean(err) && (box.chat ? Boolean(err.chat) && err.chat === chatLabel() : Boolean(box.group) && err.group === box.group);
  const alert = byId("inbox-alert");
  alert.hidden = !mine;
  setText(alert, mine ? `出错了（${err.time}）：` + (err.chat ? `${err.chat} · ` : "") + err.detail : "");
  // 「全部标为已读」：知道这个范围里一条未读都没有才灰掉（筛着会话、下拉还没读过的不知道，照样能点）
  const left = box.chat ? box.chats?.find((c) => c.id === box.chat)?.unread : box.unread[box.group || "all"];
  byId("records-read-all").disabled = left === 0;
}

const setText = (node, text) => {
  if (node.textContent !== text) node.textContent = text;
};

// 标题后面的小字：「N 个会话 · 发到 目的地、目的地」，组没有目的地写「N 个会话 · 不转发」；「全部」是所有组合起来（会话、目的地去重）
function headSub(g) {
  const mine = box.group ? (g ? [g] : []) : groups();
  if (!mine.length) return "";
  const chats = new Set(mine.flatMap((x) => x.chats ?? []));
  const dests = [...new Set(mine.flatMap((x) => x.destinations ?? []))]
    .map((id) => state.view.destinations?.find((d) => d.id === id)?.name).filter(Boolean);
  return `${chats.size} 个会话 · ` + (dests.length ? "发到 " + dests.join("、") : "不转发");
}

/* ---------- 「全部会话 ▾」：只看一个会话（地址加 ?chat=，不进浏览器历史） ---------- */
const unreadNode = (n) => {
  const badge = el("span", "wx-unread", n > 99 ? "99+" : String(n));
  badge.setAttribute("aria-label", `${n} 条未读`);
  return badge;
};

async function openChatFilter(event) {
  const button = event.currentTarget;
  if (menuTrigger() === button) return closeMenu(true);
  const {gen} = box;
  const chats = await loadChats();
  if (!chats || gen !== box.gen || !active) return;   // 读的时候换了组、会话，或走开了：不开
  renderHead();
  const item = (id, name, kind, unread) => ({text: name, role: "menuitemradio", checked: box.chat === id, key: id,
    lead: avatarNode(name, kind, {small: true, id}), trail: unread > 0 ? unreadNode(unread) : null, run: () => setChat(id)});
  const items = [item("", "全部会话", "all", 0),
    ...chats.map((c) => item(c.id, c.name || c.id, c.kind === "filehelper" ? "filehelper" : "", c.unread))];
  const r = button.getBoundingClientRect();
  openMenu(items, r.left, r.bottom + 4, {trigger: button, label: "筛选会话"});
}

// 选一个会话（空串 = 全部会话）：换地址，不留在历史里（同第一阶段的筛选），换完 monitor.js 的路由再来 showStream
function setChat(chat) {
  const to = (box.group ? "#monitor/" + encodeURIComponent(box.group) : "#monitor") + (chat ? "?chat=" + encodeURIComponent(chat) : "");
  if (to === location.hash) return;
  if (!chat) unfiltering();   // 「全部」里清掉筛选换成 #monitor：窄窗口里那个地址平时停在列表，这一次要留在消息里
  location.replace(to);
}

// 下拉开着的时候刷新了（或标了已读未读又没法就地改）：重读这个组的会话，就地改下拉里的未读数
async function syncChatMenu() {
  const button = byId("monitor-chat-filter");
  if (menuTrigger() !== button) return;
  const chats = await loadChats();
  if (chats && menuTrigger() === button) paintChatMenu(chats);
}

// 开着的下拉里各会话的未读数换成 chats 里的
function paintChatMenu(chats) {
  for (const item of document.querySelectorAll(".wx-menu [data-key]")) {
    const c = item.dataset.key && chats.find((x) => x.id === item.dataset.key);
    if (!c) continue;
    const old = item.querySelector(".wx-unread");
    if (c.unread > 0) old ? old.replaceWith(unreadNode(c.unread)) : item.append(unreadNode(c.unread));
    else old?.remove();
  }
}

// 标完已读未读，「全部会话 ▾」里的数（Ruling F）：回复的 chat_unread 是这几个会话在所有组里的未读，「全部」里正好就是下拉的数，就地改；
// 组里下拉按这个组算，对不上；按组标的回复是空的（碰到的会话太多）：这两种下拉开着就重读一次，关着的丢掉旧的（下次打开本来就读）
function syncChats(chatUnread) {
  const touched = Object.entries(chatUnread ?? {});
  if (!box.group && touched.length) {
    if (!box.chats) return;
    for (const [id, n] of touched) {
      const c = box.chats.find((x) => x.id === id);
      if (c && Number.isInteger(n)) c.unread = n;
    }
    if (menuTrigger() === byId("monitor-chat-filter")) paintChatMenu(box.chats);
    return;
  }
  box.chats = null;
  syncChatMenu();
}

/* ---------- 「⋯」：顶栏窄到放不下「全部 / 收藏」时（style.css 的容器查询）收在这里 ---------- */
function openMoreMenu(event) {
  const button = event.currentTarget;
  if (menuTrigger() === button) return closeMenu(true);
  const item = (value, text) => ({text, role: "menuitemradio", checked: box.view === value, run: () => {
    if (value !== box.view) select(box.group, box.chat, value);
  }});
  const r = button.getBoundingClientRect();
  openMenu([item("all", "全部"), item("starred", "收藏")], r.left, r.bottom + 4, {trigger: button, label: "显示哪些消息"});
}

/* ---------- 标已读、标未读 ---------- */
// 右键消息「标为未读」、顶栏「全部标为已读」、左栏右键「全部标为已读」、看到即已读：发出去，回来后已加载的里 hit 的那些跟着改。
// 不重读组摘要、会话汇总（spec 10.2）：回复里的 unread（各组未读数）就地改左栏，chat_unread 改「全部会话 ▾」里的数（见 syncChats）；
// 总数记成页面自己知道的（signal 里的，也写进状态里的 unread：和它同时在路上的那次轮询带回来的旧数，不算「别处改了已读」）。
// seen：看到即已读发的；别的（手动标的）成功一次，看到即已读的失败计数清零、停着的恢复（spec 10.3，见 seenOk）。返回成没成；失败照旧弹错误提示
async function mark(path, payload, hit, read, seen = false) {
  let r;
  try {
    r = await mutate(() => api(path, payload));
  } catch (error) {
    toast(error.message, "error");
    return false;
  }
  if (r.unread) {
    box.unread = r.unread;
    if (Number.isInteger(r.unread.all)) {
      setLocal("unread", r.unread.all);
      if (box.signal) box.signal = [box.signal[0], r.unread.all];
    }
  }
  for (const m of box.items) if (hit(m)) m.read = read;
  if (!seen) seenOk();   // 先恢复（它会让 tracker 重来），再记下刚标成未读的
  if (!read) tracker.hold(payload.ids);   // 主动标成未读的：别因为它还露在眼前，又被「看到即已读」标回去
  patched(r.unread);
  syncChats(r.chat_unread);
  renderHead();
  renderList();
  return true;
}

// 看到的一批（攒了 300ms）：走和顶栏「全部标为已读」同一条路，回来后这几条本地标已读（块的 data-unread 变 false，观察器跟着撤）、左栏和角标落下来。
// 标失败了：tracker 已经当它们报过了，记下来，下一次轮询重新数（rearmSeen）；这期间换了范围（seq 变了）的不用，换范围时 tracker 已重来。
// 连着失败 3 次就停下（spec 10.3）：不再重新数，顶上出「标已读失败，已暂停自动标记」和「重试」；停着的时候看到的也先记着，点「重试」一起发
async function markSeen(ids) {
  if (box.seenFails >= SEEN_FAILS) {
    for (const id of ids) box.unsent.add(id);
    return;
  }
  const {seq} = box;
  const sent = new Set(ids);
  const ok = await mark("inbox-read", {ids}, (m) => sent.has(m.id), true, true);
  if (seq !== box.seq) return;
  if (ok) {
    seenOk();   // 停下之前就发出去、停下之后才回来的那批成功了：服务好了，照样恢复，没标成的跟着发
  } else if (++box.seenFails >= SEEN_FAILS) {
    for (const id of ids) box.unsent.add(id);
    renderHead();
  } else {
    box.rearm = true;
  }
}

// 标成功了一次（手动标的，或看到即已读的）：失败计数清零；已经停下的恢复
function seenOk() {
  if (box.seenFails >= SEEN_FAILS) resumeSeen();
  else box.seenFails = 0;
}

// 恢复看到即已读（点了「重试」、标成功了一次）：计数清零、提示收起，露着的块重新数 1 秒；
// 停下之后没标成的（最后失败的那批、停着时看到的）马上发一次，不等它们再露 1 秒（已经挪开看不见的也不丢）
function resumeSeen() {
  const ids = [...box.unsent];
  Object.assign(box, {seenFails: 0, rearm: false});
  box.unsent.clear();
  renderHead();
  rearmSeen();
  if (ids.length) markSeen(ids);
}

// 让 tracker 忘掉报过的（reset），再把露着的块对一遍（observe 会按它现在露不露出重新 visible），它们重新数 1 秒
function rearmSeen() {
  tracker.reset();
  for (const li of byId("inbox-list").querySelectorAll("li.msg")) seen.observe(li);
}

// 顶栏「全部标为已读」：标看着的范围——筛了会话的标这个会话，组里标这个组，「全部」标所有
function readAll() {
  const {chat} = box;
  if (chat) mark("inbox-read", {chat}, (m) => m.chat?.id === chat, true);
  else readGroup(box.group);
}

// 一个组（空串是「全部」）全部标为已读：顶栏、左栏右键都走这里（monitor.js 调），已加载的消息跟着改
export function readGroup(gid) {
  return mark("inbox-read", {group: gid || "all"}, (m) => !gid || Boolean(m.groups?.includes(gid)), true);
}

/* ---------- 消息流（怎么画在 stream.js） ---------- */
// 画完把眼前那块放回原处（在最底就贴到底）：上面拼进一页、下面来了新消息，眼前都不跳
function renderList() {
  const empty = byId("inbox-empty");
  empty.hidden = box.items.length > 0 || (!box.loaded && !box.error);
  setText(empty, empty.hidden ? "" : emptyText());
  syncMore();
  renderStream(byId("inbox-list"), box.items, {mixed: !box.chat, scope: `${box.group}\n${box.chat}\n${box.view}`, focus: box.focus, onAction, ...blockHooks});
  keepView();
  syncFresh();
}

/* ---------- 滚动：停在最底跟着新消息，往上翻着不跳（底部「N 条新消息」），滚到顶往前读一页 ---------- */
// 位置都是这里自己补的（消息区 CSS 关了 overflow-anchor：WebKit 没有 scroll anchoring，两边一个样）。
// 消息区藏着（别的页、窄窗口里只见列表、组设置开着）时量不出位置，这几个都不动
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
  setText(byId("records-new-count"), box.fresh ? `${box.fresh} 条新消息` : "");
  if (!box.fresh && document.activeElement === pill) scrollArea().focus({preventScroll: true});
  pill.hidden = !box.fresh;
}

// 点「N 条新消息」：平滑回到最底（到了 noteView 把它藏起来）
function toBottom() {
  const area = scrollArea();
  area.scrollTo({top: area.scrollHeight, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"});
}

// 工具条、右键菜单上点的：收藏（再点取消）；发到…、红感叹号（对话框在 stream.js，发的时候记本地改动，发完拿回带这次投递的结果）；
// 右键「标为未读」（读过的块才有）：把这一块标回未读
function onAction(kind, block) {
  if (kind === "star") return setStar(block);
  if (kind === "unread") {
    const ids = block.parts.map((m) => m.id);
    return mark("inbox-unread", {ids}, (m) => ids.includes(m.id), false);
  }
  if (kind === "send") {
    openSend(block, {mutate, onDone: () => {
      refresh();  // 正好有刷新在路上就等下一次轮询
      box.signal = null;
    }});
  }
}

function emptyText() {
  if (box.error) return `读不到监控记录：${box.error}`;
  if (box.view === "starred") return "还没有收藏的消息。鼠标移到消息上点「收藏」（或右键），就会出现在这里。";
  if (box.chat) return box.group ? "这个会话在这个组里还没有消息。" : "这个会话里还没有消息。";
  if (box.group) return "还没收进消息。要以前的，到组设置里『提取历史』。";
  return "还没有抓到消息。开始监控后，新消息会出现在这里。";
}

// 消息流顶上那行小字：正在往前读写「正在读更早的消息…」，读到头了写「没有更早的了」（这一行总占着位置，换字不挤动下面）
function syncMore() {
  setText(byId("inbox-older"), box.loaded && box.loading ? "正在读更早的消息…" : box.loaded && !box.hasMore && box.items.length ? "没有更早的了" : "");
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
    toast(on ? "已收藏，「收藏」里能找到。监控记录不会自动清掉它（存下的 JSON 照样按日期清）。" : "已取消收藏。");
  } catch (error) {
    toast(error.message, "error");
  }
}

const blockOf = (id) => [...byId("inbox-list").querySelectorAll("li.msg")].find((li) => li.dataset.ids.split(" ").includes(id));

// 通知点进来的那条：在已加载的里就滚到视口中间（露着满 1 秒就是看到了，自然标已读）；还有更早的就接着往前读一页（拼在上面，找的时候停在最底，
// 拼进来的那些不会露出来被标已读）；读到头也没有就是过了保留期被清掉了：说一声，停在这个会话最新处（地址不动）。
// 往前读的时候人走开了（换了组、会话、页）就不找了
function seekPending() {
  const id = box.seek;
  if (!id) return;
  if (!active || byId("monitor-view").hidden || location.hash !== "#monitor?chat=" + encodeURIComponent(box.chat)) {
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
    renderList();
  }
}

// marked：标完已读未读之后调，带回复里的各组未读数（左栏就地改数）；unfiltered：「全部会话 ▾」选回「全部会话」、换地址之前调
export function init({marked, unfiltered} = {}) {
  if (marked) patched = marked;
  if (unfiltered) unfiltering = unfiltered;
  for (const radio of document.querySelectorAll("input[name=records-view]")) {
    radio.addEventListener("change", () => select(box.group, box.chat, radio.value));
  }
  byId("monitor-chat-filter").addEventListener("click", openChatFilter);
  byId("monitor-more").addEventListener("click", openMoreMenu);
  byId("monitor-seen-retry").addEventListener("click", resumeSeen);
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
  // 会话列表和自己是谁（/api/me）读完了：当场重画，自己发的换到右边、用上自己的头像，筛着的会话换成名字
  // （不等下一次轮询；消息流藏着的时候不画，显示出来时 renderRecords 会画）
  onSessionsLoaded(() => {
    if (!active || byId("monitor-view").hidden) return;
    renderHead();
    if (box.loaded) renderList();
  });
  byId("records-new").addEventListener("click", toBottom);
  byId("records-read-all").addEventListener("click", readAll);
  initSend();
}
