// 页面公共部分：DOM 小工具、接口请求、共享状态、重绘登记、状态轮询。别的模块都从这里导入，这里不导入任何模块。
export const byId = (id) => document.getElementById(id);
let csrf = "";

// 各页面共享的状态：view 是 /api/state 的最新结果，sessions 是会话列表（选会话、查询历史共用）
export const state = {view: {setup: {}, monitor: {}, destinations: []}, connected: false, sessions: []};

// 本地改动的结果（存组、开停、删组、拨提醒、存设置、目的地增删）直接放进 state.view。
// 改动之前发出去的那次轮询晚回来，带的是改之前的：这几项先用本地的，下一次轮询再换
const LOCAL = ["monitor", "settings", "destinations"];
let localEdits = 0;
export function setLocal(key, value) {
  state.view[key] = value;
  localEdits++;
}

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

// 把 row 放到滚动框 box 的中间（高亮的那条）。缩略图陆续加载会把它挤走：用户自己动手之前，每加载完（或失败）一张就再对一次
export function centerIn(box, row) {
  const USER = ["wheel", "touchstart", "keydown", "pointerdown"];
  const center = () => {
    if (!row.isConnected) return stop();
    const top = row.getBoundingClientRect().top - box.getBoundingClientRect().top;
    box.scrollTop += top - (box.clientHeight - row.offsetHeight) / 2;
  };
  const stop = () => {
    box.removeEventListener("load", center, true);
    box.removeEventListener("error", center, true);
    for (const type of USER) box.removeEventListener(type, stop);
  };
  center();
  box.addEventListener("load", center, true);
  box.addEventListener("error", center, true);
  for (const type of USER) box.addEventListener(type, stop, {passive: true});
  setTimeout(stop, 5000);
}

let toastTimer = 0;
export function toast(text, tone = "") {
  const box = byId("toast");
  box.textContent = text;
  box.dataset.tone = tone;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, tone === "error" ? 6000 : 3200);
}

export async function api(path, payload) {
  const options = {cache: "no-store", headers: {Accept: "application/json"}};
  if (payload !== undefined) {
    if (!csrf) csrf = (await api("state")).csrf;
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.headers["X-Console-Token"] = csrf;
    options.body = JSON.stringify(payload);
  }
  let response, data;
  try {
    response = await fetch("/api/" + path, options);
    data = await response.json();
  } catch {
    throw new Error("连不上本机服务。");  // 不是 Failed to fetch / Load failed 这种浏览器原话
  }
  if (!response.ok) throw new Error(data.error ?? "本机服务请求失败。");
  return data;
}

// 轮询每 2 秒重绘；内容没变就不动 DOM，免得打断焦点和滚动
export const painted = {};
export function changed(key, value) {
  const json = JSON.stringify(value);
  if (painted[key] === json) return false;
  painted[key] = json;
  return true;
}

// 给人看的日期、时刻一律台北时间（各台设备时区可能不一样，见 spec 9.1）：Unix 秒 → 台北的「YYYY-MM-DD」和「HH:MM」
const TAIPEI = new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
export function taipei(ts) {
  if (!Number.isFinite(ts)) return {date: "", time: ""};
  const p = Object.fromEntries(TAIPEI.formatToParts(new Date(ts * 1000)).map((x) => [x.type, x.value]));
  return {date: `${p.year}-${p.month}-${p.day}`, time: `${p.hour}:${p.minute}`};
}

// 条数：1,284
export const fmtNum = (n) => Number(n ?? 0).toLocaleString("zh-CN");

// 聊天里来的链接只认 http(s)：别的（file://、自定义协议、javascript:）在菜单栏 app 里会直接交给系统打开，一律不做成链接
export const webUrl = (url) => (typeof url === "string" && /^https?:\/\//i.test(url) ? url : "");

// 菜单栏 app 的窗口里有 wechatMonitor 这个通道（弹元宝登录窗口、选文件夹、退出微信）；普通浏览器里没有
export const appBridge = () => window.webkit?.messageHandlers?.wechatMonitor;

// app 新版本：一行「有新版本 x.y.z」。链接只认 Release 页（服务端也只放这个前缀的），别的网址只显示文字，不做成链接。
// 每次重绘都会调：内容没变就不动 DOM，免得点到一半的链接被换掉
export const RELEASES = "https://github.com/Ray-hola/WeExporter/releases/";
export function fillUpdate(box, app) {
  const latest = typeof app?.latest === "string" ? app.latest : "";
  const url = typeof app?.url === "string" && app.url.startsWith(RELEASES) ? app.url : "";
  box.hidden = !latest;
  const key = latest + "\n" + url;
  if (!latest || box.dataset.key === key) return;
  box.dataset.key = key;
  if (!url) return box.replaceChildren(`有新版本 ${latest}`);
  const link = el("a", "", `有新版本 ${latest}`);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener";
  box.replaceChildren(link);
}

// 长文字收起来：长消息默认超过 280 字或 6 行；元宝总结用 90 字、3 行
export const isLong = (text, chars = 280, lines = 6) => text.length > chars || text.split("\n").length > lines;

// 收起的长文字（元宝总结、长消息）的「展开 / 收起」：wrap 的 data-open 跟着变；展开了哪些按 key 记着，重画时保持
const opened = new Set();
export function foldToggle(wrap, key, className, [more, less]) {
  const sync = () => {
    const open = opened.has(key);
    wrap.dataset.open = String(open);
    button.textContent = open ? less : more;
    button.setAttribute("aria-expanded", String(open));
  };
  const button = el("button", "btn link " + className);
  button.type = "button";
  button.addEventListener("click", () => {
    opened.has(key) ? opened.delete(key) : opened.add(key);
    sync();
  });
  sync();
  return button;
}

export const ready = () => state.view.setup?.state === "ready";
export const groups = () => state.view.monitor?.groups ?? [];

// 状态小标（点 + 字）：<span class="pill"><i></i><span></span></span>
export function pill(node, mode, text) {
  node.dataset.mode = mode;
  node.lastElementChild.textContent = text;
  return node;
}

// 刷新间隔只能选这几个（秒），和 wechat_settings.POLL_CHOICES 一致
export const POLL_CHOICES = [10, 30, 60, 120, 300, 600, 1800];
export const fmtPoll = (sec) => (sec < 60 ? `${sec} 秒` : `${sec / 60} 分钟`);

// 最新一条活动是错误、而且发生在上次检查往前一轮之内：顶栏变红、组里写原因。时间都是「时:分:秒」，跨午夜按前后 12 小时算
const daySec = (t) => {
  const [h, m, s] = String(t).split(":").map(Number);
  return h * 3600 + m * 60 + (s || 0);
};
export function recentError() {
  const monitor = state.view.monitor ?? {};
  const a = monitor.activity?.[0];
  if (a?.kind !== "error" || !monitor.last_check) return null;
  const poll = groups().find((g) => g.id === a.group)?.poll_sec_effective ?? monitor.poll_sec ?? 30;
  const ago = ((daySec(monitor.last_check) - daySec(a.time)) % 86400 + 86400 + 43200) % 86400 - 43200;
  return ago < poll ? a : null;
}

export function setupFlags() {
  const {setup} = state.view;
  const phase = setup?.state ?? "not_installed";
  return {
    installed: phase !== "not_installed",
    wechat: Boolean(setup?.wechat_running),
    keys: phase === "ready",
    cards: Boolean(setup?.cards),
    images: Boolean(setup?.images),
    voice: Boolean(setup?.voice),
  };
}

/* ---------- 状态轮询 ---------- */
// 每次轮询后重绘：各模块用 onRender 登记重绘函数，按登记顺序调用；改了状态想立刻重绘就直接调 render()
const renderers = [];
export const onRender = (fn) => renderers.push(fn);
export function render() {
  for (const fn of renderers) fn();
}

async function poll() {
  const seen = localEdits;
  try {
    const next = await api("state");
    csrf = next.csrf;
    if (seen !== localEdits) for (const key of LOCAL) next[key] = state.view[key];
    state.view = next;
    state.connected = true;
    byId("service-notice").hidden = !(next.error && next.setup?.state === "error");
    byId("service-notice").textContent = next.error ?? "";
  } catch {
    csrf = "";
    state.connected = false;
    byId("service-notice").hidden = false;
    byId("service-notice").textContent = "连不上本机服务。请确认菜单栏 app 或终端里的 ./start.sh 还在运行。";
  }
  render();
  setTimeout(poll, 2000);
}
export function startPolling() {
  poll();
}
