// 页面公共部分：DOM 小工具、微信头像与文件卡片、接口请求、自更新状态协调、共享状态、重绘登记、状态轮询。别的模块都从这里导入，这里不导入任何模块。
export const byId = (id) => document.getElementById(id);
let csrf = "";

// 各页面共享的状态：view 是 /api/state 的最新结果，sessions 是会话列表（选会话、会话页共用），
// me 是本机登录的微信号和昵称（/api/me，跟着会话列表一起读；认不出是两个空串）
export const state = {view: {setup: {}, monitor: {}, destinations: []}, connected: false, sessions: [], me: {id: "", name: ""}};

// 是不是自己发的：认不出自己（me.id 是空串）时谁都不算——系统消息、拍一拍的发送人 id 也是空串，空串碰上空串不能算自己
export const isSelf = (sender) => state.me.id !== "" && sender?.id === state.me.id;

// 本地改动的结果（存组、开停、删组、拨提醒、存设置、目的地增删、监控页标已读未读后的总未读数）直接放进 state.view。
// 改动之前发出去的那次轮询晚回来，带的是改之前的：这几项先用本地的，下一次轮询再换
const LOCAL = ["monitor", "settings", "destinations", "unread"];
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

const SVG_NS = "http://www.w3.org/2000/svg";
export function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  return node;
}

// 微信风格字节显示：346.1K、1.5M、820B
export function fmtBytes(raw) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 1024) return `${Math.round(n)}B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}K`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)}M`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(1)}G`;
}

// 字节 → MB（安装包体积，按 1000 进制与 Finder 一致）
export const fmtMb = (bytes) => Math.max(1, Math.round(Number(bytes || 0) / 1e6));

// 确定性色板哈希（1..7；0 留给微信绿「文件传输助手 / 全部」）
function nameHue(text) {
  let h = 2166136261;
  const s = String(text || "");
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return 1 + ((h >>> 0) % 7);
}

function monogram(name) {
  const clean = String(name || "").trim();
  if (!clean) return "微";
  const cjk = clean.match(/[\u4e00-\u9fff\u3400-\u4dbf]/);
  if (cjk) return cjk[0];
  const words = clean.match(/[A-Za-z0-9]+/g);
  if (words) {
    return (words.length > 1 ? words[0][0] + words[1][0] : words[0].slice(0, 2)).toUpperCase();
  }
  return Array.from(clean)[0] || "微";
}

// 头像里的图标：填 currentColor（头像的字色，--wx-on-accent），箭头那一笔是 .wx-glyph-ink（头像底色，--wx-hue-0），颜色都由 style.css 给，这里不写色值
function fileTransferGlyph(size) {
  const svg = svgEl("svg", {viewBox: "0 0 24 24", width: size, height: size, "aria-hidden": "true"});
  svg.append(
    svgEl("path", {
      d: "M4 6.5A1.8 1.8 0 0 1 5.8 4.7h4.1l1.8 1.9h6.5A1.8 1.8 0 0 1 20 8.4v9.1a1.8 1.8 0 0 1-1.8 1.8H5.8A1.8 1.8 0 0 1 4 17.5v-11Z",
      fill: "currentColor",
    }),
    svgEl("path", {
      class: "wx-glyph-ink", d: "M9.4 13h5.2m-2-2 2.2 2-2.2 2",
      fill: "none", "stroke-width": "1.8", "stroke-linecap": "round", "stroke-linejoin": "round",
    }),
  );
  return svg;
}

function groupGlyph(size) {
  const svg = svgEl("svg", {viewBox: "0 0 24 24", width: size, height: size, "aria-hidden": "true"});
  svg.append(
    svgEl("circle", {cx: "9", cy: "9", r: "2.8", fill: "currentColor"}),
    svgEl("circle", {cx: "15.5", cy: "9.8", r: "2.3", fill: "currentColor", "fill-opacity": ".82"}),
    svgEl("path", {d: "M4.4 17.5c.8-2.3 2.5-3.5 4.6-3.5s3.8 1.2 4.6 3.5", fill: "none", stroke: "currentColor", "stroke-width": "1.8", "stroke-linecap": "round"}),
    svgEl("path", {d: "M14.2 17.3c.5-1.6 1.6-2.5 3.1-2.5 1.2 0 2.2.7 2.8 2.1", fill: "none", stroke: "currentColor", "stroke-opacity": ".82", "stroke-width": "1.6", "stroke-linecap": "round"}),
  );
  return svg;
}

// 监控组头像里的文件夹：填 currentColor，颜色和浅色底都由 CSS 给（.wx-avatar.folder，取色板 --wx-hue-N），这里不写色值
function folderGlyph(size) {
  const svg = svgEl("svg", {viewBox: "0 0 24 24", width: size, height: size, "aria-hidden": "true"});
  svg.append(svgEl("path", {
    d: "M4 6.5A1.8 1.8 0 0 1 5.8 4.7h4.1l1.8 1.9h6.5A1.8 1.8 0 0 1 20 8.4v9.1a1.8 1.8 0 0 1-1.8 1.8H5.8A1.8 1.8 0 0 1 4 17.5v-11Z",
    fill: "currentColor",
  }));
  return svg;
}

// 微信 4.x 40x40（sm 为 36x36）圆角 6px 头像：文件传输助手/全部用微信绿文件夹图标，监控组（kind "folder"）浅色底 + 文件夹图标，其余按名称稳定着色 + 字首，右上角挂未读红标。
// opts.id 是微信号：字母方块上面叠一张真头像（/api/avatar），露出来才取；取不到（没有头像 404、数据坏的）就把图拿掉，露出方块，大小不变。
// 监控组、「全部」「全部会话」、文件传输助手不用真头像
export function avatarNode(name, kind = "", opts = {}) {
  const {small = false, unread = 0, id = ""} = opts;
  const box = el("span", small ? "wx-avatar sm" : "wx-avatar");
  box.setAttribute("aria-hidden", "true");
  const isTransfer = kind === "filehelper" || kind === "all" || name === "文件传输助手" || name === "File Transfer" || name === "全部" || name === "全部会话";
  if (kind === "folder") {
    box.classList.add("folder");
    box.dataset.hue = String(nameHue(name));
    box.append(folderGlyph(small ? 18 : 20));
  } else if (isTransfer) {
    box.dataset.hue = "0";
    box.append(fileTransferGlyph(small ? 18 : 20));
  } else if (kind === "self") {
    box.dataset.hue = "3";
    box.textContent = "我";
  } else {
    box.dataset.hue = String(nameHue(name));
    if (kind === "group-icon") box.append(groupGlyph(small ? 18 : 20));
    else box.textContent = monogram(name);
  }
  if (id && kind !== "folder" && !isTransfer) {
    const img = el("img", "wx-avatar-img");
    img.alt = "";
    img.loading = "lazy";  // 先于 src：几千行的列表只取露出来的
    img.decoding = "async";
    img.addEventListener("error", () => img.remove());
    img.src = "/api/avatar?u=" + encodeURIComponent(id);
    box.append(img);
  }
  const n = Number(unread) || 0;
  if (n > 0) {
    box.append(el("span", "wx-avatar-badge", n > 99 ? "99+" : String(n)));
  }
  return box;
}

const FILE_EXT_GROUP = {
  pdf: ["pdf", "PDF"],
  doc: ["doc", "DOC"], docx: ["doc", "DOC"], rtf: ["doc", "RTF"],
  xls: ["xls", "XLS"], xlsx: ["xls", "XLS"], csv: ["xls", "CSV"],
  ppt: ["ppt", "PPT"], pptx: ["ppt", "PPT"], key: ["ppt", "KEY"],
  zip: ["zip", "ZIP"], rar: ["zip", "RAR"], "7z": ["zip", "7Z"], gz: ["zip", "GZ"], tar: ["zip", "TAR"], dmg: ["zip", "DMG"], pkg: ["zip", "PKG"],
  txt: ["txt", "TXT"], md: ["txt", "MD"], json: ["txt", "JSON"], py: ["txt", "PY"], js: ["txt", "JS"], ts: ["txt", "TS"], log: ["txt", "LOG"],
};

function fileBadgeMeta(name, extHint = "") {
  const rawExt = (extHint || (String(name || "").includes(".") ? String(name).split(".").pop() : "") || "")
    .trim().replace(/^\./, "").toLowerCase();
  if (Object.hasOwn(FILE_EXT_GROUP, rawExt)) return FILE_EXT_GROUP[rawExt];
  const label = rawExt && /^[a-z0-9]{1,4}$/.test(rawExt) ? rawExt.toUpperCase() : "FILE";
  return ["file", label];
}

function miniWechatIcon() {
  const wrap = el("span", "wx-mini-icon");
  wrap.setAttribute("aria-hidden", "true");
  const svg = svgEl("svg", {viewBox: "0 0 16 16", width: "10", height: "10"});
  svg.append(svgEl("path", {
    d: "M8 2.5c-3.1 0-5.6 2.05-5.6 4.6 0 1.4.76 2.66 1.96 3.5L3.8 12.8l2.2-1.1c.64.16 1.31.25 2 .25 3.1 0 5.6-2.06 5.6-4.6S11.1 2.5 8 2.5Z",
    fill: "currentColor",
  }));
  wrap.append(svg);
  return wrap;
}

// 微信 4.x 原生文件卡片（260px 白卡、左侧双行文件名 + 大小、右侧折角扩展名色块、底栏「微信电脑版」）
export function fileCardNode({name, sizeText = "", href = "", ext = ""}) {
  const card = el(href ? "a" : "div", "wx-file-card");
  if (href) {
    card.href = href;
    card.download = "";
  }
  const main = el("div", "wx-file-main");
  const info = el("div", "wx-file-info");
  info.append(
    el("span", "wx-file-name", name || "未命名文件"),
    el("span", "wx-file-size", sizeText || (href ? "点击下载" : "微信文件")),
  );
  const [group, label] = fileBadgeMeta(name, ext);
  const badge = el("span", "wx-file-badge", label);
  badge.dataset.ext = group;
  badge.setAttribute("aria-hidden", "true");
  main.append(info, badge);

  const foot = el("div", "wx-file-foot");
  foot.append(miniWechatIcon(), el("span", "", href ? "微信电脑版 · 点击下载" : "微信电脑版"));
  card.append(main, foot);
  return card;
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

// 菜单栏 app 的窗口里有 wechatMonitor 这个通道（弹元宝登录窗口、选文件夹、退出微信、拖动窗口、自更新退出）；普通浏览器里没有
export const appBridge = () => window.webkit?.messageHandlers?.wechatMonitor;

/* ---------- 自更新链接校验与重启状态协调 ---------- */
const RELEASES = "https://github.com/Ray-hola/WeExporter/releases/";
export const releaseUrl = (url) => (typeof url === "string" && url.startsWith(RELEASES) ? url : "");
export const releasesHome = () => RELEASES;

const relaunch = {active: false, fromVer: "", targetVer: "", sawDown: false, startedAt: 0, notifiedBridge: false};
export const isRelaunching = () => relaunch.active;

export function markRelaunching(targetVer = "", fromVer = "") {
  if (!relaunch.active) {
    Object.assign(relaunch, {
      active: true,
      fromVer: fromVer || state.view.app?.version || "",
      targetVer: targetVer || state.view.app?.latest || "",
      sawDown: false,
      startedAt: Date.now(),
    });
  } else if (targetVer && !relaunch.targetVer) {
    relaunch.targetVer = targetVer;
  }
  if (!relaunch.notifiedBridge) {
    relaunch.notifiedBridge = true;
    appBridge()?.postMessage({action: "app-updating"});
  }
  const notice = byId("service-notice");
  if (notice) notice.hidden = true;
  const banner = byId("relaunch-notice");
  if (banner) {
    banner.hidden = false;
    banner.textContent = relaunch.targetVer
      ? `已安装新版本 ${relaunch.targetVer}，正在重新启动「微信监控转发」…`
      : "已安装新版本，正在重新启动「微信监控转发」…";
  }
}

// 设置向导顶部的内联更新条（#setup-update）：发行版可一键更新 / 重启并更新，源码/开发版保留 Release 页外链
let setupUpdateBusy = false;
export function fillUpdate(box, app, onChanged = null) {
  const latest = typeof app?.latest === "string" ? app.latest : "";
  const url = releaseUrl(app?.url);
  const canUpdate = Boolean(app?.can_update);
  const upd = app?.update ?? {};
  const uState = isRelaunching() || upd.state === "relaunching" ? "relaunching" : (upd.state || (latest ? "available" : ""));
  const show = Boolean(latest) || ["downloading", "verifying", "installing", "ready", "relaunching"].includes(uState);
  box.hidden = !show;
  if (!show) return;

  if (uState === "relaunching") markRelaunching(latest, app?.version);

  const key = JSON.stringify([latest, url, canUpdate, uState, upd.size, upd.progress, upd.error, upd.error_action, setupUpdateBusy]);
  if (box.dataset.key === key) return;
  box.dataset.key = key;

  if (!canUpdate) {
    if (!url) return box.replaceChildren(`有新版本 ${latest}`);
    const link = el("a", "", `有新版本 ${latest} — 前往 Release 页`);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener";
    box.replaceChildren(link);
    return;
  }

  const parts = [];
  const runAct = async (fn) => {
    if (setupUpdateBusy) return;
    setupUpdateBusy = true;
    box.dataset.key = "";
    try {
      const res = await fn();
      const nextApp = res?.app ?? res;
      if (res?.state === "relaunching" || nextApp?.update?.state === "relaunching") {
        markRelaunching(res?.version || latest, app?.version);
      } else if (nextApp && typeof nextApp === "object" && "version" in nextApp) {
        state.view.app = nextApp;
      }
      if (onChanged) onChanged();
    } catch (error) {
      toast(error.message, "error");
    } finally {
      setupUpdateBusy = false;
      render();
    }
  };

  if (uState === "relaunching") {
    parts.push(el("span", "", `已安装新版本${latest ? " " + latest : ""}，正在重新启动…`));
  } else if (uState === "downloading" || uState === "verifying" || uState === "installing") {
    const p = upd.progress;
    const text = uState === "downloading" && p?.total > 0
      ? `正在下载新版本 ${latest}（${fmtMb(p.done)} / ${fmtMb(p.total)} MB）…`
      : uState === "verifying" ? `正在校验新版本 ${latest}…`
      : uState === "installing" ? `正在替换应用程序…`
      : `正在下载新版本 ${latest}…`;
    parts.push(el("span", "", text));
    const bar = el("progress");
    bar.setAttribute("aria-label", "下载更新进度");
    if (uState === "downloading" && p?.total > 0) {
      bar.max = p.total;
      bar.value = p.done || 0;
    }
    parts.push(bar);
    if (uState === "downloading") {
      const cancel = el("button", "btn small", "取消");
      cancel.type = "button";
      cancel.disabled = setupUpdateBusy;
      cancel.addEventListener("click", () => runAct(() => api("app-update-cancel", {})));
      parts.push(cancel);
    }
  } else if (uState === "ready") {
    parts.push(el("span", "", `新版本 ${latest} 已下载就绪`));
    const apply = el("button", "btn small primary", "重启并更新");
    apply.type = "button";
    apply.disabled = setupUpdateBusy;
    apply.addEventListener("click", () => runAct(() => api("app-update-apply", {})));
    parts.push(apply);
  } else {
    const sizeNote = upd.size > 0 ? `（约 ${fmtMb(upd.size)} MB）` : "";
    parts.push(el("span", "", uState === "failed" && upd.error ? `更新到 ${latest} 失败：${upd.error}` : `有新版本 ${latest}${sizeNote}`));
    const start = el("button", "btn small primary", uState === "failed" ? "重试更新" : "一键更新");
    start.type = "button";
    start.disabled = setupUpdateBusy;
    start.addEventListener("click", () => runAct(() => api("app-update-start", {install: true})));
    parts.push(start);
    if (uState === "failed" && upd.error_action === "appmgmt") {
      const mgmt = el("button", "btn small", "打开 App 管理设置");
      mgmt.type = "button";
      mgmt.addEventListener("click", () => runAct(() => api("setup-run", {step: "appmgmt", action: "open"})));
      parts.push(mgmt);
    }
  }

  if (url && uState !== "relaunching") {
    const link = el("a", "", "Release 页");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener";
    parts.push(link);
  }
  box.replaceChildren(...parts);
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
    if (next.app?.update?.state === "relaunching") {
      markRelaunching(next.app?.latest, next.app?.version);
    } else if (relaunch.active) {
      const nextVer = next.app?.version || "";
      const upgraded = (relaunch.targetVer && nextVer === relaunch.targetVer)
        || (relaunch.fromVer && nextVer && nextVer !== relaunch.fromVer)
        || relaunch.sawDown;
      if (upgraded) {
        location.reload();
        return;
      }
    }
    if (seen !== localEdits) for (const key of LOCAL) next[key] = state.view[key];
    state.view = next;
    state.connected = true;
    byId("service-notice").hidden = relaunch.active || !(next.error && next.setup?.state === "error");
    byId("service-notice").textContent = next.error ?? "";
  } catch {
    csrf = "";
    if (relaunch.active && Date.now() - relaunch.startedAt < 45000) {
      relaunch.sawDown = true;
      byId("service-notice").hidden = true;
    } else {
      if (relaunch.active) {
        relaunch.active = false;
        const banner = byId("relaunch-notice");
        if (banner) banner.hidden = true;
      }
      state.connected = false;
      byId("service-notice").hidden = false;
      byId("service-notice").textContent = "连不上本机服务。请确认菜单栏 app 或终端里的 ./start.sh 还在运行。";
    }
  }
  render();
  setTimeout(poll, relaunch.active ? 1000 : 2000);
}
export function startPolling() {
  poll();
}
