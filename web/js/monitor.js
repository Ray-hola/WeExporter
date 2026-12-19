// 监控页（地址 #monitor、#monitor/<组 id>、#monitor/<组 id>/settings、#monitor/new、#monitor/msg/<消息 id>；筛会话加 ?chat=<会话 id>）：
// 左边置顶「全部」+ 每个监控组一行（/api/inbox-groups 的最新一条、未读数），右键菜单、搜索；右边三块换着显示：
// 组（或「全部」）收进来的消息流（records.js）、齿轮后面的组设置（group-editor.js，提取历史的进度行在 backfill.js）、一个组都没有时的引导。
// 窄窗口（宽度 < 760px）里列表、消息、设置三层只显示一个：#monitor-view 上的 data-pane="list|stream|settings"，每层顶栏左边「返回」回上一层（样式在 style.css 末尾）
import {byId, el, toast, api, changed, state, groups, render, setLocal, avatarNode, taipei, recentError} from "./core.js";
import {openEditor, closeEditor} from "./group-editor.js";
import {setBackfillGroup} from "./backfill.js";
import {showStream, hideStream, readGroup} from "./records.js";
import {openMenu, closeMenu} from "./menu.js";
import {keyedRows} from "./keyed.js";

let sel = "";        // 地址里的组：空 = 「全部」，"new" = 新建，其余是组 id
let chat = "";       // 地址里 ?chat= 筛的会话
let mode = "stream"; // 右边：stream（消息）| settings（组设置，含新建）
let guideOn = false; // 右边是「新建监控组」的引导（「全部」、一个组都没有）
let entered = false; // 已经在监控页上（进页面时读一次组摘要，页内换组不读）
// 窄窗口：地址正要换成 #monitor（「全部」），这一次留在消息里、不回列表——刚在列表点了「全部」行，或在「全部会话 ▾」里选回了「全部会话」（见 keepStream）
let stay = false;
let term = "";       // 搜索框里的字（小写）
let runBusy = false;
let searchRaf = 0;
let missing = 0;     // 看着的组连续几次轮询不在了（别处删了）；连着两次才算，免得被保存前发出的那次轮询骗了
// /api/inbox-groups 的结果（null = 还没读到）；sumSeq 让后发的那次说了算。
// sumSignal：左栏知道的 [inbox_rev, 总未读数]（inbox_rev 是 undefined：读的时候还没拿到过状态）；sumPolls：读完之后过了几次轮询（每 5 次兜底重读一次）；
// sumView：数轮询用（见 renderMonitor）
let summary = null;
let sumSeq = 0;
let sumBusy = false;
let sumSignal = null;
let sumPolls = 0;
let sumView = null;
const narrow = () => matchMedia("(max-width: 759px)").matches;
const enc = encodeURIComponent;
const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

/* ---------- 路由（app.js 调） ---------- */
// rest 是 #monitor/ 后面那段：空 = 「全部」，<组 id> = 组的消息，<组 id>/settings = 组设置，new = 新建，msg/<消息 id> = 通知点进来的那条；
// query 里的 chat 是会话筛选，add 是「加到监控组…」要加进组设置（或新建）的会话。moveFocus：从别处点进来的（不是刚打开页面）：窄窗口里换了一层，焦点跟过去
export function routeMonitor(rest, query, moveFocus = false) {
  closeMenu();
  const was = sel;
  const [head = "", tail = ""] = rest.split("/");
  missing = 0;
  if (!entered) {
    entered = true;
    loadSummaries();   // 进页面就读一次组摘要，不等下一次轮询（别的页上监控页藏着，左栏还是上次的）
  }
  if (head === "new" || tail === "settings") {
    sel = head === "new" ? "new" : decode(head);
    mode = "settings";
    chat = "";
    syncGuide(true);
    hideStream();
    setBackfillGroup(sel === "new" ? "" : sel);  // 提取历史的进度行在设置里，只读选中的组
    setPane("settings");  // 先换，openEditor 放焦点时设置已经显示出来
    openEditor(sel, moveFocus, query.get("add") ?? "");  // 「加到监控组…」来的带 ?add=<会话>（app.js 随后把它从地址里去掉）
  } else {
    // 通知：打开「全部」、筛到它所在的会话（消息 id 是「会话 id:序号」）；地址由 records.js 换成 #monitor?chat=<会话 id>
    const isMsg = head === "msg";
    const msg = isMsg ? decode(rest.slice("msg/".length)) : "";
    sel = isMsg ? "" : decode(head);
    chat = msg ? msg.slice(0, Math.max(0, msg.lastIndexOf(":"))) : query.get("chat") ?? "";
    mode = "stream";
    closeEditor();
    setBackfillGroup("");
    if (syncGuide(true)) hideStream();
    else showStream({group: sel, chat, msg});
    // 窄窗口：进组、筛了会话、通知、从列表点「全部」行，只见消息；别的回到 #monitor 的走法（浏览器返回、删了组）回列表。
    // 消息流先露出来再换：焦点要放得进去
    setPane(sel || chat || isMsg || stay ? "stream" : "list", moveFocus);
  }
  stay = false;
  renderMonitor();
  // 窄窗口从设置、消息回到列表：焦点回到刚才那一行
  if (moveFocus && narrow() && byId("monitor-view").dataset.pane === "list" && was) rowOf(was)?.focus();
}

// 离开监控页（app.js 调）：组设置收起、消息流收起（在路上的请求作废、通知那条不再找），下次进来重读组摘要
export function leaveMonitor() {
  closeEditor();
  hideStream();
  entered = false;
}

// 「全部会话 ▾」选回「全部会话」（records.js 换地址之前调，app.js 接上）：窄窗口里换成 #monitor 之后还留在「全部」的消息里，不回列表
export function keepStream() {
  stay = true;
}

// 窄窗口里三层只显示一个：list 只见列表，stream 只见消息，settings 只见设置；宽窗口列表和右边并排，这个属性不起作用。
// 右边是「新建监控组」的引导（一个组都没有）时不进消息那一层：引导没有「返回」，列表上的提示和「+」已经说了同一件事。
// moveFocus：焦点跟过去（列表藏起来了，焦点别留在看不见的地方；设置的焦点在 group-editor.js 里放）
function setPane(pane, moveFocus = false) {
  if (pane === "stream" && guideOn) pane = "list";
  byId("monitor-view").dataset.pane = pane;
  if (!moveFocus || !narrow()) return;
  if (pane === "stream") byId("monitor-title").focus();
  else if (pane === "list") byId("group-list").querySelector('[aria-current="true"]')?.focus();
}

const rowOf = (gid) => byId("group-list").querySelector(`[data-group="${CSS.escape(gid)}"]`);

// 「全部」、一个组都没有：右边换成「新建监控组」的引导，消息流收起；轮询里有了组（或组删光了）再换。返回现在是不是引导。
// route：路由里调的，消息流由路由自己收起、打开
function syncGuide(route = false) {
  const guide = mode === "stream" && !sel && !chat && state.connected && !groups().length;
  const flipped = guide !== guideOn;
  guideOn = guide;
  byId("monitor-empty").hidden = !guide;
  if (!route && flipped && mode === "stream") guide ? hideStream() : showStream({group: sel, chat});
  // 看着「全部」的消息时组删光了：窄窗口回列表（引导那一层没有「返回」）
  if (guide && byId("monitor-view").dataset.pane === "stream") setPane("list");
  return guide;
}

/* ---------- 组摘要 ---------- */
// 读 /api/inbox-groups（「全部」和各组的最新一条、未读数），重画左栏。进页面时读一次，之后只在三种情况下重读（spec 10.2，见 renderMonitor）
async function loadSummaries() {
  const seq = ++sumSeq;
  const rev = state.view.inbox_rev;
  sumBusy = true;
  sumPolls = 0;
  try {
    const r = await api("inbox-groups");
    if (seq !== sumSeq) return;
    summary = r;
    sumSignal = [rev, summary.all?.unread];
  } catch {
    // 连不上时顶栏会说；下一次刷新再读
  } finally {
    if (seq === sumSeq) {
      sumBusy = false;
      renderList();
    }
  }
}

// 标完已读未读（records.js 叫，app.js 接上）：回复里的各组未读数是准的，就地改左栏「全部」和各组的数，不重读组摘要；总数记成左栏知道的
export function patchUnread(unread) {
  if (!summary || !unread) return;
  if (Number.isInteger(unread.all)) {
    summary.all = {...summary.all, unread: unread.all};
    sumSignal = [sumSignal?.[0], unread.all];
  }
  summary.groups = (summary.groups ?? []).map((s) => (Number.isInteger(unread[s.id]) ? {...s, unread: unread[s.id]} : s));
  renderList();
}

/* ---------- 每次轮询后 ---------- */
export function renderMonitor() {
  if (byId("monitor-view").hidden || !state.connected) return;
  syncGuide();
  // 看着的组不在了（别处删了）：回「全部」。组设置那边自己回（group-editor.js 的 renderEditor）
  if (mode === "stream" && sel && !groups().some((g) => g.id === sel)) {
    if (++missing >= 2) location.replace("#monitor");
  } else {
    missing = 0;
  }
  // 组摘要只在三种情况下重读（spec 10.2）：inbox_rev 变了（收进了新消息、消息进了新的组），state.unread 和左栏知道的总数对不上（别处改了已读），
  // 或者每 5 次轮询兜底一次。自己标的已读未读不算：回复里的各组未读数已经就地改进左栏（patchUnread）。
  // 轮询每次换一个新的 state.view，换了才算一次轮询（路由、开停组也会叫这里）；进页面那次读的时候还没有状态的，第一次轮询的 inbox_rev 就当它。
  // 重读之前先记下这次的信号：读失败了（库坏了）不每次轮询都再读，等信号再变或兜底
  if (summary && !sumBusy && sumSignal) {
    const polled = state.view !== sumView;
    sumView = state.view;
    const signal = [state.view.inbox_rev, Number(state.view.unread)];
    if (sumSignal[0] === undefined) sumSignal = [signal[0], sumSignal[1]];
    if (signal[0] !== sumSignal[0] || signal[1] !== sumSignal[1] || (polled && ++sumPolls >= 5)) {
      sumSignal = signal;
      loadSummaries();
    }
  }
  if (!summary && !sumBusy) loadSummaries();
  byId("group-add").setAttribute("aria-current", sel === "new" ? "true" : "false");
  renderList();

  // 组设置顶栏的开关跟着这个组：新建的还没存、地址里的组不在，没有开关。请求在路上时留着用户拨的位置，回来再对
  const g = mode === "settings" ? groups().find((x) => x.id === sel) : null;
  byId("monitor-run-box").hidden = !g;
  const run = byId("monitor-run");
  if (!runBusy && run.checked !== Boolean(g?.running)) run.checked = Boolean(g?.running);
  run.disabled = runBusy;
}

/* ---------- 左栏：置顶「全部」+ 每个组一行（64px 微信列表行） ---------- */
// 组的排序：按最新一条的时间倒序；还没收过消息的按建组先后（配置里的顺序）排在最后
function renderList() {
  const all = groups();
  const sums = new Map((summary?.groups ?? []).map((s) => [s.id, s]));
  const err = recentError();
  const current = mode === "settings" && sel === "new" ? null : sel;
  const rows = all.map((g, i) => ({g, i, s: sums.get(g.id)}))
    .sort((a, b) => (b.s?.last?.timestamp ?? -Infinity) - (a.s?.last?.timestamp ?? -Infinity) || a.i - b.i)
    .filter(({g}) => !term || g.name.toLowerCase().includes(term))
    .map(({g, s}) => groupRow(g, s, err));
  if (!term || "全部".includes(term)) rows.unshift(allRow());
  for (const r of rows) r.current = r.gid === current;
  // 按组 id 对账：没变的行原地留着，键盘焦点跟着留在原来那行；有焦点的那行（组被删了）没了，焦点移到下面一行（keyed.js）
  if (changed("groups", [rows, term])) keyedRows(byId("group-list"), rows, (r) => r.gid, rowNode, fillRow);
  const empty = byId("group-empty");
  const hint = !all.length ? "还没有监控组。点右上角「+」新建一个。" : !rows.length ? "没有匹配的监控组。" : "";
  empty.hidden = !hint;
  if (empty.textContent !== hint) empty.textContent = hint;
}

// 「全部」行：所有组收进来的最新一条「会话名：内容」，行尾是总未读数
function allRow() {
  const last = summary?.all?.last ?? null;
  return {gid: "", name: "全部", kind: "all", time: last ? rowTime(last.timestamp) : "", sub: preview(last), tone: "", unread: summary?.all?.unread ?? 0};
}

// 组的一行：第二行平时是最新一条；暂停的写灰色「已暂停」；出错的写红色原因（侧栏状态点那句）；还没收过消息的写「N 个会话 · 监控中」
function groupRow(g, s, err) {
  const last = s?.last ?? null;
  const [sub, tone] = !g.running ? ["已暂停", "paused"]
    : err?.group === g.id ? [[err.group_name, err.detail].filter(Boolean).join(" · "), "error"]
    : last ? [preview(last), ""] : [`${g.chats?.length ?? 0} 个会话 · 监控中`, ""];
  return {gid: g.id, name: g.name, kind: "folder", time: last ? rowTime(last.timestamp) : "", sub, tone, unread: s?.unread ?? 0};
}

// 最新一条的预览：「会话名：内容」，链接写「[链接] 标题」，别的取第一行
function preview(m) {
  if (!m) return "";
  const body = m.type === "link" && m.link?.title ? `[链接] ${m.link.title}` : (m.text || "").split("\n")[0];
  return `${m.chat?.name || m.chat?.id || ""}：${body}`;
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

// 一行：头像（「全部」是绿底文件夹图标，组是浅色底文件夹）、名字、时间、第二行、行尾未读数（> 99 写 99+）。点了打开（链接换地址），右键出菜单（见 init）
function rowNode(row) {
  const li = el("li");
  li.append(el("a", "row-button"));
  fillRow(li, row);
  return li;
}

// 画（或就地改）一行：<li>、<a> 留着（焦点在 <a> 上），里面的字和数换新的；内容没变不动
const filled = new WeakMap();
function fillRow(li, row) {
  const sig = JSON.stringify(row);
  if (filled.get(li) === sig) return;
  filled.set(li, sig);
  const {gid, name, kind, time, sub, tone, unread, current} = row;
  const a = li.firstElementChild;
  a.href = gid ? "#monitor/" + enc(gid) : "#monitor";
  a.dataset.group = gid;
  a.setAttribute("aria-current", current ? "true" : "false");
  const top = el("span", "wx-row-top");
  top.append(el("span", "row-name", name));
  if (time) top.append(el("span", "wx-row-time", time));
  const bottom = el("span", "wx-row-bottom");
  const line = el("span", "row-sub", sub);
  if (tone) line.dataset.tone = tone;
  bottom.append(line);
  if (unread > 0) {
    const n = el("span", "wx-unread", unread > 99 ? "99+" : String(unread));
    n.setAttribute("aria-hidden", "true");
    bottom.append(n, el("span", "sr-only", `${unread} 条未读`));
  }
  const body = el("span", "wx-row-body");
  body.append(top, bottom);
  a.replaceChildren(avatarNode(name, kind), body);
}

// 右键组：全部标为已读、暂停监控 / 开始监控、组设置；右键「全部」：全部标为已读。键盘（菜单键、Shift+F10）打开的没有鼠标位置：放在这一行左下
function openRowMenu(event) {
  const row = event.target.closest("[data-group]");
  if (!row) return;
  event.preventDefault();
  const gid = row.dataset.group;
  const g = groups().find((x) => x.id === gid);
  const items = [{text: "全部标为已读", run: () => readGroup(gid)}];
  if (g) {
    items.push({text: g.running ? "暂停监控" : "开始监控", run: () => setRunning(gid, !g.running)},
      {text: "组设置", run: () => { location.hash = `#monitor/${enc(gid)}/settings`; }});
  }
  const r = row.getBoundingClientRect();
  openMenu(items, event.clientX || r.left + 12, event.clientY || r.bottom, {from: row, label: row.querySelector(".row-name")?.textContent});
}

/* ---------- 开始 / 暂停一个组（组设置顶栏的开关、左栏右键、消息流顶上暂停提示里的「开始监控」） ---------- */
async function setRunning(gid, on) {
  const g = groups().find((x) => x.id === gid);
  if (!g) return;
  runBusy = true;
  renderMonitor();
  try {
    setLocal("monitor", await api("group-run", {id: gid, running: on}));
    toast(!on ? "已暂停。" : g.destinations.length ? "开始监控了。" : "开始监控了。没选目的地，新消息只收进监控记录。");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    runBusy = false;
    render();  // 失败时开关也回到组现在的状态
  }
}

export function init() {
  byId("group-search").addEventListener("input", (event) => {
    const val = event.target.value.trim().toLowerCase();
    if (searchRaf) cancelAnimationFrame(searchRaf);
    searchRaf = requestAnimationFrame(() => {
      searchRaf = 0;
      term = val;
      renderList();
    });
  });
  const list = byId("group-list");
  // 点一行：窄窗口里进消息。地址不变（又点了现在这一行）没有 hashchange，这里直接换；「全部」行的地址正要换成 #monitor 的记一下（见 stay）
  list.addEventListener("click", (event) => {
    const row = event.target.closest("[data-group]");
    if (!row || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (row.getAttribute("href") === location.hash) setPane("stream", true);
    else if (!row.dataset.group) stay = true;
  });
  list.addEventListener("contextmenu", openRowMenu);
  byId("monitor-back").addEventListener("click", () => setPane("list", true));
  byId("monitor-run").addEventListener("change", () => {
    const g = groups().find((x) => x.id === sel);
    if (g) setRunning(g.id, !g.running);
  });
  byId("monitor-resume").addEventListener("click", () => setRunning(sel, true));
}
