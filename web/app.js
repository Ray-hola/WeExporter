const byId = (id) => document.getElementById(id);
let csrf = "";
let view = {setup: {}, monitor: {}, destinations: []};
let connected = false;
let sessions = [];
let sessionsLoaded = false;
let loadingSessions = false;
let watchedSet = new Set();
let busy = false;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

let toastTimer = 0;
function toast(text, tone = "") {
  const box = byId("toast");
  box.textContent = text;
  box.dataset.tone = tone;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, tone === "error" ? 6000 : 3200);
}

async function api(path, payload) {
  const options = {cache: "no-store", headers: {Accept: "application/json"}};
  if (payload !== undefined) {
    if (!csrf) csrf = (await api("state")).csrf;
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.headers["X-Console-Token"] = csrf;
    options.body = JSON.stringify(payload);
  }
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error ?? "本机服务请求失败。");
  return data;
}

// 轮询每 2 秒重绘；内容没变就不动 DOM，免得打断焦点和滚动
const painted = {};
function changed(key, value) {
  const json = JSON.stringify(value);
  if (painted[key] === json) return false;
  painted[key] = json;
  return true;
}

/* ---------- 状态轮询 ---------- */
async function poll() {
  try {
    const state = await api("state");
    csrf = state.csrf;
    view = state;
    connected = true;
    byId("service-notice").hidden = !(state.error && state.setup?.state === "error");
    byId("service-notice").textContent = state.error ?? "";
  } catch {
    csrf = "";
    connected = false;
    byId("service-notice").hidden = false;
    byId("service-notice").textContent = "连不上本机服务。请确认终端里的 ./start.sh 仍在运行。";
  }
  render();
  setTimeout(poll, 2000);
}

function render() {
  renderGate();
  renderRun();
  renderFigures();
  renderDestinations();
  renderActivity();
  renderEnv();
  if (sessionsLoaded && changed("sessionStats", view.monitor?.stats ?? {})) renderSessions();
}

const ready = () => view.setup?.state === "ready";
const running = () => Boolean(view.monitor?.running);
const watchedCount = () => sessionsLoaded ? watchedSet.size : (view.monitor?.watched ?? []).length;

function renderGate() {
  const showSetup = connected && !ready();
  byId("setup").hidden = !showSetup;
  byId("console").hidden = !connected || !ready();
  byId("views").hidden = !connected || !ready();
  if (ready() && !sessionsLoaded && !loadingSessions) loadSessions();
  if (!showSetup) return;
  const flags = setupFlags();
  for (const li of byId("setup-steps").children) li.dataset.ok = String(flags[li.dataset.key]);
  const btn = byId("init-run");
  btn.disabled = busy || !flags.installed || !flags.wechat;
  btn.textContent = busy ? "等待系统密码框…" : "提取密钥";
}

function setupFlags() {
  const state = view.setup?.state ?? "not_installed";
  return {
    installed: state !== "not_installed",
    wechat: Boolean(view.setup?.wechat_running),
    keys: state === "ready",
    cards: Boolean(view.setup?.cards),
    images: Boolean(view.setup?.images),
    voice: Boolean(view.setup?.voice),
  };
}

function renderRun() {
  const box = byId("run-state");
  const monitor = view.monitor ?? {};
  let text;
  if (!connected) {
    box.dataset.mode = "offline";
    text = "未连接本机服务";
  } else if (running()) {
    box.dataset.mode = "running";
    text = `运行中 · 每 ${monitor.poll_sec ?? 5} 秒检查` + (monitor.last_check ? ` · 上次 ${monitor.last_check}` : "");
  } else {
    box.dataset.mode = "idle";
    text = !ready() ? "未就绪" : watchedCount() ? "未在监控" : "先选要监控的会话";
  }
  box.lastElementChild.textContent = text;
  const toggle = byId("run-toggle");
  toggle.textContent = running() ? "停止监控" : "开始监控";
  toggle.classList.toggle("primary", !running());
  toggle.hidden = connected && !ready() && !running();
  toggle.disabled = busy || !connected || (!running() && (!ready() || !watchedCount()));
}

function renderFigures() {
  const stats = Object.values(view.monitor?.stats ?? {});
  byId("fig-watched").textContent = watchedCount();
  byId("fig-dests").textContent = (view.destinations ?? []).length;
  byId("fig-forwarded").textContent = stats.reduce((sum, s) => sum + (s.forwarded || 0), 0);
  byId("filter-watched").textContent = `已选 ${watchedSet.size}`;
}

const ENV_TIPS = {
  cards: ["链接、文件、合并转发等卡片会还原成完整内容", "当前用的 wechat-cli 不支持还原卡片；在项目目录运行 ./install.sh 后重启控制台"],
  images: ["查询历史时显示图片缩略图，点开看大图", "点右边「获取图片密钥」；视频不需要密钥"],
  voice: ["查询历史时语音消息可以直接播放", "在项目目录运行 ./install.sh 安装语音解码库，再重启控制台"],
};

function renderEnv() {
  const flags = setupFlags();
  for (const li of byId("env-list").children) {
    li.dataset.ok = connected ? String(flags[li.dataset.key]) : "";
    li.title = ENV_TIPS[li.dataset.key]?.[flags[li.dataset.key] ? 0 : 1] ?? (flags[li.dataset.key] ? "正常" : "待完成");
  }
  byId("reinit").hidden = !connected || !ready();
  byId("reinit").disabled = busy || !flags.wechat;
  byId("image-key").hidden = !connected || !ready() || !flags.cards || flags.images;
  byId("image-key").disabled = busy || !flags.wechat;
}

/* ---------- 运行开关 ---------- */
byId("run-toggle").addEventListener("click", async () => {
  const wasRunning = running();
  busy = true;
  renderRun();
  try {
    view.monitor = await api(wasRunning ? "monitor-stop" : "monitor-start", {});
    if (wasRunning) toast("已停止监控。");
    else toast((view.destinations ?? []).length ? "监控已启动。" : "监控已启动。还没有目的地，新消息只记录不转发。");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    busy = false;
    render();
  }
});

/* ---------- 初始化 ---------- */
async function runInit() {
  if (busy) return;
  busy = true;
  byId("setup-error").hidden = true;
  render();
  toast("请在弹出的系统对话框里输入本机密码…");
  try {
    await api("init", {});
    toast("密钥已提取，可以开始了。");
    sessionsLoaded = false;
  } catch (error) {
    // 引导页上常驻显示，页脚「重新提取」时用提示条
    byId("setup-error").textContent = error.message;
    byId("setup-error").hidden = false;
    if (byId("setup").hidden) toast(error.message, "error");
  } finally {
    busy = false;
    render();
  }
}
byId("init-run").addEventListener("click", runInit);
byId("reinit").addEventListener("click", runInit);

byId("image-key").addEventListener("click", async () => {
  if (busy) return;
  busy = true;
  render();
  toast("正在找图片密钥，可能会弹出系统密码框（用来读取微信内存）…");
  try {
    const r = await api("image-key", {});
    toast(`图片密钥已保存（来源：${r.source}）。重新查询就能看到图片。`);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    busy = false;
    render();
  }
});

/* ---------- 监控谁 ---------- */
async function loadSessions() {
  loadingSessions = true;
  byId("sessions-refresh").disabled = true;
  try {
    const data = await api("sessions");
    sessions = data.sessions;
    watchedSet = new Set(sessions.filter((s) => s.watched).map((s) => s.username));
    // 已在监控、但不在最近会话里的，也要能看到并取消
    for (const user of view.monitor?.watched ?? []) {
      if (!sessions.some((s) => s.username === user)) {
        sessions.push({chat: "", username: user, watched: true, missing: true});
        watchedSet.add(user);
      }
    }
  } catch (error) {
    // 读失败也算加载过，不自动重试刷屏；用户点「刷新」再来
    sessions = [];
    watchedSet = new Set(view.monitor?.watched ?? []);
    toast(error.message, "error");
  } finally {
    sessionsLoaded = true;
    loadingSessions = false;
    byId("sessions-refresh").disabled = false;
    renderSessions();
    renderPicker();
    render();
  }
}

function sessionFilter() {
  return document.querySelector("input[name=session-filter]:checked").value;
}

function renderSessions() {
  const term = byId("session-search").value.trim().toLowerCase();
  const onlyWatched = sessionFilter() === "watched";
  const stats = view.monitor?.stats ?? {};
  const shown = sessions.filter((s) =>
    (!onlyWatched || watchedSet.has(s.username)) &&
    (!term || (s.chat + " " + s.username).toLowerCase().includes(term)));
  byId("session-list").replaceChildren(...shown.map((s, i) => sessionRow(s, i, stats[s.username])));
  const empty = byId("sessions-empty");
  empty.hidden = shown.length > 0;
  empty.textContent = !sessions.length ? "没有读到会话。点「刷新」再试一次。"
    : onlyWatched && !term ? "还没有选中会话。切到「全部」勾选。" : "没有匹配的会话。";
  painted.sessionStats = JSON.stringify(stats);
}

function sessionRow(s, i, stat) {
  const name = s.chat || s.username;
  const li = el("li", "session");
  li.dataset.watched = String(watchedSet.has(s.username));
  const id = "session-" + i;

  const box = el("input");
  box.type = "checkbox";
  box.id = id;
  box.checked = watchedSet.has(s.username);
  box.setAttribute("aria-labelledby", id + "-name");
  box.addEventListener("change", () => {
    box.checked ? watchedSet.add(s.username) : watchedSet.delete(s.username);
    li.dataset.watched = String(box.checked);
    saveWatch();
    render();
  });

  const main = el("label", "session-main");
  main.htmlFor = id;
  const top = el("span", "session-top");
  const title = el("span", "session-name", name);
  title.id = id + "-name";
  top.append(title);
  if (s.is_group) top.append(el("span", "session-tag", "群"));
  if (s.unread > 0) top.append(el("span", "session-unread", s.unread + " 未读"));
  const last = el("span", "session-last", s.missing ? "不在最近 50 个会话里" : s.last_message || "");
  main.append(top, last);

  const side = el("div", "session-side");
  const meta = el("span", "session-meta");
  meta.append(el("span", "", s.time || ""));
  if (stat?.forwarded) {
    const fwd = el("span");
    fwd.append(el("b", "", stat.forwarded), " 已转发");
    meta.append(fwd);
  }
  side.append(meta);
  if (!s.missing) {
    const open = el("button", "btn ghost", "历史");
    open.type = "button";
    open.setAttribute("aria-label", `查看「${name}」的历史`);
    open.addEventListener("click", () => openHistory(name));
    side.append(open);
  }
  li.append(box, main, side);
  return li;
}

// 勾选即保存；保存中再勾就排队，保证最后一次选择落盘
let saving = false;
let saveAgain = false;
async function saveWatch() {
  if (saving) { saveAgain = true; return; }
  saving = true;
  const note = byId("save-state");
  note.dataset.tone = "";
  note.textContent = "保存中…";
  try {
    const r = await api("watch", {usernames: [...watchedSet]});
    view.monitor = {...view.monitor, watched: r.watched};
    note.textContent = "已保存";
  } catch (error) {
    note.dataset.tone = "error";
    note.textContent = "保存失败";
    toast(error.message, "error");
  } finally {
    saving = false;
    if (saveAgain) { saveAgain = false; saveWatch(); }
  }
}

byId("session-search").addEventListener("input", renderSessions);
for (const radio of document.querySelectorAll("input[name=session-filter]")) {
  radio.addEventListener("change", renderSessions);
}
byId("sessions-refresh").addEventListener("click", loadSessions);

/* ---------- 视频号：贴分享链接，用元宝下载并总结（见 wechat_yuanbao） ---------- */
// 菜单栏 app 的窗口里有 wechatMonitor 这个通道，能弹元宝登录窗口；普通浏览器里只能手动粘贴 Cookie
const appBridge = () => window.webkit?.messageHandlers?.wechatMonitor;
let channelsTimer = 0;

async function loadChannels() {
  clearTimeout(channelsTimer);
  let data;
  try {
    data = await api("channels");
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  renderChannels(data);
  if (location.hash === "#channels" && data.jobs.some((j) => j.state === "排队" || j.state === "进行中")) {
    channelsTimer = setTimeout(loadChannels, 2000);
  }
}

function renderChannels(data) {
  const {logged_in: loggedIn, expired} = data.yuanbao;
  const ok = loggedIn && !expired;
  const state = byId("yuanbao-state");
  state.textContent = expired ? "元宝登录过期了" : loggedIn ? "元宝已登录" : "还没登录元宝";
  state.dataset.tone = ok ? "" : "error";
  const login = byId("yuanbao-login");
  login.textContent = ok ? "重新登录元宝" : "登录元宝";
  login.className = ok ? "btn ghost" : "btn primary";
  byId("channels-dir").textContent = data.out_dir;
  if (!changed("channels", [data.jobs, data.items])) return;
  const rows = data.jobs.filter((j) => j.state !== "完成").map(jobRow).concat(data.items.map(channelRow));
  byId("channels-list").replaceChildren(...rows);
  byId("channels-empty").hidden = rows.length > 0;
}

function jobRow(job) {
  const li = el("li", "channel-job");
  li.dataset.state = job.state;
  const pct = job.total ? `${Math.round((job.done / job.total) * 100)}%` : "";
  const what = job.state === "进行中" ? [job.stage, pct].filter(Boolean).join(" ") : job.state;
  li.append(el("span", "", `weixin.qq.com/sph/${job.id}`), el("span", "quiet", what + (job.error ? `：${job.error}` : "")));
  return li;
}

function channelRow(item) {
  const li = el("li", "channel");
  const src = (v) => `/api/media?k=channels&p=${encodeURIComponent(item.folder)}&v=${v}`;
  const head = el("div", "meta");
  head.append(el("b", "", item.author || "视频号"));
  if (item.create_time) head.append(new Date(item.create_time * 1000).toLocaleDateString("zh-CN"));
  li.append(head);
  if (item.description) li.append(el("p", "body", item.description));
  if (item.video) {
    const video = el("video", "channel-video");
    Object.assign(video, {controls: true, preload: "none", playsInline: true});
    if (item.cover) video.poster = src("thumb");
    video.src = src("full");
    li.append(video);
  }
  if (item.summary) {
    const box = el("div", "channel-summary");
    box.append(el("span", "eyebrow", "元宝总结"), el("p", "", item.summary));
    li.append(box);
  } else if (item.summary_error) {
    li.append(el("p", "media-note", `元宝没总结出来：${item.summary_error}`));
  }
  const actions = el("div", "channel-actions");
  const reveal = el("button", "btn link", "在访达中显示");
  reveal.type = "button";
  reveal.addEventListener("click", () => api("channels-reveal", {folder: item.folder}).catch((e) => toast(e.message, "error")));
  const link = el("a", "btn link", "原视频号链接");
  Object.assign(link, {href: item.share_url, target: "_blank", rel: "noopener noreferrer"});
  actions.append(reveal, link);
  li.append(actions);
  return li;
}

byId("channels-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = byId("channels-input");
  try {
    const r = await api("channels-add", {text: input.value});
    toast(r.added ? `排进队了 ${r.added} 条` : "这些已经在队里了");
    input.value = "";
    loadChannels();
  } catch (error) {
    toast(error.message, "error");
  }
});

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
    loadChannels();
  } catch (error) {
    toast(error.message, "error");
  }
});
// app 存好登录信息后发这个事件
window.addEventListener("yuanbao-login", loadChannels);

/* ---------- 三条路径：增量监控 / 查询历史 / 视频号 ---------- */
function route() {
  const page = ["#history", "#channels"].includes(location.hash) ? location.hash : "#monitor";
  byId("monitor-view").hidden = page !== "#monitor";
  byId("history-view").hidden = page !== "#history";
  byId("channels-view").hidden = page !== "#channels";
  for (const id of ["monitor", "history", "channels"]) {
    byId("nav-" + id).setAttribute("aria-current", page === "#" + id ? "page" : "false");
  }
  if (page === "#channels") loadChannels();
}
window.addEventListener("hashchange", route);
route();

/* ---------- 查询历史 ---------- */
const PAGE = 50;  // 与后端 PAGE_SIZE 一致
let historyChat = "";  // 空串 = 全部会话（只能配关键词）
const hist = {query: null, next: 0, items: [], title: "", search: false, hasMore: false, loading: false};

function openHistory(chat) {
  historyChat = chat;
  renderPicker();
  location.hash = "#history";
  runHistory();
}

function renderPicker() {
  const term = byId("picker-search").value.trim().toLowerCase();
  const rows = [{chat: "", label: "全部会话", sub: "只用于关键词搜索"}]
    .concat(sessions.filter((s) => !s.missing).map((s) => ({chat: s.chat || s.username, label: s.chat || s.username,
      sub: s.last_message, time: s.time, username: s.username})))
    .filter((r) => !r.chat || !term || (r.label + " " + r.username).toLowerCase().includes(term));
  byId("picker-list").replaceChildren(...rows.map((r) => {
    const li = el("li");
    const label = el("label", "pick" + (r.chat ? "" : " pick-all"));
    const radio = el("input");
    radio.type = "radio";
    radio.name = "history-chat";
    radio.value = r.chat;
    radio.checked = r.chat === historyChat;
    radio.addEventListener("change", () => {
      historyChat = r.chat;
      if (historyChat || byId("q-keyword").value.trim()) runHistory();
      else showHistoryHint("输入关键词，在全部会话里搜索。");
    });
    label.append(radio, el("span", "pick-name", r.label), el("span", "pick-time", r.time || ""));
    if (r.sub) label.append(el("span", "pick-sub", r.sub));
    li.append(label);
    return li;
  }));
}
byId("picker-search").addEventListener("input", renderPicker);

function historyQuery() {
  const form = byId("history-form");
  return {chat: historyChat, keyword: form.keyword.value.trim(), start: form.start.value, end: form.end.value, type: form.type.value};
}

function showHistoryHint(text) {
  hist.query = null;
  hist.items = [];
  byId("history-list").replaceChildren();
  byId("history-more").hidden = true;
  byId("history-title").textContent = "查询历史";
  byId("history-count").textContent = "";
  byId("history-empty").textContent = text;
  byId("history-empty").hidden = false;
  syncExport();
}

async function runHistory(more = false) {
  if (hist.loading) return;
  const query = more ? hist.query : historyQuery();
  if (!query.chat && !query.keyword) return showHistoryHint("先在左边选一个会话，或输入关键词搜全部会话。");
  if (query.start && query.end && query.start > query.end) return toast("开始日期不能晚于结束日期。", "error");
  const offset = more ? hist.next : 0;
  hist.loading = true;
  syncExport();
  byId("history-run").disabled = true;
  byId("history-more").disabled = true;
  if (!more) byId("history-count").textContent = "正在读取…";
  try {
    const r = await api("history", {...query, offset});
    Object.assign(hist, {query, title: r.title, search: r.search, hasMore: r.has_more, next: offset + r.messages.length,
      items: more ? [...r.messages, ...hist.items] : r.messages});
    renderHistory(more);
  } catch (error) {
    if (!more) byId("history-count").textContent = "";
    toast(error.message, "error");
  } finally {
    hist.loading = false;
    byId("history-run").disabled = false;
    byId("history-more").disabled = false;
    syncExport();
  }
}

function renderHistory(keepScroll) {
  const box = byId("results-scroll");
  const before = box.scrollHeight - box.scrollTop;
  const {query, items} = hist;
  byId("history-title").textContent = hist.search ? `「${query.keyword}」· ${query.chat || "全部会话"}` : hist.title;
  byId("history-count").textContent = `已显示 ${items.length} 条` + (hist.hasMore ? "" : items.length ? " · 已到最早" : "")
    + (hist.search && items.length ? " · 搜索结果每条最多 300 字" : "");
  byId("history-empty").hidden = items.length > 0;
  byId("history-empty").textContent = "没有符合条件的消息。";
  byId("history-more").hidden = !hist.hasMore;
  const rows = [];
  let day = "";
  for (const m of items) {
    const date = (m.time || "").slice(0, 10);
    if (date && date !== day) {
      day = date;
      rows.push(el("li", "day", date));
    }
    const li = el("li");
    const meta = el("div", "meta");
    if (m.sender) meta.append(el("b", "", m.sender));
    meta.append((m.time || "").slice(11) || m.time || "");
    if (hist.search && !query.chat && m.chat) meta.append(el("span", "chat-tag", m.chat));
    const media = MEDIA_RE.exec(m.text);
    const body = el("p", "body");
    body.append(...linkify(media ? m.text.slice(0, media.index) : m.text, hist.search ? query.keyword : ""));
    li.append(meta, body);
    if (media) li.append(mediaNode(media[1], media[2], body));
    rows.push(li);
  }
  byId("history-list").replaceChildren(...rows);
  // 新查询停在最新一条；加载更早时保持当前看到的位置不跳
  box.scrollTop = keepScroll ? box.scrollHeight - before : box.scrollHeight;
}

// 图片、视频、表情消息末尾的 ⟦img:路径⟧ 之类标记换成缩略图（见 wechat_cli_plus.install_media）。
// 缩略图取不到（没有图片密钥、解不开）就整个去掉，只留文字；⟦absent:img⟧ 是本机还没有这个文件，给一行提示
const MEDIA_RE = / ⟦(img|video|sticker|finder|voice|file|absent):([\w/-]+)⟧$/;
const ABSENT = {
  img: "这张图还没下载到本机：在微信里翻到这条消息，再回来重新查询。",
  video: "这段视频还没下载到本机：在微信里点开它，再回来重新查询。",
  file: "本机没找到这个文件：在微信里下载后，再回来重新查询。",
};
const mediaSrc = (kind, token, v = "") => `/api/media?k=${kind}&p=${encodeURIComponent(token)}` + (v && `&v=${v}`);

function mediaNode(kind, token, body) {
  if (kind === "absent") return ABSENT[token] ? el("span", "media-note", ABSENT[token]) : "";
  if (kind === "sticker") return stickerImage(token, body);
  if (kind === "voice") return voicePlayer(token);
  if (kind === "finder") return mediaThumb("finder", token);  // 视频号只有封面，视频本身放不了
  if (kind === "file") return fileLink(token);
  return mediaThumb(kind, token);
}

// 语音点了才去取（转码要一两秒）；没装解码库就不放播放条
function voicePlayer(token) {
  if (!setupFlags().voice) return "";
  const audio = el("audio", "voice");
  audio.controls = true;
  audio.preload = "none";
  audio.addEventListener("error", () => audio.replaceWith(el("span", "media-note", "这条语音本机没有，或转不出来。")));
  audio.src = mediaSrc("voice", token);
  return audio;
}

// 原文件一律下载，不在页面里打开
function fileLink(token) {
  const a = el("a", "file-link", "下载文件");
  a.href = mediaSrc("file", token);
  a.download = "";
  return a;
}

// 表情直接按原大小显示，不用点开；取到了就把「[表情]」这行字藏起来
function stickerImage(token, body) {
  const img = el("img", "sticker");
  img.alt = "[表情]";
  img.loading = "lazy";
  img.decoding = "async";
  img.addEventListener("load", () => { if (body.textContent.trim() === "[表情]") body.hidden = true; });
  img.addEventListener("error", () => { img.remove(); body.hidden = false; });
  img.src = mediaSrc("sticker", token);
  return img;
}
function mediaThumb(kind, path) {
  const src = (v) => mediaSrc(kind, path, v);
  const button = el("button", "media-thumb");
  button.type = "button";
  button.dataset.kind = kind;
  button.setAttribute("aria-label", kind === "video" ? "播放视频" : kind === "finder" ? "查看视频号封面" : "查看大图");
  const img = el("img");
  img.alt = "";
  img.loading = "lazy";
  img.decoding = "async";
  img.addEventListener("error", () => button.remove());
  img.src = src("thumb");
  button.append(img);
  button.addEventListener("click", () => openMedia(kind, src("full")));
  return button;
}

function openMedia(kind, src) {
  const dialog = byId("media-dialog");
  const node = el(kind === "video" ? "video" : "img");
  if (kind === "video") Object.assign(node, {controls: true, autoplay: true, playsInline: true});
  else node.alt = "图片";
  node.addEventListener("error", () => {
    dialog.close();
    toast(kind === "video" ? "视频打不开，可能还没下载到本机。" : "大图打不开。", "error");
  });
  node.src = src;
  byId("media-stage").replaceChildren(node);
  dialog.showModal();
}
byId("media-dialog").addEventListener("close", () => byId("media-stage").replaceChildren());

// 微信自带的小表情在文字里是「[微笑]」这样的代码，换成意思最接近的 emoji 显示（只在页面上换，导出不变）。
// 认不出的代码原样保留，「[图片]」「[链接]」这类标签不在表里
const EMOJI = {
  微笑: "🙂", 撇嘴: "😕", 色: "😍", 发呆: "😳", 得意: "😎", 流泪: "😢", 害羞: "☺️", 闭嘴: "🤐", 睡: "😴",
  大哭: "😭", 尴尬: "😅", 发怒: "😡", 调皮: "😜", 呲牙: "😁", 惊讶: "😮", 难过: "🙁", 囧: "😖", 抓狂: "😫",
  吐: "🤮", 偷笑: "🤭", 愉快: "😊", 白眼: "🙄", 傲慢: "😤", 困: "😪", 惊恐: "😱", 憨笑: "😄", 悠闲: "😌",
  咒骂: "🤬", 疑问: "❓", 嘘: "🤫", 晕: "😵", 衰: "😞", 骷髅: "💀", 敲打: "🔨", 再见: "👋", 擦汗: "😓",
  抠鼻: "🤏", 鼓掌: "👏", 坏笑: "😏", 右哼哼: "😤", 左哼哼: "😤", 鄙视: "😒", 委屈: "🥺", 快哭了: "🥹",
  阴险: "😈", 亲亲: "😘", 可怜: "🥺", 笑脸: "😃", 生病: "😷", 脸红: "😳", 破涕为笑: "😂", 恐惧: "😨",
  失望: "😞", 无语: "😶", 嘿哈: "🙌", 捂脸: "🤦", 奸笑: "😏", 机智: "🤓", 皱眉: "😟", 耶: "✌️", 吃瓜: "🍉",
  加油: "💪", 汗: "😓", 天啊: "😱", Emm: "🤔", 社会社会: "🤙", 旺柴: "🐶", 好的: "👌", 打脸: "🤕", 哇: "🤩",
  翻白眼: "🙄", "666": "👍", 让我看看: "👀", 叹气: "😮‍💨", 苦涩: "😣", 裂开: "💔", 流汗: "😰", 奋斗: "💪",
  疯了: "🤪", 糗大了: "😳", 哈欠: "🥱", 吓: "😨", 饥饿: "😋", 发抖: "🥶", 转圈: "💫", 嘴唇: "💋", 爱心: "❤️",
  心碎: "💔", 拥抱: "🤗", 强: "👍", 弱: "👎", 握手: "🤝", 胜利: "✌️", 抱拳: "🙏", 合十: "🙏", 勾引: "👉",
  拳头: "👊", OK: "👌", NO: "🙅", 爱你: "🤟", 啤酒: "🍺", 咖啡: "☕", 蛋糕: "🎂", 玫瑰: "🌹", 凋谢: "🥀",
  菜刀: "🔪", 炸弹: "💣", 便便: "💩", 月亮: "🌙", 太阳: "☀️", 庆祝: "🎉", 礼物: "🎁", 红包: "🧧", 福: "🧧",
  烟花: "🎆", 爆竹: "🧨", 猪头: "🐷", 西瓜: "🍉", 篮球: "🏀", 乒乓: "🏓", 饭: "🍚", 闪电: "⚡", 刀: "🗡️",
  足球: "⚽", 瓢虫: "🐞", 差劲: "👎", 跳跳: "💃", 激动: "🤩", 飞吻: "😘", 吐舌: "😛",
};
const EMOJI_RE = /\[([^\[\]\s]{1,4})\]/g;
const emojify = (text) => text.replace(EMOJI_RE, (code, name) => EMOJI[name] ?? code);

// 正文里的网址做成可点的链接（新标签页打开，不带来源）；其余部分照常高亮关键词、换小表情
const URL_RE = /(https?:\/\/[^\s<>"'，。；：！？、（）【】「」《》]+)/;
function linkify(text, keyword) {
  return text.split(URL_RE).flatMap((part, i) => {
    if (i % 2 === 0) return highlight(part, keyword).map((x) => (typeof x === "string" ? emojify(x) : x));
    const a = el("a");
    a.href = part;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.append(...highlight(part, keyword));
    return [a];
  });
}

function highlight(text, keyword) {
  if (!keyword) return [text];
  const parts = text.split(new RegExp(`(${keyword.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi"));
  return parts.map((part, i) => (i % 2 ? el("mark", "", part) : part));
}

function syncExport() {
  for (const id of ["export-txt", "export-md"]) byId(id).disabled = hist.loading || !hist.query;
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
    download(r.content, r.filename, format === "md" ? "text/markdown" : "text/plain");
    toast(`已导出 ${r.count} 条` + (r.truncated ? "（已达上限，更早的没导出）" : "") + `：${r.filename}`);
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

byId("history-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runHistory();
});
byId("history-more").addEventListener("click", () => runHistory(true));
byId("export-txt").addEventListener("click", () => exportHistory("txt"));
byId("export-md").addEventListener("click", () => exportHistory("md"));
byId("export-links").addEventListener("click", exportLinks);

/* ---------- 发送到 ---------- */
function renderDestinations() {
  const list = view.destinations ?? [];
  byId("dest-empty").hidden = list.length > 0;
  if (!changed("dests", list)) return;
  byId("dest-list").replaceChildren(...list.map((d) => {
    const li = el("li", "dest");
    const head = el("div", "dest-head");
    head.append(el("strong", "", d.name),
      el("span", "dest-kind", (d.type === "qianshao" ? "前哨" : "webhook") + " · " + (d.content === "links" ? "文章链接" : "全文")));
    const actions = el("div", "dest-actions");
    const test = el("button", "btn ghost", "测试");
    test.type = "button";
    test.setAttribute("aria-label", `测试「${d.name}」`);
    test.addEventListener("click", () => testDest(d, test));
    const del = el("button", "btn ghost danger", "删除");
    del.type = "button";
    del.setAttribute("aria-label", `删除「${d.name}」`);
    del.addEventListener("click", () => deleteDest(d));
    actions.append(test, del);
    head.append(actions);

    const url = el("div", "dest-url", d.url);
    url.title = d.url;
    const last = el("div", "dest-last");
    last.append(el("i"));
    if (d.last) {
      last.dataset.ok = String(d.last.ok);
      last.append(`${d.last.detail} · ${d.last.time.slice(-8)}`);
    } else {
      last.append("还没有投递");
    }
    li.append(head, url, last);
    return li;
  }));
}

async function refreshDestinations() {
  const data = await api("destinations");
  view.destinations = data.destinations;
  render();
}

async function testDest(d, button) {
  button.disabled = true;
  try {
    const r = await api("destination-test", {id: d.id});
    toast(r.ok ? `「${d.name}」测试成功：${r.detail}` : `「${d.name}」测试失败：${r.detail}`, r.ok ? "" : "error");
    await refreshDestinations();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function deleteDest(d) {
  if (!window.confirm(`删除目的地「${d.name}」？`)) return;
  try {
    await api("destination-delete", {id: d.id});
    await refreshDestinations();
    toast("已删除。");
  } catch (error) {
    toast(error.message, "error");
  }
}

const destDialog = byId("dest-dialog");
const destForm = byId("dest-form");

function syncDestForm() {
  const qianshao = destForm.elements.type.value === "qianshao";
  byId("dest-url-label").textContent = qianshao ? "前哨网关地址" : "webhook 地址";
  byId("dest-url").placeholder = qianshao ? "https://ingest.example.org" : "https://your-bot.example/wechat";
  byId("dest-bearer-field").hidden = qianshao;
  byId("dest-password-field").hidden = !qianshao;
  // 前哨只收文章链接
  for (const radio of destForm.elements.content) {
    radio.disabled = qianshao && radio.value !== "links";
    if (qianshao) radio.checked = radio.value === "links";
  }
}
for (const radio of destForm.elements.type) radio.addEventListener("change", syncDestForm);

byId("dest-open").addEventListener("click", () => {
  destForm.reset();
  syncDestForm();
  byId("dest-error").hidden = true;
  destDialog.showModal();
});
byId("dest-cancel").addEventListener("click", () => destDialog.close());

destForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = Object.fromEntries(new FormData(destForm));
  payload.content = destForm.elements.content.value;
  const submit = byId("dest-add");
  submit.disabled = true;
  byId("dest-error").hidden = true;
  try {
    const r = await api("destination-add", payload);
    destDialog.close();
    await refreshDestinations();
    if (r.secret) {
      byId("secret-value").value = r.secret;
      byId("secret-dialog").showModal();
    } else {
      toast("已添加。");
    }
  } catch (error) {
    byId("dest-error").textContent = error.message;
    byId("dest-error").hidden = false;
  } finally {
    submit.disabled = false;
  }
});

byId("secret-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(byId("secret-value").value);
    byId("secret-copy").textContent = "已复制";
  } catch {
    byId("secret-value").select();
  }
});
byId("secret-dialog").addEventListener("close", () => {
  byId("secret-value").value = "";
  byId("secret-copy").textContent = "复制";
});

/* ---------- 活动 ---------- */
function renderActivity() {
  const items = view.monitor?.activity ?? [];
  byId("activity-empty").hidden = items.length > 0;
  if (!changed("activity", items)) return;
  byId("activity-list").replaceChildren(...items.map((a) => {
    const li = el("li");
    li.dataset.kind = a.kind;
    const body = el("div");
    if (a.chat) body.append(el("span", "chat", a.chat));
    body.append(el("span", "detail", a.detail));
    li.append(el("time", "", a.time), body);
    return li;
  }));
}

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

poll();
