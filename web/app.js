// 页面入口：导入各模块、路由、顶栏状态、启动轮询。
import {byId, state, ready, groups, setupFlags, recentError, onRender, startPolling} from "./js/core.js";
import {ensureSessions, onSessionsLoaded, init as initSessions} from "./js/sessions.js";
import {renderPicker, openContext, init as initHistory} from "./js/history.js";
import {loadChannels, leaveChannels, init as initChannels} from "./js/channels.js";
import {renderDestinations, init as initDestinations} from "./js/destinations.js";
import {routeInbox, renderInbox, init as initInbox} from "./js/inbox.js";
import {renderBackfill, init as initBackfill} from "./js/backfill.js";
import {closeEditor, leaveOk, isDirty, renderEditor, destsChanged, destAdded, init as initEditor} from "./js/group-editor.js";
import {renderSettings, renderSettingsLive, runInit, isKeysBusy, init as initSettings} from "./js/settings.js";

function renderGate() {
  const showSetup = state.connected && !ready();
  byId("setup").hidden = !showSetup;
  byId("console").hidden = !state.connected || !ready();
  byId("views").hidden = !state.connected || !ready();
  if (ready()) ensureSessions();
  if (!showSetup) return;
  const flags = setupFlags();
  for (const li of byId("setup-steps").children) li.dataset.ok = String(flags[li.dataset.key]);
  const btn = byId("init-run");
  btn.disabled = isKeysBusy() || !flags.installed || !flags.wechat;
  btn.textContent = isKeysBusy() ? "等待系统密码框…" : "提取密钥";
}

// 顶栏：几个组在监控、上次检查。出错时（服务报错、没就绪、刚出的错）变红写原因，点它去相关的地方：
// 组的错误去那个组的消息，不属于哪个组的（清理失败、读不到微信数据）去「设置 → 微信数据」；连不上时哪儿也不去。
// 开、停在每个组里（菜单栏 app 的「开始/停止监控」管全部组）
function renderRun() {
  const box = byId("run-state");
  const all = groups();
  const live = all.filter((g) => g.running).length;
  const err = recentError();
  const lastCheck = state.view.monitor?.last_check;
  let [mode, text, to] = ["idle", all.length ? "没有组在监控" : "还没有监控组", "#inbox"];
  if (!state.connected) [mode, text, to] = ["error", "未连接本机服务", null];
  else if (state.view.error) [mode, text, to] = ["error", state.view.error, "#settings/wechat"];
  else if (!ready()) [mode, text, to] = ["error", "微信数据还没就绪", "#settings/wechat"];
  else if (err) [mode, text, to] = ["error", [err.group_name, err.detail].filter(Boolean).join(" · "), err.group ? `#inbox/${err.group}` : "#settings/wechat"];
  else if (live) [mode, text] = ["running", `${live} / ${all.length} 个组在监控` + (lastCheck ? ` · 上次检查 ${lastCheck.slice(0, 5)}` : "")];
  // 只在变了时写：它是读屏的播报区，每次轮询重写会重念
  if (box.dataset.mode !== mode) box.dataset.mode = mode;
  if (box.getAttribute("href") !== to) to === null ? box.removeAttribute("href") : box.setAttribute("href", to);
  box.title = mode === "error" ? text : "";
  if (box.lastElementChild.textContent !== text) box.lastElementChild.textContent = text;
}

// 引导页的「提取密钥」（设置 → 微信数据的「重新提取密钥」同一个，见 settings.js）
byId("init-run").addEventListener("click", runInit);

/* ---------- 四个页面：收件箱 / 查询历史 / 视频号 / 设置 ---------- */
// 地址：#inbox（默认）、#inbox/<组id>、#inbox/<组id>/settings、#inbox/msg/<消息id>、#history?chat=…&at=…、#channels、#settings/<栏目>
const PAGES = ["inbox", "history", "channels", "settings"];
let shown = null;  // 当前显示的地址；返回、前进键离开改了没保存的组设置、又选了不走时改回它
let shownPage = "";
// 顶栏「收件箱」「设置」回到上次看的组（或组设置）、栏目：菜单栏 app 的窗口没有返回键，「看上下文」去了查询历史也回得来
let lastInbox = "#inbox";
function route() {
  if (shown !== null && location.hash !== shown && !leaveOk()) {
    history.replaceState(null, "", shown);
    return;
  }
  // 对话框里的链接点走了，对话框别留着；只显示一次的密钥框除外（通知点进来换了页，也别把还没抄的密钥关掉）
  for (const dialog of document.querySelectorAll("dialog[open]:not(#secret-dialog)")) dialog.close();
  const [path, query = ""] = location.hash.slice(1).split("?");
  const [head, ...rest] = path.split("/");
  const page = PAGES.includes(head) ? head : "inbox";
  const samePage = page === shownPage;  // 同一页里换了组、栏目
  if (page !== head) history.replaceState(null, "", "#inbox");  // 空的、旧的（#monitor）、不认识的
  for (const id of PAGES) {
    byId(id + "-view").hidden = page !== id;
    byId("nav-" + id).setAttribute("aria-current", page === id ? "page" : "false");
  }
  if (page === "inbox") routeInbox(page === head ? rest.join("/") : "", shown !== null);
  else closeEditor();
  if (page === "channels") loadChannels();
  else leaveChannels();
  if (page === "settings") renderSettings(rest[0] ?? "", samePage);
  const params = new URLSearchParams(query);
  const at = Number(params.get("at")) || 0;
  if (page === "history" && params.get("chat")) openContext(params.get("chat"), at);
  // 地址换成了规范的那个（#inbox/msg/… 换回 #inbox、#settings 换成 #settings/general）之后再记
  if (page === "inbox") lastInbox = location.hash;
  byId("nav-inbox").setAttribute("href", lastInbox);
  if (page === "settings") byId("nav-settings").setAttribute("href", location.hash);
  // 从收件箱「看上下文」来的：查询历史头上给一个回去的链接
  const back = byId("history-back");
  back.hidden = !(page === "history" && params.get("chat") && at);
  back.setAttribute("href", lastInbox);
  // 窄窗口里左栏在上面：同一页里换了组、栏目，把右边滚到眼前
  const view = byId(page + "-view");
  if (samePage && getComputedStyle(view).gridTemplateColumns.split(" ").length < 2) {
    [...view.children].slice(1).find((n) => !n.hidden)?.scrollIntoView({block: "start"});
  }
  shown = location.hash;
  shownPage = page;
}
window.addEventListener("hashchange", route);
window.addEventListener("beforeunload", (event) => { if (isDirty()) event.preventDefault(); });
// 页面里的链接（顶栏、设置栏目、「返回收件箱」……）换地址之前先问组设置改了没保存：取消就不跳，返回键的历史不乱
document.addEventListener("click", (event) => {
  const a = event.target.closest?.('a[href^="#"]');
  if (a && a.getAttribute("href") !== location.hash && !leaveOk()) event.preventDefault();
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
// 每次轮询后的重绘顺序：就绪闸门、顶栏、收件箱、提取历史的进度、组设置的实时部分、目的地、设置里跟着状态变的几块
for (const fn of [renderGate, renderRun, renderInbox, renderBackfill, renderEditor, renderDestinations, renderSettingsLive]) onRender(fn);
// 会话列表读完后：查询历史的选择列跟着重绘（组设置里的会话标签由 group-editor 自己登记）
onSessionsLoaded(renderPicker);
initSessions();
initHistory();
initChannels();
initInbox();
initBackfill();
initEditor();
initSettings();
// 目的地列表变了，组设置里的勾选框跟着重画；在组设置里加的目的地顺手勾上
initDestinations({listChanged: destsChanged, added: destAdded});
route();
startPolling();
