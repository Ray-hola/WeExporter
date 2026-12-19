// 设置向导：七步一列，每步一个状态、一句说明、一个按钮；失败写原因和下一步，可展开这一次运行的完整日志。
// 数据是 /api/setup：有运行在跑每 1 秒取一次，没有每 10 秒和窗口重新获得焦点时取；向导没显示时不取（每次取服务端都要现查一遍）。
// 服务端来的字符串一律 textContent；步骤的节点建好就留着、只改变了的地方，展开的详情、选中的文字重绘时都在。
import {byId, el, api, state, toast, appBridge, fillUpdate} from "./core.js";
import {forgetSessions} from "./sessions.js";

const LABELS = {ok: "通过", running: "进行中", todo: "需要你操作", failed: "失败", unknown: "未确认", skip: "不需要"};
const PRIMARY = new Set(["todo", "failed"]);  // 这两种状态的按钮是主按钮：现在该点它
const SHOW_WHY = new Set(["todo", "failed", "unknown"]);  // 这几种状态下写 cause / next；通过的、不需要的不写（那是以前的）
const SETTLED = 1000, IDLE = 10000, WATCH = 15000;
const OFFICIAL_SITE = "https://mac.weixin.qq.com/";  // 查不到腾讯最新版本时给人自己去看的地方（固定地址，不用服务端给的）
const NO_OFFICIAL = "查不到腾讯最新版本";
const RETRY_LOG = 5000;  // 日志取失败了，隔这么久才再取

let data = null;       // 最近一次读到的 /api/setup
const rows = new Map();  // 步骤 key → 这一步的节点
const opened = new Set();  // 展开了详情的步骤 key
let inflight = null, again = false;
let timer = 0, fastUntil = 0;  // fastUntil：退出微信这类没有运行记录的动作，之后一小阵子也按 1 秒取
let wasShown = false, posting = false, pendingAction = "", lastRun = null;

const shown = () => !byId("setup").hidden;
const put = (node, text) => { if (node.textContent !== text) node.textContent = text; };
const fix = (node, hidden) => { if (node.hidden !== hidden) node.hidden = hidden; };

// 字节 → MB（和 Finder、腾讯官网一样按 1000 算）
const mb = (bytes) => Math.round(bytes / 1e6);
const validSize = (n) => Number.isFinite(n) && n > 0;

/* ---------- 取数、定时 ---------- */
async function load() {
  do {
    again = false;
    try {
      data = await api("setup");
      fix(byId("setup-error"), true);
      afterLoad();
    } catch (error) {
      put(byId("setup-error"), error.message);
      fix(byId("setup-error"), false);
    }
    paint();
  } while (again);
}

// 取一次。已经有一次在路上：它回来后再取一遍（点按钮之后要的是点了之后的状态，在路上的那份可能是点之前的）
function refresh() {
  if (inflight) {
    again = true;
    return inflight;
  }
  inflight = load().finally(() => {
    inflight = null;
    schedule();
  });
  return inflight;
}

function schedule() {
  clearTimeout(timer);
  if (!shown()) return;
  timer = setTimeout(() => refresh(), data?.run || Date.now() < fastUntil ? SETTLED : IDLE);
}

// 提取密钥、读消息跑完：会话列表要重新读（下一次轮询里 app.js 的 ensureSessions 会再取）
function afterLoad() {
  if (lastRun && !data.run && ["keys", "read"].includes(lastRun.step)) forgetSessions();
  lastRun = data.run ?? null;
}

/* ---------- 画 ---------- */
// 每次轮询后（app.js 登记）、地址换了之后都会调：刚显示出来就取一次，之后按已有的数据画
export function renderSetup() {
  const on = shown();
  if (on && !wasShown) refresh();
  wasShown = on;
  if (on) paint();
}

function paint() {
  if (!shown()) return;
  const moved = Boolean(data ? data.translocated : state.view.setup?.translocated);
  fix(byId("setup-translocated"), !moved);
  fix(byId("setup-main"), moved);
  if (moved) return;
  const done = data ? Boolean(data.done) : state.view.setup?.done === true;
  put(byId("setup-title"), done ? "设置完成" : "先让本机读到微信数据");
  put(byId("setup-lead"), done ? "能用了。下面几步以后出问题时回来看，哪一步不行都会写清原因。"
    : "一步一步来：打开页面就把每一步查一遍，只有你点按钮才会改动东西。");
  fix(byId("setup-start"), !done);
  const appInfo = data?.app ?? state.view.app;
  fillUpdate(byId("setup-update"), appInfo, () => refresh());
  fix(byId("setup-loading"), Boolean(data) || !byId("setup-error").hidden);
  fix(byId("setup-report"), !data);
  if (!data) {
    fix(byId("setup-post-update"), true);
    return;
  }

  const steps = Array.isArray(data.steps) ? data.steps : [];
  const diskStep = steps.find((s) => s.key === "disk");
  const keysStep = steps.find((s) => s.key === "keys");
  const postBox = byId("setup-post-update");
  const showPostUpdate = Boolean(appInfo?.updated_from && diskStep && diskStep.state !== "ok" && keysStep?.state === "ok");
  fix(postBox, !showPostUpdate);
  if (showPostUpdate) {
    const postKey = `${appInfo.updated_from}->${appInfo.version || ""}`;
    if (postBox.dataset.key !== postKey) {
      postBox.dataset.key = postKey;
      postBox.replaceChildren(
        el("strong", "", `已从 ${appInfo.updated_from} 更新到 ${appInfo.version || "新版本"}`),
        " — 你的数据库密钥、监控记录和监控组都已保留。因 macOS 按每次构建识别权限，只需在下方第 1 步「完全磁盘访问权限」打开设置，重新勾选「微信监控转发」（若列表里已有旧条目，先点「-」删掉再点「+」加入）即可恢复监控，无需重签微信或重提密钥。",
      );
    }
  }
  const number = new Map(steps.map((s, i) => [s.key, i + 1]));
  const list = byId("setup-steps");
  const items = steps.map((s) => {
    if (!rows.has(s.key)) rows.set(s.key, makeRow(s.key));
    const row = rows.get(s.key);
    paintRow(row, s, number);
    return row.li;
  });
  if (list.children.length !== items.length || items.some((li, i) => list.children[i] !== li)) list.replaceChildren(...items);
}

function makeRow(key) {
  const li = el("li");
  li.dataset.key = key;
  const mark = el("i");
  mark.setAttribute("aria-hidden", "true");
  const title = el("strong");
  const label = el("span", "step-state");
  const head = el("div", "step-head");
  head.append(title, label);
  const summary = el("p", "step-summary");
  const site = el("a", "step-site", "打开腾讯官网");
  site.href = OFFICIAL_SITE;
  site.target = "_blank";
  site.rel = "noopener";
  const cause = el("p", "step-cause");
  const next = el("p", "step-next");
  const why = el("div", "step-why");
  why.append(cause, next);
  const button = el("button", "btn step-action");
  button.type = "button";
  const hint = el("span", "step-hint");
  const actions = el("div", "step-actions");
  actions.append(button, hint);
  const detail = el("button", "btn link step-detail", "展开详情");
  detail.type = "button";
  detail.setAttribute("aria-expanded", "false");
  const report = el("button", "btn link step-report", "复制诊断报告");
  report.type = "button";
  const extra = el("div", "step-extra");
  extra.append(detail, report);
  const log = el("pre", "step-log");
  log.id = `step-log-${key}`;
  log.tabIndex = 0;
  log.setAttribute("aria-label", "这一次运行的日志");
  detail.setAttribute("aria-controls", log.id);
  const body = el("div", "step-body");
  body.append(head, summary, site, why, actions, extra, log);
  li.append(mark, body);

  const row = {key, li, title, label, summary, site, cause, next, why, actions, button, hint, detail, report, extra, log, step: null, logKey: "", logFailedAt: 0, logBusy: false};
  button.addEventListener("click", () => row.step && act(row.step));
  report.addEventListener("click", copyReport);
  detail.addEventListener("click", () => {
    opened.has(key) ? opened.delete(key) : opened.add(key);
    paint();
  });
  return row;
}

function paintRow(row, s, number) {
  row.step = s;
  const label = Object.hasOwn(LABELS, s.state) ? LABELS[s.state] : String(s.state ?? "");
  row.li.dataset.state = s.state;
  if (s.state === "ok") row.li.dataset.ok = "true";
  else if (s.state === "failed") row.li.dataset.ok = "false";
  else delete row.li.dataset.ok;
  put(row.title, s.title ?? row.key);
  put(row.label, label);
  put(row.summary, s.summary ?? "");
  fix(row.summary, !s.summary);
  fix(row.site, !(row.key === "wechat" && String(s.summary ?? "").includes(NO_OFFICIAL)));

  // 原因和下一步：失败（和还没做、最近一次运行失败了的）才写
  const why = SHOW_WHY.has(s.state);
  put(row.cause, why ? s.cause ?? "" : "");
  put(row.next, why ? s.next ?? "" : "");
  fix(row.cause, !row.cause.textContent);
  fix(row.next, !row.next.textContent);
  fix(row.why, !row.cause.textContent && !row.next.textContent);

  paintButton(row, s, number);

  // 详情：有这一步最近一次运行的记录才有
  const runId = s.run_id ?? "";
  const open = opened.has(row.key) && Boolean(runId);
  fix(row.detail, !runId);
  fix(row.report, s.state !== "failed");
  fix(row.extra, !runId && s.state !== "failed");
  put(row.detail, open ? "收起详情" : "展开详情");
  row.detail.setAttribute("aria-expanded", String(open));
  fix(row.log, !open);
  // 日志跟着这一次运行的状态走：换了运行、状态变了（跑完的那一刻日志才有结束行和失败行）、还在跑都要重取；取成功了才算取过
  const logKey = `${runId}:${s.state}`;
  if (open && (row.logKey !== logKey || s.state === "running") && Date.now() - row.logFailedAt > RETRY_LOG) loadLog(row, logKey, runId);
}

// 按钮：有 action 才有；前置没过的禁用并写「先完成第 N 步」；别的运行在跑时只有「打开设置」这种即时动作能点；下载时写进度
function paintButton(row, s, number) {
  const {button, hint} = row;
  const run = data.run;
  const mine = Boolean(run && run.step === s.key) || s.state === "running";
  // 下载时进度写在按钮那里：正在跑的这一步没有 action 也要有这个位置
  const none = !s.action && !(mine && progress(run?.progress));
  fix(button, none);
  fix(row.actions, none);
  if (none) return fix(hint, true);
  const blocked = Array.isArray(s.blocked_by) ? s.blocked_by : [];
  let text = s.action_label ?? "", why = "";
  if (mine) {
    text = progress(run?.progress) ?? "进行中…";
  } else if (blocked.length) {
    const nums = blocked.map((key) => number.get(key)).filter(Boolean).sort((a, b) => a - b);
    why = nums.length ? `先完成第 ${nums.join("、")} 步` : "先完成前面的步骤";
  } else if (run && s.action !== "open") {
    why = "有一步在运行，等它跑完";
  }
  put(button, text);
  const disabled = mine || Boolean(why) || posting;
  if (button.disabled !== disabled) button.disabled = disabled;
  if (button.title !== why) button.title = why;
  const className = PRIMARY.has(s.state) ? "btn primary step-action" : "btn step-action";
  if (button.className !== className) button.className = className;
  put(hint, why);
  fix(hint, !why);
}

function progress(p) {
  if (!p || !validSize(p.done) && p.done !== 0) return null;
  return validSize(p.total) ? `已下载 ${mb(p.done)} / ${mb(p.total)} MB` : `已下载 ${mb(p.done)} MB`;
}

async function loadLog(row, logKey, runId) {
  if (row.logBusy) return;
  row.logBusy = true;
  try {
    const {text} = await api("setup-log?run=" + encodeURIComponent(runId));
    put(row.log, text);
    row.logKey = logKey;
    row.logFailedAt = 0;
  } catch (error) {
    put(row.log, error.message);
    row.logFailedAt = Date.now();
  } finally {
    row.logBusy = false;
  }
}

/* ---------- 点按钮 ---------- */
async function act(s) {
  if (s.key === "wechat" && ["update", "install"].includes(s.action)) return confirmWechat(s.action);
  // 退出微信：菜单栏 app 里让系统正常退出它（Swift 接 quit-wechat）；浏览器里没有这个通道，让控制台去退
  if (s.key === "sign" && s.action === "quit" && appBridge()) {
    appBridge().postMessage({action: "quit-wechat"});
    toast("正在退出微信…");
    fastUntil = Date.now() + WATCH;
    refresh();
    return;
  }
  await post(s.key, s.action);
}

async function post(step, action) {
  posting = true;
  paint();
  try {
    await api("setup-run", {step, action});
  } catch (error) {
    toast(error.message, "error");  // 比如 409「已经有一步在运行，等它跑完」、400「请先退出微信」
  } finally {
    posting = false;
  }
  await refresh();
}

// 更新、安装微信：会退出微信、下载几百 MB，先问
const dialog = byId("wechat-update");
function confirmWechat(action) {
  pendingAction = action;
  const size = data?.wechat?.official?.size;
  byId("wechat-update-title").textContent = action === "install" ? "安装微信" : "更新微信";
  byId("wechat-update-text").textContent = validSize(size) ? `会退出微信，下载约 ${mb(size)} MB` : "会退出微信，再下载腾讯官网的安装包";
  byId("wechat-update-go").textContent = action === "install" ? "开始安装" : "开始更新";
  dialog.returnValue = "";
  dialog.showModal();
}

// 复制诊断报告：写剪贴板；写不进去（没权限、不是安全页面）就放进只读文本框选中，让人按 ⌘C
async function copyReport() {
  let text;
  try {
    text = (await api("setup-report")).text;
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    fix(byId("setup-report-box"), true);
    toast("已复制诊断报告，可以直接发给开发者。");
  } catch {
    const area = byId("setup-report-text");
    area.value = text;
    fix(byId("setup-report-box"), false);
    area.focus();
    area.select();
    byId("setup-report-box").scrollIntoView({block: "nearest"});
  }
}

export function init() {
  byId("setup-report").addEventListener("click", copyReport);
  byId("wechat-update-cancel").addEventListener("click", () => dialog.close("cancel"));
  byId("wechat-update-go").addEventListener("click", () => dialog.close("go"));
  dialog.addEventListener("close", () => {
    const action = pendingAction;
    pendingAction = "";
    if (dialog.returnValue === "go" && action) post("wechat", action);
  });
  // 回到这个窗口（比如从系统设置回来）：马上看一眼
  const back = () => { if (shown() && document.visibilityState !== "hidden" && !inflight) refresh(); };
  window.addEventListener("focus", back);
  document.addEventListener("visibilitychange", back);
}
