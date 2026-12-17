// 监控页（地址 #monitor、#monitor/<组 id>、#monitor/new）：左边监控组列表（组头像、组名、N 个会话 · 监控中 / 已暂停），右边选中组的设置。
// 设置的表单在 group-editor.js，提取历史的进度行在 backfill.js；这里管列表、顶栏「监控中」开关（调 /api/group-run，原来记录页顶栏的开始/暂停）和地址。
// 窄窗口（宽度 < 760px）里列表和设置只显示一个：容器 .split 上的 data-pane="list|detail"，设置顶栏左边的「返回」回列表（样式在 style.css 末尾）
import {byId, el, toast, api, changed, state, groups, render, setLocal, avatarNode} from "./core.js";
import {openEditor, closeEditor} from "./group-editor.js";
import {setBackfillGroup} from "./backfill.js";

let sel = "";        // 地址里选的：空 = 没选哪个，"new" = 新建，其余是组 id
let term = "";       // 搜索框里的字（小写）
let runBusy = false;
let searchRaf = 0;
const narrow = () => matchMedia("(max-width: 759px)").matches;
const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

/* ---------- 路由（app.js 调） ---------- */
// rest 是 #monitor/ 后面那段：空 = 没选（宽窗口里 renderMonitor 换成第一个组，窄窗口停在列表）、new、组 id。
// moveFocus：从别处点进来的（不是刚打开页面）。窄窗口从设置回列表时，焦点回到刚才那一行；打开设置的焦点在 group-editor.js 里放
export function routeMonitor(rest, moveFocus = false) {
  const was = sel;
  sel = decode(rest.split("/")[0]);
  setBackfillGroup(sel && sel !== "new" ? sel : "");  // 提取历史的进度行在设置里，只读选中的组
  byId("monitor-view").dataset.pane = sel ? "detail" : "list";  // 先换，openEditor 放焦点时设置已经显示出来
  if (sel) openEditor(sel, moveFocus);
  else closeEditor();
  renderMonitor();
  if (moveFocus && !sel && was && narrow()) document.querySelector(`#group-list [data-group="${CSS.escape(was)}"]`)?.focus();
}

/* ---------- 每次轮询后 ---------- */
export function renderMonitor() {
  if (byId("monitor-view").hidden || !state.connected) return;
  const all = groups();
  // 宽窗口里 #monitor 没选哪个组，右边就空着：选第一个（换地址，不留历史）。窄窗口停在列表
  if (sel === "" && all.length && !narrow()) return void location.replace("#monitor/" + all[0].id);

  byId("group-add").setAttribute("aria-current", sel === "new" ? "true" : "false");
  byId("monitor-empty").hidden = sel !== "" || all.length > 0;  // 一个组都没有：右边是「新建监控组」的引导

  if (changed("groups", [all.map((g) => [g.id, g.name, g.running, g.chats?.length ?? 0]), sel, term])) {
    const shown = all.filter((g) => !term || g.name.toLowerCase().includes(term));
    byId("group-list").replaceChildren(...shown.map(groupRow));
    const empty = byId("group-empty");
    empty.hidden = shown.length > 0;
    empty.textContent = all.length ? "没有匹配的监控组。" : "还没有监控组。点右上角「+」新建一个。";
  }

  // 顶栏的开关跟着这个组：新建的还没存、地址里的组不在，没有开关。请求在路上时留着用户拨的位置，回来再对
  const g = all.find((x) => x.id === sel);
  byId("monitor-run-box").hidden = !g;
  const run = byId("monitor-run");
  if (!runBusy && run.checked !== Boolean(g?.running)) run.checked = Boolean(g?.running);
  run.disabled = runBusy;
}

// 一行：组头像（浅色底 + 文件夹）、组名、「N 个会话 · 监控中」（绿点）或「已暂停」（灰点）
function groupRow(g) {
  const link = el("a", "row-button");
  link.href = "#monitor/" + g.id;
  link.dataset.group = g.id;
  link.setAttribute("aria-current", g.id === sel ? "true" : "false");

  const top = el("span", "wx-row-top");
  top.append(el("span", "row-name", g.name));
  const dot = el("i", "live-dot");
  dot.dataset.on = String(Boolean(g.running));
  const bottom = el("span", "wx-row-bottom");
  bottom.append(dot, el("span", "row-sub", g.running ? `${g.chats?.length ?? 0} 个会话 · 监控中` : "已暂停"));
  const body = el("span", "wx-row-body");
  body.append(top, bottom);

  link.append(avatarNode(g.name, "folder"), body);
  const li = el("li");
  li.append(link);
  return li;
}

/* ---------- 顶栏开关：开始 / 暂停这个组 ---------- */
async function toggleRun() {
  const g = groups().find((x) => x.id === sel);
  if (!g) return;
  runBusy = true;
  renderMonitor();
  try {
    setLocal("monitor", await api("group-run", {id: g.id, running: !g.running}));
    toast(g.running ? "已暂停。" : g.destinations.length ? "开始监控了。" : "开始监控了。没选目的地，新消息只收进记录。");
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
      renderMonitor();
    });
  });
  byId("monitor-run").addEventListener("change", toggleRun);
}
