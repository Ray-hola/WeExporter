// 页面入口：导入各模块、路由、窄边栏状态、原生窗口拖拽、启动轮询。
import {byId, state, ready, groups, recentError, appBridge, isRelaunching, onRender, startPolling} from "./js/core.js";
import {ensureSessions, init as initSessions} from "./js/sessions.js";
import {openContext, init as initChats} from "./js/chats.js";
import {routeContacts, renderContacts, init as initContacts} from "./js/contacts.js";
import {loadChannels, leaveChannels, init as initChannels} from "./js/channels.js";
import {renderDestinations, destAlert, init as initDestinations} from "./js/destinations.js";
import {renderRecords, init as initRecords} from "./js/records.js";
import {renderBackfill, init as initBackfill} from "./js/backfill.js";
import {leaveOk, isDirty, renderEditor, destsChanged, destAdded, init as initEditor} from "./js/group-editor.js";
import {routeMonitor, leaveMonitor, patchUnread, keepStream, renderMonitor, init as initMonitor} from "./js/monitor.js";
import {renderSettings, renderSettingsLive, loadFeedSettings, init as initSettings} from "./js/settings.js";
import {renderSetup, init as initSetup} from "./js/setup.js";
import {canonical} from "./js/routes.js";

if (appBridge()) {
  document.documentElement.dataset.host = "macos";
  const INTERACTIVE = "a, button, input, select, textarea, label, summary, details, [role='button']";
  document.addEventListener("mousedown", (event) => {
    if (event.button !== 0 || event.detail !== 1) return;
    if (!event.target.closest?.(".wx-drag-bar") || event.target.closest?.(INTERACTIVE)) return;
    appBridge()?.postMessage({action: "window-drag"});
  });
  document.addEventListener("dblclick", (event) => {
    if (!event.target.closest?.(".wx-drag-bar") || event.target.closest?.(INTERACTIVE)) return;
    appBridge()?.postMessage({action: "window-zoom"});
  });
}

// 门槛：显示向导还是控制台。setup.done 是三态（null | false | true）：done == null（后端首次检查还没跑完，或 /api/state 出错兜底）时
// 默认先显示控制台、不锁死这次载入的决定；等第一次拿到真正的布尔值（typeof done === "boolean"）才定一次并锁住（done === false 进向导，
// done === true 进控制台；地址是 #setup 也进向导）。锁住之后 done 再变不会把人从一个视图搬到另一个：
// 向导里 done 变 true，向导留着、出现「开始使用」，点了去 #chats；控制台里 done 变 false，只有窄栏状态点变红写「设置需要处理」（见 renderRun）。
// 换地址才换视图：去 #setup 一定是向导，去别的地址一定是控制台（route 里改）。向导自己的内容在 js/setup.js
let gate = "console";    // 当前视图："wizard" | "console"
let gateLocked = false;  // 第一次拿到布尔值 setup.done 时锁一次
function renderGate() {
  const done = state.view.setup?.done;
  if (!gateLocked && state.connected && typeof done === "boolean") {
    gateLocked = true;
    gate = !done || location.hash.split("?")[0] === "#setup" ? "wizard" : "console";
  }
  const wizard = state.connected && gate === "wizard";
  byId("setup").hidden = !wizard;
  byId("console").hidden = !state.connected || wizard;
  byId("views").hidden = !state.connected || (wizard && done === false);  // 向导里 done 不为 false 时（#setup 打开着）导航还在：想回控制台点它也行
  if (!byId("console").hidden && ready()) ensureSessions();
}

// 窄边栏底部状态点 + 监控上的未读角标 + 目的地红点 + 设置更新红/绿点
function renderRun() {
  const box = byId("run-state");
  const all = groups();
  const live = all.filter((g) => g.running).length;
  const err = recentError();
  const lastCheck = state.view.monitor?.last_check;
  let [mode, text, to] = ["idle", all.length ? "没有组在监控" : "还没有监控组", "#monitor"];
  if (isRelaunching()) [mode, text, to] = ["running", "已安装新版本，正在重新启动…", null];
  else if (!state.connected) [mode, text, to] = ["error", "未连接本机服务", null];
  else if (state.view.error) [mode, text, to] = ["error", state.view.error, "#settings/wechat"];
  else if (state.view.setup?.done === false) [mode, text, to] = ["error", "设置需要处理", "#setup"];
  else if (!ready()) [mode, text, to] = ["error", "微信数据还没就绪", "#setup"];
  else if (err) [mode, text, to] = ["error", [err.group_name, err.detail].filter(Boolean).join(" · "), err.group ? `#monitor/${err.group}/settings` : "#settings/wechat"];
  else if (live) [mode, text] = ["running", `${live} / ${all.length} 个组在监控` + (lastCheck ? ` · 上次检查 ${lastCheck.slice(0, 5)}` : "")];
  // 只在变了时写：它是读屏的播报区，每次轮询重写会重念
  if (box.dataset.mode !== mode) box.dataset.mode = mode;
  if (box.getAttribute("href") !== to) to === null ? box.removeAttribute("href") : box.setAttribute("href", to);
  if (box.title !== text) box.title = text;
  if (box.lastElementChild.textContent !== text) box.lastElementChild.textContent = text;

  const unread = Number(state.view.unread) || 0;
  const badge = byId("rail-unread");
  badge.hidden = unread <= 0;
  const badgeText = unread > 99 ? "99+" : unread > 0 ? String(unread) : "";
  if (badge.textContent !== badgeText) badge.textContent = badgeText;

  // 目的地红点：往目的地发送出了问题（失败、暂停、搁置的批次、发件流打不开，见 destAlert）
  byId("rail-dest-dot").hidden = !destAlert();

  const app = state.view.app ?? {};
  const uState = app.update?.state || (app.latest ? "available" : "");
  const hasUpdate = Boolean(app.latest) || ["available", "downloading", "verifying", "ready"].includes(uState);
  const isReady = uState === "ready";
  for (const id of ["rail-update-dot", "settings-update-dot"]) {
    const dot = byId(id);
    if (!dot) continue;
    dot.hidden = !hasUpdate;
    dot.dataset.ready = String(isReady);
  }
  const meta = byId("settings-update-meta");
  if (meta) {
    meta.hidden = !hasUpdate;
    meta.dataset.ready = String(isReady);
    const metaText = isReady ? `已就绪 ${app.latest || ""}`.trim() : app.latest ? `新版本 ${app.latest}` : "有新版本";
    if (meta.textContent !== metaText) meta.textContent = metaText;
  }
}

/* ---------- 六个页面：会话 / 联系人 / 监控 / 视频号 / 目的地 / 设置 ---------- */
// 地址：#chats（默认）、#chats?chat=…&at=…、#contacts、#contacts/<微信号>、#monitor、#monitor/<组 id>、#monitor/<组 id>/settings、#monitor/new、
// #monitor/msg/<消息 id>（筛会话加 ?chat=<会话 id>；组设置、新建带 ?add=<会话> 是「加到监控组…」来的）、#channels、#destinations、#settings/<栏目>、
// #setup（设置向导，不是六个页面之一）。旧地址（#inbox…、#records…、#history…、带 chat 的 #contacts?…、#settings/destinations）由 routes.js 换成新的
const PAGES = ["chats", "contacts", "monitor", "channels", "destinations", "settings"];
let shown = null;  // 当前显示的地址；返回、前进键离开改了没保存的组设置、又选了不走时改回它
let shownPage = "";
// 窄栏「监控」「设置」回到上次看的组、栏目：菜单栏 app 的窗口没有返回键，「看上下文」去了会话页也回得来（会话页的「返回监控」也去这里）
let lastMonitor = "#monitor";
function route() {
  // 改了没保存的组设置：离开前先问；取消就把地址改回现在这个。旧地址也一样要问，所以放在换新地址之前
  if (shown !== null && location.hash !== shown && !leaveOk()) {
    history.replaceState(null, "", shown);
    return;
  }
  // 旧地址（菜单栏 app 的通知、书签）先换成新地址，不留在历史里；换完会再来一次 hashchange
  const to = canonical(location.hash);
  if (to) return location.replace(to);
  // 对话框里的链接点走了，对话框别留着；只显示一次的密钥框除外（通知点进来换了页，也别把还没抄的密钥关掉）
  for (const dialog of document.querySelectorAll("dialog[open]:not(#secret-dialog)")) dialog.close();
  const [path, query = ""] = location.hash.slice(1).split("?");
  const [page, ...rest] = path.split("/");  // canonical 保证 page 是 PAGES 里的，或 setup
  // 换地址才换视图：#setup 是向导，别的地址（包括从向导里点走）是控制台；第一次拿到布尔值 setup.done 时由 renderGate 定一次
  if (page === "setup") gate = "wizard";
  else if (gate === "wizard") gate = "console";
  const samePage = page === shownPage;  // 同一页里换了组、栏目
  const params = new URLSearchParams(query);
  for (const id of PAGES) {
    byId(id + "-view").hidden = page !== id;
    byId("nav-" + id).setAttribute("aria-current", page === id ? "page" : "false");
  }
  if (page === "contacts") routeContacts(rest.join("/"), shown !== null);
  if (page === "monitor") {
    routeMonitor(rest.join("/"), params, shown !== null);
    // 「加到监控组…」带来的 ?add=<会话>：组设置已经接住（加进会话列表、没保存），地址马上换成不带 add 的，刷新、前进后退都不会再加一次
    if (params.has("add")) {
      params.delete("add");
      const left = params.toString();
      history.replaceState(null, "", `#${path}${left ? "?" + left : ""}`);
    }
  } else {
    leaveMonitor();
  }
  if (page === "channels") loadChannels();
  else leaveChannels();
  if (page === "destinations") loadFeedSettings();  // 拉取口的开关、地址在这一页，每次进来重读
  if (page === "settings") renderSettings(rest[0] ?? "", samePage);
  const at = Number(params.get("at")) || 0;
  if (page === "chats" && params.get("chat")) openContext(params.get("chat"), at);
  // 地址换成了规范的那个（#monitor/msg/… 换成那条所在的会话 #monitor?chat=<会话 id>、#settings 换成 #settings/general）之后再记；
  // 监控不记「新建」（窄栏点回来不该是一张空表）
  if (page === "monitor" && !/^#monitor\/(new|msg)(\/|\?|$)/.test(location.hash)) lastMonitor = location.hash;
  byId("nav-monitor").setAttribute("href", lastMonitor);
  if (page === "settings") byId("nav-settings").setAttribute("href", location.hash);
  // 从监控「看上下文」来的（上一页是监控、地址带 chat）：会话页头上「返回监控」，回到刚才的监控地址。会话页里自己搜了再「看上下文」的不出
  const back = byId("history-back");
  back.hidden = !(page === "chats" && params.get("chat") && shownPage === "monitor");
  back.setAttribute("href", lastMonitor);
  // 窄窗口里左栏在上面：同一页里换了组、栏目，把右边滚到眼前
  const view = byId(page + "-view");
  if (view && samePage && getComputedStyle(view).gridTemplateColumns.split(" ").length < 2) {
    [...view.children].slice(1).find((n) => !n.hidden)?.scrollIntoView({block: "start"});
  }
  shown = location.hash;
  shownPage = page;
  // 向导和控制台的切换（「开始使用」、设置里的「打开设置向导」）不等下一次轮询
  renderGate();
  renderSetup();
}
window.addEventListener("hashchange", route);
window.addEventListener("beforeunload", (event) => { if (isDirty()) event.preventDefault(); });
// 页面里的链接（导航栏、设置栏目、「‹ 消息」、「返回监控」……）换地址之前先问组设置改了没保存：取消就不跳，返回键的历史不乱
document.addEventListener("click", (event) => {
  const a = event.target.closest?.('a[href^="#"]');
  if (a && a.getAttribute("href") !== location.hash && !leaveOk()) event.preventDefault();
});
// 从向导里点走（「开始使用」、导航栏、状态点）：链接的地址和现在的地址一样时不会有 hashchange，这里自己切到控制台
document.addEventListener("click", (event) => {
  const a = event.target.closest?.('a[href^="#"]');
  if (event.defaultPrevented || gate !== "wizard" || !a || !(a.id === "setup-start" || a.id === "run-state" || a.closest("#views"))) return;
  if (a.getAttribute("href") === location.hash && a.getAttribute("href") !== "#setup") {
    gate = "console";
    renderGate();
    renderSetup();
  }
});

/* ---------- 对话框点空白处关闭（Safari 还不支持 closedby） ---------- */
if (!("closedBy" in HTMLDialogElement.prototype)) {
  const outside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => { pressedOutside = outside(e, dialog); });
    dialog.addEventListener("pointerup", (e) => { if (pressedOutside && outside(e, dialog)) dialog.close(); });
  }
}

/* ---------- 启动 ---------- */
// 每次轮询后的重绘顺序：向导闸门、向导、窄栏状态、监控的消息流、提取历史的进度、监控组列表和开关、组设置的实时部分、名片上的监控状态、目的地、设置里跟着状态变的几块
for (const fn of [renderGate, renderSetup, renderRun, renderRecords, renderBackfill, renderMonitor, renderEditor, renderContacts, renderDestinations, renderSettingsLive]) onRender(fn);
// 会话列表读完后要跟着重绘的（会话页的列表和消息、组设置里的会话标签、监控的消息流）由各自的模块在 init 里登记
initSessions();
initChats();
initContacts();
initChannels();
// 标完已读未读之后，左栏按回复里的各组未读数就地改数（不重读组摘要）；「全部会话 ▾」选回「全部会话」时窄窗口留在消息里
initRecords({marked: patchUnread, unfiltered: keepStream});
initBackfill();
initEditor();
initMonitor();
initSettings();
initSetup();
// 目的地列表变了，组设置里的勾选框跟着重画；在组设置里加的目的地顺手勾上
initDestinations({listChanged: destsChanged, added: destAdded});
route();
startPolling();
