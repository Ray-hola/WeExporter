// 设置页：左栏五个栏目（通用 · 提醒 · 账号 · 微信数据 · 数据接口），右栏是选中的那一栏。地址 #settings/<栏目>。
// 目的地独立成了一页（#destinations，列表和对话框在 destinations.js），拉取口的开关、地址也在那一页，但读、存设置还在这里（loadFeedSettings）；
// 提取密钥、重新签名这些在设置向导里（js/setup.js，#setup）
import {
  byId, el, toast, api, changed, state, groups, setupFlags, appBridge, pill,
  releaseUrl, releasesHome, isRelaunching, markRelaunching, fmtMb, taipei,
  POLL_CHOICES, fmtPoll, render, setLocal,
} from "./core.js";

const SECTIONS = ["general", "alerts", "account", "wechat", "api"];
const FOLDERS = ["archive_dir", "channels_dir"];  // 存放位置：消息 JSON、视频号下载
// 存放位置改了的提示：先是这句原话，再说换了哪个文件夹会怎样（视频号页、清理都只看现在的文件夹）
const NOTICE = "只影响以后的新文件，已有的不搬";
const MOVED = {archive_dir: "旧文件夹里的 JSON 不再按「保留多久」清理。", channels_dir: "视频号页只列新文件夹里的下载。"};
let current = null;  // 最近一次读到、存好的设置；存不进去时控件回到它
let edits = 0;       // 存设置时前后各加一：读设置的请求在路上时存过，读回来的可能是旧的，不用
const filled = {};   // 存放位置输入框上次填进去的值：和它不一样就是正在改，别盖掉
let notifyRows = new Map();  // 组 id → 这一行的开关和小字，就地改，焦点不丢
let keysBusy = false;  // 取图片密钥时（会弹系统密码框）不让重复点
let updateBusy = "";   // "check" | "start" | "apply" | "cancel" | ""
let primaryMode = "";  // "start" | "apply" | "retry-start" | "retry-check" | ""

/* ---------- 路由（app.js 调） ---------- */
// moveFocus：在设置页里换栏目，焦点到这一栏的标题
export function renderSettings(section, moveFocus = false) {
  if (!SECTIONS.includes(section)) {
    history.replaceState(null, "", "#settings/general");  // #settings、不认识的栏目
    section = "general";
  }
  for (const pane of byId("settings-view").querySelectorAll("[data-section-pane]")) pane.hidden = pane.dataset.sectionPane !== section;
  for (const a of byId("settings-nav").querySelectorAll("a")) a.setAttribute("aria-current", a.dataset.section === section ? "page" : "false");
  // 每次打开都重新读：开机自动启动在菜单栏 app 的菜单里也能改（app 直接存进设置）。读回来之前先用轮询带来的（renderSettingsLive），免得下拉框先显示第一项
  if (section === "general" || section === "alerts") loadSettings(true);
  if (section === "account") loadAccount();
  if (section === "api") loadSources();
  renderSettingsLive();
  if (moveFocus) byId("set-" + section).querySelector("h2").focus();
}

// 目的地页（#destinations）里的拉取口开关、地址：进那一页时重读，读回来之前先用轮询带来的（renderSettingsLive）
export function loadFeedSettings() {
  return loadSettings(true);
}

// 每次轮询后：微信数据各项、版本与更新、各组的提醒开关、JSON 文件夹、拉取口状态；还没读到过设置就先用轮询带来的填上
export function renderSettingsLive() {
  if (!current && state.view.settings) fill(state.view.settings, true);
  renderEnv();
  renderUpdateCard(state.view.app);
  renderNotify();
  if (state.view.archive_dir) byId("archive-dir").textContent = state.view.archive_dir;
  const origin = location.protocol.startsWith("http") ? location.origin : "http://127.0.0.1:8765";
  byId("api-example").textContent = `GET ${origin}/api/messages?chat=会话名&limit=50`;
  renderFeedState();
}

/* ---------- 通用 → 版本与更新（#s-update） ---------- */
const putText = (node, text) => { if (node.textContent !== text) node.textContent = text; };

function renderUpdateCard(app) {
  const ver = typeof app?.version === "string" && app.version ? app.version : "—";
  const devSource = app?.bundled === false;
  const canUpdate = Boolean(app?.can_update);
  const latest = typeof app?.latest === "string" ? app.latest : "";
  const url = releaseUrl(app?.url);
  const upd = app?.update ?? {};
  const rawState = upd.state || (latest ? "available" : "idle");
  const uState = isRelaunching() || rawState === "relaunching" ? "relaunching"
    : updateBusy === "check" ? "checking"
    : rawState;

  if (uState === "relaunching") markRelaunching(latest, ver);

  putText(byId("s-update-ver"), `当前版本 ${ver}` + (devSource ? " · 源码运行" : ""));
  byId("s-auto-update-wrap").hidden = !canUpdate;

  const statusPill = byId("s-update-pill");
  const desc = byId("s-update-desc");
  const progWrap = byId("s-update-progress-wrap");
  const prog = byId("s-update-progress");
  const errBox = byId("s-update-error");
  const primary = byId("s-update-primary");
  const checkBtn = byId("s-update-check");
  const cancelBtn = byId("s-update-cancel");
  const appmgmtBtn = byId("s-update-appmgmt");
  const linkBtn = byId("s-update-link");
  const notesWrap = byId("s-update-notes-wrap");
  const notesPre = byId("s-update-notes");

  let pillMode = "idle", pillText = "", showPill = false;
  let descText = "", errText = "";
  let showProg = false;
  let pLabel = "", pMode = "";
  let showCheck = true, showCancel = false, showAppmgmt = false, showLink = false, linkText = "打开 Release 页";

  if (uState === "relaunching") {
    showPill = true;
    pillMode = "running";
    pillText = "正在重启…";
    descText = `已安装新版本${latest ? " " + latest : ""}，正在重新启动「微信监控转发」…`;
    showCheck = false;
  } else if (uState === "checking") {
    showPill = true;
    pillMode = "idle";
    pillText = "正在检查更新…";
    descText = "正在连接 GitHub Release 检查新版本…";
  } else if (uState === "downloading" || uState === "verifying" || uState === "installing") {
    showPill = true;
    pillMode = "running";
    pillText = uState === "downloading" ? "正在下载" : uState === "verifying" ? "正在校验" : "正在安装";
    showProg = true;
    showCheck = false;
    const p = upd.progress;
    if (uState === "downloading" && Number(p?.total) > 0) {
      prog.max = p.total;
      prog.value = p.done || 0;
      descText = `正在下载新版本 ${latest}（${fmtMb(p.done || 0)} / ${fmtMb(p.total)} MB）…`;
    } else {
      prog.removeAttribute("value");
      descText = uState === "verifying" ? `正在解压并校验 ${latest || "新版本"} 的应用签名…`
        : uState === "installing" ? "正在原子替换应用程序…"
        : `正在准备下载 ${latest || "新版本"}…`;
    }
    showCancel = uState === "downloading";
  } else if (uState === "ready" && canUpdate) {
    showPill = true;
    pillMode = "running";
    pillText = `新版本 ${latest} 已下载就绪`;
    descText = "安装包已下载并校验通过。重启后若提示需要磁盘权限，在设置向导第 1 步重新勾选一次即可，数据库密钥和监控记录都会保留。";
    pLabel = "重启并更新";
    pMode = "apply";
    showLink = Boolean(url);
    linkText = "Release 页";
  } else if (uState === "failed") {
    showPill = true;
    pillMode = "error";
    pillText = "更新未完成";
    errText = upd.error || "检查或下载更新失败，请稍后重试。";
    if (canUpdate && latest) {
      pLabel = "重试";
      pMode = "retry-start";
    } else {
      pLabel = "重试";
      pMode = "retry-check";
      showCheck = false;
    }
    showAppmgmt = upd.error_action === "appmgmt";
    showLink = true;
    linkText = "前往 Release 页手动下载";
  } else if (latest) {
    if (canUpdate) {
      showPill = true;
      pillMode = "running";
      pillText = `发现新版本 ${latest}`;
      descText = upd.size > 0 ? `安装包约 ${fmtMb(upd.size)} MB，下载校验后自动替换并重启。` : "下载校验后自动替换并重启。";
      pLabel = "一键更新";
      pMode = "start";
      showLink = Boolean(url);
      linkText = "Release 页";
    } else {
      showPill = true;
      pillMode = "idle";
      pillText = `GitHub 上有新版本 ${latest}`;
      descText = devSource
        ? "当前从源码目录运行，不自动替换文件；请在终端用 git pull 更新源码，或打开 Release 页查看发行版。"
        : "可前往 GitHub Release 页下载最新发行版安装包。";
      showLink = Boolean(url);
      linkText = "打开 Release 页";
    }
  } else {
    const checked = Number(upd.checked_at) > 0 ? `（上次检查 ${taipei(upd.checked_at).time}）` : "";
    if (uState === "up_to_date" || checked) {
      showPill = true;
      pillMode = "running";
      pillText = "已是最新版本";
    }
    descText = checked ? `当前已是最新版本${checked}。` : (state.connected ? "可随时检查 GitHub 上的最新发行版。" : "");
    showLink = Boolean(url);
    linkText = "Release 页";
  }

  statusPill.hidden = !showPill;
  if (showPill && (statusPill.dataset.mode !== pillMode || statusPill.lastElementChild.textContent !== pillText)) {
    pill(statusPill, pillMode, pillText);
  }
  desc.hidden = !descText;
  putText(desc, descText);
  progWrap.hidden = !showProg;
  errBox.hidden = !errText;
  putText(errBox, errText);

  primaryMode = pMode;
  primary.hidden = !pMode;
  if (pMode) {
    putText(primary, pLabel);
    primary.disabled = Boolean(updateBusy);
  }
  checkBtn.hidden = !showCheck;
  checkBtn.disabled = Boolean(updateBusy) || !state.connected;
  putText(checkBtn, updateBusy === "check" ? "检查中…" : "检查更新");

  cancelBtn.hidden = !showCancel;
  cancelBtn.disabled = updateBusy === "cancel";
  appmgmtBtn.hidden = !showAppmgmt;

  const targetHref = url || releasesHome();
  linkBtn.hidden = !showLink;
  if (showLink) {
    if (linkBtn.getAttribute("href") !== targetHref) linkBtn.setAttribute("href", targetHref);
    putText(linkBtn, linkText);
  }

  const notes = typeof upd.notes === "string" ? upd.notes.trim() : "";
  notesWrap.hidden = !notes;
  if (notes) putText(notesPre, notes);
}

async function runUpdateCall(kind, endpoint, payload = {}) {
  if (updateBusy) return;
  updateBusy = kind;
  renderSettingsLive();
  try {
    const res = await api(endpoint, payload);
    const nextApp = res?.app ?? res;
    if (res?.state === "relaunching" || nextApp?.update?.state === "relaunching") {
      markRelaunching(res?.version || state.view.app?.latest, state.view.app?.version);
    } else if (nextApp && typeof nextApp === "object" && "version" in nextApp) {
      state.view.app = nextApp;
      if (kind === "check" && !nextApp.latest && nextApp.update?.state !== "failed") {
        toast(`当前已是最新版本（${nextApp.version}）。`);
      }
    }
  } catch (error) {
    toast(error.message, "error");
  } finally {
    updateBusy = "";
    render();
  }
}

/* ---------- 通用、提醒：读、填、存 ---------- */
// reset：刚打开这一栏（正在改的存放位置、上次的错误提示都不要了）；窗口回到前台时重读不 reset，正在填的留着
async function loadSettings(reset = false) {
  const seen = edits;
  try {
    const s = await api("settings");
    if (seen === edits) fill(s, reset);
  } catch (error) {
    toast(error.message, "error");
  }
}

// 菜单栏 app 的菜单里改了开机自动启动：窗口回到前台时，正看着「通用」「提醒」就重读
function reloadIfShown() {
  if (document.visibilityState === "hidden" || byId("settings-view").hidden) return;
  if (!byId("set-general").hidden || !byId("set-alerts").hidden) loadSettings();
}

// reset：刚打开这一栏，正在改的存放位置、上次的错误提示都不要了
function fill(s, reset = false) {
  current = s;
  // 值没变就不写：正在一段段输入的时间框，写一次会打断输入
  const value = (id, v) => { if (byId(id).value !== v) byId(id).value = v; };
  value("s-poll", String(s.poll_sec));
  value("s-retention", String(s.retention_days));
  value("s-quiet-from", s.quiet.from);
  value("s-quiet-to", s.quiet.to);
  byId("s-login").checked = s.launch_at_login;
  byId("s-auto-update").checked = s.auto_download_update ?? true;
  byId("s-badge").checked = s.badge;
  byId("s-errors").checked = s.notify_errors;
  byId("s-quiet-on").checked = s.quiet.on;
  for (const key of FOLDERS) {
    const input = byId("s-" + key);
    input.closest("form").querySelector("code").textContent = s[key];
    if (reset || input.value === filled[key]) {
      input.value = filled[key] = s[key];
      input.removeAttribute("aria-invalid");
    }
  }
  fillFeed(s.feed ?? FEED, reset);
  if (reset) byId("s-dirs-error").hidden = byId("s-quiet-error").hidden = byId("s-feed-error").hidden = true;
}

// 改一项存一项：只发这一项，服务端合并进现在的设置。不合法时服务端说是哪项：有 errorBox 写在这一栏里，没有就弹提示条；控件回到存着的值。
// 回应里多一项 feed_state：保存后拉取口实际的状态（同 /api/state.feed），拉取口的提示按它说，不按设置说
async function save(patch, errorBox = null) {
  edits++;
  try {
    const {feed_state: feed, ...saved} = await api("settings-save", patch);
    if (feed) state.view.feed = feed;
    if (errorBox) errorBox.hidden = true;
    setLocal("settings", saved);  // 组设置里「跟随全局（…）」马上用新的
    fill(saved);
    return saved;
  } catch (error) {
    if (errorBox) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    } else {
      toast(error.message, "error");
    }
    if (current) fill(current);
    return null;
  } finally {
    edits++;
  }
}

// 存放位置：浏览器里填路径（回车或「保存」），app 里「更改…」选好后由 folder-picked 事件交回来
async function saveFolder(key, path) {
  const input = byId("s-" + key);
  if (path === current?.[key]) {  // 没改
    input.value = filled[key] = path;
    input.removeAttribute("aria-invalid");
    return;
  }
  const saved = await save({[key]: path}, byId("s-dirs-error"));
  if (!saved) {
    input.setAttribute("aria-invalid", "true");
    if (!input.closest("[hidden]")) input.focus();
    return;
  }
  input.value = filled[key] = saved[key];
  input.removeAttribute("aria-invalid");
  toast(`${NOTICE}。${MOVED[key]}`);
}

// 保留多久改短（或从「一直留」改成按天、或不知道现在是多少）：下一次清理就会删，先问；改长不问
async function saveRetention(select) {
  const days = Number(select.value);
  const now = current?.retention_days;
  if (days && !(now && days >= now) && !window.confirm(`保留改成 ${days} 天：下一次清理（控制台启动时，和有组在监控时每天一次）`
    + `会删掉 ${days} 天前的监控记录和存下的 JSON。监控记录里收藏的消息会留着。继续？`)) {
    select.value = String(now ?? 30);
    return;
  }
  if (await save({retention_days: days})) toast("已保存。");
}

/* ---------- 提醒：各组新消息通知（就是组设置里的「提醒」） ---------- */
// 组增删、改名才整个重画；开关、状态就地改（正在存的那个不动），焦点不丢
function renderNotify() {
  const list = groups();
  byId("s-notify-empty").hidden = list.length > 0;
  if (changed("settings-notify", list.map((g) => [g.id, g.name]))) {
    notifyRows = new Map(list.map((g) => [g.id, notifyRow(g)]));
    byId("s-notify-list").replaceChildren(...[...notifyRows.values()].map((r) => r.li));
  }
  for (const g of list) {
    const row = notifyRows.get(g.id);
    if (!row) continue;
    if (!row.box.disabled && row.box.checked !== Boolean(g.notify)) row.box.checked = Boolean(g.notify);
    const sub = g.running ? `监控中 · 每 ${fmtPoll(g.poll_sec_effective ?? 30)}` : "已暂停";
    if (row.sub.textContent !== sub) row.sub.textContent = sub;
  }
}

function notifyRow(g) {
  const box = el("input");
  box.type = "checkbox";
  box.setAttribute("role", "switch");
  box.addEventListener("change", () => setNotify(g.id, box));
  const sub = el("small");
  const words = el("span");
  words.append(el("span", "notify-name", g.name), sub);
  const label = el("label", "switch");
  label.append(box, words);
  const li = el("li");
  li.append(label);
  return {li, box, sub};
}

async function setNotify(gid, box) {
  const g = groups().find((x) => x.id === gid);
  if (!g) return;
  const on = box.checked;
  box.disabled = true;
  try {
    // group-save 是整组替换：发 /api/state 里这个组的全部字段，只改 notify（只发 notify 会把会话、目的地、过滤清掉）
    const r = await api("group-save", {...g, notify: on});
    setLocal("monitor", r.monitor);  // 拨之前发出去的轮询晚回来也不会把它拨回去（见 core.js）
    toast(on ? `「${g.name}」来新消息会弹通知。` : `「${g.name}」不再弹通知。`);
  } catch (error) {
    box.checked = !on;
    toast(error.message, "error");
  } finally {
    box.disabled = false;
    render();
  }
}

/* ---------- 拉取口（在目的地页）、数据接口里的来源 ---------- */
const FEED = {on: false, host: "127.0.0.1", port: 8766};
const feedNow = () => current?.feed ?? FEED;

// 开关、地址框（正在改的不盖掉）、不是 127.0.0.1 时的提示、curl 示例都跟着存好的设置
function fillFeed(feed, reset) {
  byId("s-feed-on").checked = feed.on;
  const input = byId("s-feed-addr");
  const addr = `${feed.host}:${feed.port}`;
  if (reset || input.value === filled.feed) {
    input.value = filled.feed = addr;
    input.removeAttribute("aria-invalid");
  }
  const lan = byId("s-feed-lan");
  lan.hidden = feed.host === "127.0.0.1";
  lan.textContent = `拉取口监听 ${feed.host}：同一个局域网（或 Tailscale）里的设备也能连上来（仍然要拉取令牌）。`
    + "明文传输，令牌也是明文：只在信得过的网络里开。只在这台 Mac 上用就改回 127.0.0.1。";
  // 监听 0.0.0.0 时本机用 127.0.0.1 连
  const host = feed.host === "0.0.0.0" ? "127.0.0.1" : feed.host;
  byId("feed-curl").textContent = `curl -H "Authorization: Bearer <令牌>" "http://${host}:${feed.port}/v1/feed/next?after=0&limit=10"`;
}

// 拉取口现在的状态（/api/state 的 feed）：没开 / 在运行 · 地址 / 起不来的原因
function renderFeedState() {
  const feed = state.view.feed;
  const [mode, text] = !feed?.on ? ["idle", "没开"] : feed.error ? ["error", feed.error] : feed.running ? ["running", `在运行 · ${feed.address}`] : ["idle", "正在启动…"];
  const box = byId("feed-state");
  if (box.dataset.mode !== mode || box.lastElementChild.textContent !== text) pill(box, mode, text);
}

async function saveFeed(patch) {
  const {on, host, port} = {...feedNow(), ...patch};
  const saved = await save({feed: {on, host, port}}, byId("s-feed-error"));
  if (saved) renderFeedState();
  return saved;
}

// 存好拉取口之后的提示：按实际起没起来说（settings-save 回的 feed_state）；起不来的开着时每分钟自动再试
function feedToast(saved) {
  const feed = state.view.feed;
  if (!saved.feed.on) return toast("拉取口关了。");
  if (feed?.running) return toast(`拉取口在运行 · ${feed.address}`);
  if (feed?.error) return toast(`已保存。${feed.error}（开着的话每分钟再试一次）`, "error");
  toast("已保存，拉取口正在启动…");
}

// 地址写成「IP:端口」；格式不对就地说，合不合法（公网地址、端口和控制台一样）由服务端说
async function saveFeedAddr() {
  const input = byId("s-feed-addr");
  const box = byId("s-feed-error");
  const m = /^\s*(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})\s*$/.exec(input.value);
  if (!m) {
    box.textContent = "地址要写成「IP:端口」，比如 127.0.0.1:8766。";
    box.hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.focus();
    return;
  }
  const [host, port] = [m[1], Number(m[2])];
  if (host === feedNow().host && port === feedNow().port) {
    input.value = filled.feed = `${host}:${port}`;
    input.removeAttribute("aria-invalid");
    box.hidden = true;
    return;
  }
  const saved = await saveFeed({host, port});
  if (!saved) {
    input.setAttribute("aria-invalid", "true");
    input.focus();
    return;
  }
  input.value = filled.feed = `${saved.feed.host}:${saved.feed.port}`;
  input.removeAttribute("aria-invalid");
  if (saved.feed.on) feedToast(saved);
  else toast("已保存。");
}

// 来源（现在只有本机微信）：就绪 / 要初始化 / 出错
const SOURCE_STATES = {ready: "就绪", needs_init: "要初始化", error: "出错"};
async function loadSources() {
  try {
    const list = await api("sources");
    byId("source-list").replaceChildren(...list.map((src) => {
      const li = el("li");
      li.dataset.state = src.state;
      const words = el("span");
      words.append(el("span", "source-name", `${src.name} · ${Object.hasOwn(SOURCE_STATES, src.state ?? "") ? SOURCE_STATES[src.state] : src.state}`));
      if (src.detail) words.append(el("small", "", src.detail));
      li.append(el("i"), words);
      return li;
    }));
  } catch (error) {
    toast(error.message, "error");
  }
}

async function copyText(button, text) {
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "已复制";
    setTimeout(() => { button.textContent = "复制"; }, 2000);
  } catch {
    // 复制不了（比如不是 127.0.0.1 打开的页面）：选中，手动复制
    getSelection().selectAllChildren(byId("feed-curl"));
  }
}

/* ---------- 账号：元宝 ---------- */
// 登录状态跟着视频号接口走（/api/channels 的 yuanbao）
async function loadAccount() {
  try {
    const {yuanbao} = await api("channels");
    const ok = yuanbao.logged_in && !yuanbao.expired;
    pill(byId("yuanbao-state"), ok ? "running" : "error", yuanbao.expired ? "元宝登录过期了" : yuanbao.logged_in ? "元宝已登录" : "还没登录元宝");
    const login = byId("yuanbao-login");
    login.textContent = ok ? "重新登录元宝" : "登录元宝";
    login.className = ok ? "btn small" : "btn small primary";
  } catch (error) {
    pill(byId("yuanbao-state"), "idle", "读不到登录状态");
    toast(error.message, "error");
  }
}

/* ---------- 微信数据：各项是否就绪、图片密钥（提取密钥在设置向导里） ---------- */
const ENV_TIPS = {
  installed: ["已安装", "在项目目录运行 ./install.sh"],
  wechat: ["正在运行", "没在运行：提取密钥时才需要"],
  keys: ["已提取", "到「设置向导」里提取"],
  cards: ["链接、文件、合并转发等卡片还原成完整内容", "当前 wechat-cli 不支持；运行 ./install.sh 后重启控制台"],
  images: ["监控、会话里能看图片", "点下面「获取图片密钥」；视频不需要"],
  voice: ["监控、会话里能播语音", "运行 ./install.sh 装语音解码库，再重启控制台"],
};

function renderEnv() {
  const flags = setupFlags();
  for (const li of byId("env-list").children) {
    const ok = flags[li.dataset.key];
    li.dataset.ok = state.connected ? String(ok) : "";
    li.querySelector("small").textContent = ENV_TIPS[li.dataset.key][ok ? 0 : 1];
  }
  byId("image-key").hidden = !flags.cards || flags.images;
  byId("image-key").disabled = keysBusy || !flags.wechat;
}

async function getImageKey() {
  if (keysBusy) return;
  keysBusy = true;
  render();
  toast("正在找图片密钥，可能会弹出系统密码框（用来读取微信内存）…");
  try {
    const r = await api("image-key", {});
    toast(`图片密钥已保存（来源：${r.source}）。重新查询就能看到图片。`);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    keysBusy = false;
    render();
  }
}

export function init() {
  byId("s-poll").append(...POLL_CHOICES.map((sec) => new Option(fmtPoll(sec), String(sec))));
  const bind = (id, patch, errorBox) => byId(id).addEventListener("change", async (event) => {
    if (await save(patch(event.target), errorBox)) toast("已保存。");
  });
  bind("s-poll", (n) => ({poll_sec: Number(n.value)}));
  byId("s-retention").addEventListener("change", (event) => saveRetention(event.target));
  bind("s-login", (n) => ({launch_at_login: n.checked}));
  bind("s-auto-update", (n) => ({auto_download_update: n.checked}));
  bind("s-badge", (n) => ({badge: n.checked}));
  bind("s-errors", (n) => ({notify_errors: n.checked}));
  bind("s-quiet-on", (n) => ({quiet: {on: n.checked}}), byId("s-quiet-error"));
  for (const [id, key, word] of [["s-quiet-from", "from", "开始"], ["s-quiet-to", "to", "结束"]]) {
    byId(id).addEventListener("change", async (event) => {
      const box = byId("s-quiet-error");
      // 时间框正在改（清掉了一段）时值是空的：先不存，说一声
      if (!event.target.value) {
        box.textContent = `免打扰的${word}时间没填完整。`;
        box.hidden = false;
        return;
      }
      if (await save({quiet: {[key]: event.target.value}}, box)) toast("已保存。");
    });
  }

  // 版本与更新按钮事件
  byId("s-update-check").addEventListener("click", () => runUpdateCall("check", "app-update-check", {}));
  byId("s-update-cancel").addEventListener("click", () => runUpdateCall("cancel", "app-update-cancel", {}));
  byId("s-update-primary").addEventListener("click", () => {
    if (primaryMode === "start" || primaryMode === "retry-start") runUpdateCall("start", "app-update-start", {install: true});
    else if (primaryMode === "apply") runUpdateCall("apply", "app-update-apply", {});
    else if (primaryMode === "retry-check") runUpdateCall("check", "app-update-check", {});
  });
  byId("s-update-appmgmt").addEventListener("click", () => {
    api("setup-run", {step: "appmgmt", action: "open"}).catch((e) => toast(e.message, "error"));
  });

  // 存放位置：有 app 通道时显示路径和「更改…」，没有时是输入框
  const app = Boolean(appBridge());
  for (const form of byId("set-general").querySelectorAll("form.folder")) {
    const key = form.dataset.key;
    form.querySelector(".folder-edit").hidden = app;
    form.querySelector(".folder-show").hidden = !app;
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      saveFolder(key, byId("s-" + key).value.trim());
    });
    form.querySelector(".folder-show button").addEventListener("click", () => appBridge()?.postMessage({action: "pick-folder", key}));
  }
  // app 选好文件夹交回来；取消时什么都不发
  window.addEventListener("folder-picked", (event) => {
    const {key, path} = event.detail ?? {};
    if (FOLDERS.includes(key) && typeof path === "string" && path) saveFolder(key, path);
  });

  // 元宝：app 里弹登录窗口，浏览器里只能手动粘贴 Cookie
  byId("yuanbao-login").addEventListener("click", () => {
    if (appBridge()) {
      appBridge().postMessage({action: "yuanbao-login"});
      toast("在弹出的窗口里登录元宝，登录好会自动保存。");
    } else {
      byId("yuanbao-manual").open = true;
      byId("yuanbao-cookie").focus();
    }
  });
  byId("yuanbao-cookie-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("yuanbao-cookie", {cookie: byId("yuanbao-cookie").value});
      byId("yuanbao-cookie").value = "";
      byId("yuanbao-manual").open = false;
      toast("元宝登录信息存好了");
      loadAccount();
    } catch (error) {
      toast(error.message, "error");
    }
  });
  // app 存好登录信息后发这个事件
  window.addEventListener("yuanbao-login", loadAccount);

  window.addEventListener("focus", reloadIfShown);
  document.addEventListener("visibilitychange", reloadIfShown);

  byId("image-key").addEventListener("click", getImageKey);
  byId("archive-open").addEventListener("click", () => api("archive-reveal", {}).catch((e) => toast(e.message, "error")));

  // 目的地页：拉取口开关、地址、复制 curl
  byId("s-feed-on").addEventListener("change", async (event) => {
    const saved = await saveFeed({on: event.target.checked});
    if (saved) feedToast(saved);
  });
  byId("s-feed-form").addEventListener("submit", (event) => {
    event.preventDefault();
    saveFeedAddr();
  });
  byId("feed-copy").addEventListener("click", (event) => copyText(event.currentTarget, byId("feed-curl").textContent));
}
