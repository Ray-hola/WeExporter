// 一键提取历史：监控页组设置底栏的「保存并提取历史」打开对话框——选范围 → 扫描（每个会话的条数）→ 确认推送；
// 之后组设置顶上一行进度（扫描中 / 放进发件流 / 完成），可取消。任务在服务端跑（wechat_backfill），这里只轮询 /api/backfill?group=<组id>
import {byId, el, toast, api, changed, state, groups, taipei, fmtNum} from "./core.js";

const ACTIVE = ["scanning", "ready", "running"];
// 监控页正看着的组（空 = 没选组）和它最近一个任务；seq 让换了组之后旧请求的结果作废，at 是上次读的时刻
const cur = {gid: "", job: null, seq: 0, loading: false, at: -Infinity};
// 对话框：thenRun = 从新建组来的（提取完开始监控）；started = 这次打开后开始过扫描；stage = 上次画的那一步
const dlg = {thenRun: false, started: false, busy: false, stage: ""};
const dialog = byId("backfill-dialog");
const form = byId("bf-form");

/* ---------- 「知道了」收起的任务：记在这个浏览器里，重开页面也不再出现 ---------- */
const DISMISSED = "wechat-monitor.backfill-dismissed";
const dismissed = new Set();
try {
  for (const key of JSON.parse(localStorage.getItem(DISMISSED) ?? "[]")) dismissed.add(key);
} catch { /* 读不到就只在这次打开时记着 */ }
const jobKey = (job) => `${job.group_id}:${job.id}`;
function dismiss() {
  if (!cur.job) return;
  dismissed.add(jobKey(cur.job));
  try {
    localStorage.setItem(DISMISSED, JSON.stringify([...dismissed].slice(-50)));
  } catch { /* 同上 */ }
  paint();
}

/* ---------- 读任务 ---------- */
// 监控页换了组（monitor.js 调）：空串 = 不看哪个组
export function setBackfillGroup(gid) {
  if (gid === cur.gid) return;
  Object.assign(cur, {gid, job: null, loading: false, at: -Infinity});
  cur.seq++;
  paint();
  if (gid) load();
}

function load() {
  const {gid} = cur;
  const seq = ++cur.seq;
  if (!groups().some((g) => g.id === gid)) return;
  cur.loading = true;
  cur.at = performance.now();
  api("backfill?group=" + encodeURIComponent(gid)).then((r) => {
    if (seq !== cur.seq) return;
    cur.job = r.job ?? null;
    paint();
  }).catch(() => { /* 连不上时顶栏会说；下一次轮询再读 */ }).finally(() => {
    if (seq === cur.seq) cur.loading = false;
  });
}

// 每次轮询后（app.js 登记）：有任务在进行、或对话框开着，每次都读；没有就 10 秒读一次（别处开始的也看得到）
export function renderBackfill() {
  const looking = dialog.open || (!byId("monitor-view").hidden && !byId("group-editor").hidden);
  if (state.connected && looking && cur.gid && !cur.loading) {
    if (performance.now() - cur.at >= (dialog.open || ACTIVE.includes(cur.job?.state) ? 1500 : 10000)) load();
  }
  paint();
}

// 本地改动（开始、确认、取消）的结果：还在路上的读取作废（它带的是改之前的）
function setJob(job) {
  Object.assign(cur, {job, loading: false, at: performance.now()});
  cur.seq++;
}

function paint() {
  paintRow();
  paintDialog();
}

/* ---------- 组页上的一行进度 ---------- */
const chatErrors = (job) => (job.chats ?? []).filter((c) => c.error);
const scanned = (job) => (job.chats ?? []).filter((c) => c.count !== null && c.count !== undefined).length;
// 条数（total、每个会话的 count、queued）只算还没放进过这个组的目的地发件流的；组没有目的地时一直是 0：只进监控记录（和存档），不推
const noDests = (job) => !(groups().find((g) => g.id === job.group_id)?.destinations?.length);
const inboxOnly = (job) => `这个组没有目的地，只进监控记录${groups().find((g) => g.id === job.group_id)?.archive ? "和存档" : ""}，不推`;
const retention = () => state.view.settings?.retention_days ?? 0;
// 起点早于保留期被夹到保留期里（clamped_from 是原来要的：台北日子或 "all"）：更早的写进去也会被清理掉
function clampNote(job) {
  if (!job.clamped_from) return "";
  const days = retention();
  const asked = job.clamped_from === "all" ? "「全部」" : ` ${job.clamped_from} `;
  return `（${days ? `保留 ${days} 天` : "保留期"}：起点从${asked}挪到了 ${taipei(job.start_ts).date}）`;
}

function rowParts(job) {
  const n = (job.chats ?? []).length;
  const clamp = clampNote(job);
  const bare = noDests(job);
  if (job.error) return {mode: "error", text: [`提取历史出错：${job.error}`], open: false, cancel: ACTIVE.includes(job.state), done: !ACTIVE.includes(job.state)};
  switch (job.state) {
    case "scanning": return {mode: "", text: [`提取历史：正在扫描 ${scanned(job)} / ${n} 个会话${clamp}`], open: true, cancel: true};
    case "ready": return {mode: "", text: [bare ? `提取历史：扫好了 ${n} 个会话，${inboxOnly(job)}，等你确认${clamp}`
      : `提取历史：扫好了，${n} 个会话共 ${fmtNum(job.total)} 条要新推送，等你确认${clamp}`], open: true, cancel: true, openLabel: "查看并确认"};
    case "running": {
      // 推的时候这个组暂停监控（发件流先收到历史、再收到新消息），做完照原来的样子开回来；从新建来的（then_run）做完开始监控
      const pause = `（期间暂停监控，${job.then_run ? "做完开始监控" : "做完自动恢复"}）`;
      return {mode: "", text: [(bare ? "提取历史：正在收进监控记录" : `提取历史：放进发件流 ${fmtNum(job.queued)} / ${fmtNum(job.total)} 条`) + pause + clamp],
        cancel: true, progress: !bare};
    }
    case "cancelled": return {mode: "", text: [bare ? "提取历史已取消。" : `提取历史已取消：已经放进发件流的 ${fmtNum(job.queued)} 条照发。`], done: true};
    default: {  // done
      // 完成了就是完成了：只把没打成的 zip、没读到的会话标红。条数是实际新放进发件流的（重跑重叠的区间可能是 0）
      const what = bare ? `已收进监控记录（${inboxOnly(job)}）` : job.queued ? `${fmtNum(job.queued)} 条新放进了发件流` : "没有要新推送的（都已经放进过发件流）";
      const text = [`提取历史完成：${what}。${clamp}`];
      if (job.zip) text.push("zip 存到 ", el("code", "", job.zip), "。");
      else if (job.zip_error) text.push(el("span", "warn", `zip 没打成：${job.zip_error}。`));
      const errs = chatErrors(job);
      if (errs.length) text.push(" ", el("span", "warn", `${errs.length} 个会话没读到（${errs.map((c) => c.name || c.id).join("、")}）。`));
      return {mode: "", text, done: true};
    }
  }
}

function paintRow() {
  const row = byId("backfill-row");
  const job = cur.job;
  const show = Boolean(job && job.group_id === cur.gid && (ACTIVE.includes(job.state) || !dismissed.has(jobKey(job))));
  row.hidden = !show;
  if (!show || !changed("backfill-row", [job, noDests(job), retention()])) return;
  const p = rowParts(job);
  row.dataset.mode = p.mode;
  byId("bf-row-text").replaceChildren(...p.text);
  const bar = byId("bf-row-progress");
  bar.hidden = !p.progress;
  if (p.progress) Object.assign(bar, {max: Math.max(1, job.total), value: job.queued});
  byId("bf-row-open").hidden = !p.open;
  byId("bf-row-open").textContent = p.openLabel ?? "查看";
  byId("bf-row-cancel").hidden = !p.cancel;
  byId("bf-row-dismiss").hidden = !p.done;
}

/* ---------- 对话框 ---------- */
// 对话框画哪一步：这个组有进行中的任务就是它的状态（扫描中 / 等确认 / 放进发件流），没有就是选范围
const stage = () => (cur.job && cur.job.group_id === cur.gid && ACTIVE.includes(cur.job.state) ? cur.job.state : "pick");
const rangeValue = () => form.elements["bf-range"].value;
const today = () => taipei(Date.now() / 1000).date;

// 选的范围从台北哪天的 0 点起（「最近 7 天」含今天）；全部是空串
function rangeStart() {
  const range = rangeValue();
  if (range === "all") return "";
  if (range === "pick") return byId("bf-date").value;
  return taipei(Date.now() / 1000 - (Number(range) - 1) * 86400).date;
}

export function openBackfill(gid, thenRun = false) {
  setBackfillGroup(gid);
  Object.assign(dlg, {thenRun, started: false, busy: false, stage: ""});
  form.reset();
  byId("bf-date").max = today();
  byId("bf-error").hidden = true;
  dialog.showModal();
  paint();
  load();  // 拿最新的：扫好了等确认的直接到预览
}

function paintDialog() {
  if (!dialog.open) return;
  const s = stage();
  // 在看的任务结束了（别处取消了、推完了）：对话框关上，结果看组页那一行
  if (s === "pick" && dlg.stage && dlg.stage !== "pick") return void dialog.close();
  dlg.stage = s;
  const g = groups().find((x) => x.id === cur.gid);
  byId("bf-group").textContent = g?.name ?? "";
  byId("bf-pick").hidden = s !== "pick";
  byId("bf-preview").hidden = s === "pick";
  const go = byId("bf-go");
  go.hidden = s === "running";
  go.textContent = s === "pick" ? "开始扫描" : "确认推送";
  go.disabled = dlg.busy || s === "scanning";
  byId("bf-cancel-job").hidden = s === "pick";
  byId("bf-close").textContent = s === "pick" ? "取消" : "关闭";
  if (s === "pick") paintPick(g);
  else paintPreview(cur.job, g);
}

function paintPick(g) {
  const range = rangeValue();
  byId("bf-date-field").hidden = range !== "pick";
  const start = rangeStart();
  const from = range === "all" ? "从最早的消息起" : start ? `从 ${start}（台北时间 0 点）起` : "从选的那天（台北时间 0 点）起";
  const to = g?.running ? "接上每个会话现在的监控进度，历史和新消息正好接上，不重不漏。" : "到现在为止（监控过的会话接上上次的进度），不重不漏。";
  // 设了「保留多久」：更早的提取了也会被清理掉，服务端会把起点挪到保留期里最早的一天（含今天往前 N 天）
  const days = retention();
  const keep = days > 0 ? taipei(Date.now() / 1000 - (days - 1) * 86400).date : "";
  const cut = keep && (range === "all" || (start && start < keep)) ? `保留 ${days} 天：只提取 ${keep} 起的（更早的提取了也会被清理掉）。` : "";
  byId("bf-end").textContent = `${from}，${to}${cut}`;
}

function paintPreview(job, g) {
  const chats = job.chats ?? [];
  const n = chats.length;
  const bare = noDests(job);
  // 条数是「要新推送的」：还没放进过这个组的目的地发件流的（重跑重叠的区间可能是 0）；没有目的地的组不推，不报条数
  byId("bf-summary").textContent = job.state === "scanning" ? `正在扫描：${scanned(job)} / ${n} 个会话`
    : job.state === "running" ? (bare ? "正在收进监控记录…" : `正在放进发件流：${fmtNum(job.queued)} / ${fmtNum(job.total)} 条`)
    : bare ? `${n} 个会话 · ${inboxOnly(job)}` : job.total ? `${n} 个会话，共 ${fmtNum(job.total)} 条要新推送` : `${n} 个会话，没有要新推送的（都已经放进过发件流）`;
  const days = retention();
  const asked = job.clamped_from === "all" ? "「全部」" : job.clamped_from;
  byId("bf-range-note").textContent = (job.start_ts === null || job.start_ts === undefined ? "范围：全部历史" : `范围：${taipei(job.start_ts).date}（台北时间 0 点）起`)
    + (job.clamped_from ? `。${days ? `保留 ${days} 天` : "保留期"}：原来要的是${asked}，更早的提取了也会被清理掉，所以从这天起` : "");
  if (changed("bf-chats", [chats, bare])) {
    byId("bf-chats").replaceChildren(...chats.map((c) => {
      const li = el("li");
      li.dataset.error = String(Boolean(c.error));
      const count = c.error ? `没读到：${c.error}` : c.count === null || c.count === undefined ? "扫描中…" : bare ? "扫好了" : `${fmtNum(c.count)} 条`;
      li.append(el("span", "bf-chat", c.name || c.id), el("span", "bf-count", count));
      return li;
    }));
  }
  const eta = byId("bf-eta");
  eta.hidden = !(job.eta_min > 0) || job.state === "scanning";
  eta.textContent = `前哨链接网关每分钟最多收 20 批，推完大约要 ${job.eta_min} 分钟。`;
  const names = (g?.destinations ?? []).map((id) => (state.view.destinations ?? []).find((d) => d.id === id)?.name).filter(Boolean);
  byId("bf-dests").textContent = names.length ? `会推到：${names.join("、")}。每条也进监控记录（直接算已读、不弹通知）。`
    : "这个组没选目的地：只收进监控记录（直接算已读、不弹通知），不推。";
}

function showError(message) {
  byId("bf-error").textContent = message;
  byId("bf-error").hidden = false;
}

// 开始扫描（选范围那一步）
async function start() {
  const begin = rangeStart();
  if (rangeValue() === "pick" && !begin) return showError("先选起始日期。");
  if (begin > today()) return showError("起始日期不能晚于今天（台北时间）。");
  byId("bf-error").hidden = true;
  dlg.busy = true;
  paint();
  try {
    const r = await api("backfill-start", {group: cur.gid, start: begin, then_run: dlg.thenRun});
    dlg.started = true;
    setJob(r.job);
  } catch (error) {
    showError(error.message);
  } finally {
    dlg.busy = false;
    paint();
  }
}

// 确认推送（预览那一步）：对话框关上，进度看组页那一行
async function confirmJob() {
  dlg.busy = true;
  paint();
  try {
    const r = await api("backfill-confirm", {job: cur.job.id});
    setJob(r.job);
    dlg.stage = "";
    dialog.close();
    toast("开始放进发件流了，进度在组页上。");
  } catch (error) {
    showError(error.message);
  } finally {
    dlg.busy = false;
    paint();
  }
}

// 取消提取（对话框、组页那一行都用）：已经放进发件流的照发；放进去之前取消不用问
async function cancelJob() {
  const job = cur.job;
  if (!job || !ACTIVE.includes(job.state)) return;
  if (job.state === "running" && !window.confirm("取消提取历史？已经放进发件流的照发，剩下的不再提取。")) return;
  try {
    const r = await api("backfill-cancel", {job: job.id});
    setJob(r.job);
    dlg.stage = "";
    if (dialog.open) dialog.close();
    toast(job.then_run ? "已取消提取历史，开始监控了。" : "已取消提取历史。");
  } catch (error) {
    toast(error.message, "error");
  }
  paint();
}

export function init() {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const s = stage();
    if (dlg.busy) return;
    if (s === "pick") start();
    else if (s === "ready") confirmJob();
  });
  form.addEventListener("change", (event) => {
    if (event.target.name !== "bf-range" && event.target.id !== "bf-date") return;
    byId("bf-error").hidden = true;
    paint();
  });
  byId("bf-close").addEventListener("click", () => dialog.close());
  byId("bf-cancel-job").addEventListener("click", cancelJob);
  // 从新建组来的、没开始扫描就关了：组存好了，但还没在监控
  dialog.addEventListener("close", () => {
    if (dlg.thenRun && !dlg.started) toast("组存好了，还没开始监控：打开右上角的「监控中」开关。");
    Object.assign(dlg, {thenRun: false, stage: ""});
  });
  byId("bf-row-open").addEventListener("click", () => openBackfill(cur.gid));
  byId("bf-row-cancel").addEventListener("click", cancelJob);
  byId("bf-row-dismiss").addEventListener("click", dismiss);
}
