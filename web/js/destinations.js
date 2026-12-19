// 目的地页（#destinations；监控组里勾选发到哪儿）——列表（发件流状态：排队、暂停、搁置的批次，全部重试 / 全部丢弃）、测试、更新令牌、删除、
// 添加对话框、更新令牌对话框、webhook 密钥 / 拉取令牌对话框
import {byId, el, toast, api, changed, state, groups, render, setLocal, taipei} from "./core.js";

// 四种类型：推的三种由发送线程按发件流顺序发出去，拉取口等接收端来取
const KINDS = {webhook: "Webhook（推）", qianshao: "前哨链接网关（推）", weimporter: "WeImporter（推）", pull: "拉取口（拉）"};
export const destKind = (d) => (KINDS[d.type] ?? d.type) + (d.type === "webhook" ? (d.content === "links" ? "· 文章链接" : "· JSON") : "");

// 组设置（group-editor.js）也要知道：列表变了、添加成功后，通过 init(hooks) 传进来的回调通知它（app.js 接线）
//   hooks.listChanged()    目的地列表重画时（编辑器里的勾选框跟着重画）
//   hooks.added(id)        新目的地添加成功、列表已刷新之后（从监控组里加的，顺手勾上）
let hooks = {listChanged() {}, added(id) {}};

/* ---------- 发件流状态（/api/outbox） ---------- */
// 目的地 id → {queued, parked: [{batch_id, seq, count, reason, created}], last_sent, hold: null | {until, reason, permanent}}；还没读到是 null。
// 每个页面都读（侧栏红点要看它）：看着「目的地」页或组设置时每次轮询读一次（至少隔 1.5 秒），别处隔 15 秒读一次（at 是上次读的时刻）
let outbox = null;
let outboxBusy = false;
let outboxAt = -Infinity;
const OUTBOX_WATCH_MS = 1500;
const OUTBOX_IDLE_MS = 15000;
export const queueOf = (id) => outbox && (outbox[id] ?? {queued: 0, parked: [], last_sent: null, hold: null});

// 侧栏「目的地」图标的红点：往目的地发送出了问题。发件流打不开；某个目的地最近一次手动「测试」失败；
// 发件流里某个目的地暂停发送（hold：永久的是要人处理，不永久的是失败后退避到 until——接口只给没到期的；状态行也都按失败画）；某个目的地有搁置的批次。
// 真的推送失败不写进目的地的 last（只有「测试」会写），只在发件流里看得到；发件流还没读到时只看前两项
export function destAlert() {
  const list = state.view.destinations ?? [];
  return Boolean(state.view.outbox_error) || list.some((d) => {
    const s = queueOf(d.id);
    return d.last?.ok === false || Boolean(s?.hold) || (s?.parked.length ?? 0) > 0;
  });
}

async function loadOutbox() {
  outboxBusy = true;
  outboxAt = performance.now();
  try {
    const r = await api("outbox");
    if (JSON.stringify(r) !== JSON.stringify(outbox)) {
      outbox = r;
      render();
    }
  } catch {
    // 连不上时顶栏会说；下一次轮询再读
  } finally {
    outboxBusy = false;
  }
}

const watching = () => !byId("destinations-view").hidden
  || (!byId("monitor-view").hidden && !byId("group-editor").hidden);

// 拉取口的地址（这一页的「拉取口」里设的；监听 0.0.0.0 时本机用 127.0.0.1 连）
function feedAddress() {
  const feed = state.view.settings?.feed ?? {host: "127.0.0.1", port: 8766};
  return `${feed.host === "0.0.0.0" ? "127.0.0.1" : feed.host}:${feed.port}`;
}

// 搁置的批次建于什么时候：台北的「月-日 时:分」
const when = (ts) => (typeof ts === "number" ? `${taipei(ts).date.slice(5)} ${taipei(ts).time}` : String(ts ?? ""));
// 暂停到什么时候：台北的「时:分」，不是今天（台北）的带上「月-日」
const until = (ts) => (taipei(ts).date === taipei(Date.now() / 1000).date ? taipei(ts).time : when(ts));

// 小按钮：文字、读屏念的、点了做什么（拿到按钮本身，好在请求期间禁用）
function smallButton(text, label, onClick, tone = "") {
  const button = el("button", tone ? `btn small ${tone}` : "btn small", text);
  button.type = "button";
  button.setAttribute("aria-label", label);
  button.addEventListener("click", () => onClick(button));
  return button;
}

// 列表本身（名字、类型、地址、按钮、哪些组在用）变了才整个重画，组设置里的勾选框跟着重画；
// 发件流的状态（排队数、暂停、搁置的批次）跟着轮询变，只就地换每个目的地的状态块：排队数一变就重画勾选框会丢焦点
export function renderDestinations() {
  const broken = state.view.outbox_error ?? "";
  if (state.connected && !broken && !outboxBusy && performance.now() - outboxAt >= (watching() ? OUTBOX_WATCH_MS : OUTBOX_IDLE_MS)) loadOutbox();
  const list = state.view.destinations ?? [];
  byId("dest-empty").hidden = list.length > 0;
  // 发件流打不开（outbox.db 坏了）：状态读不到，顶上写原因
  const notice = byId("dest-outbox-error");
  if (notice.textContent !== broken) notice.textContent = broken;
  notice.hidden = !broken;
  const users = (d) => groups().filter((g) => g.destinations.includes(d.id)).map((g) => g.name);
  if (changed("dests", [list, list.map(users), feedAddress()])) {
    hooks.listChanged();
    byId("dest-list").replaceChildren(...list.map((d) => destItem(d, users(d))));
  }
  syncStatus(list, broken);
}

function destItem(d, used) {
  const pull = d.type === "pull";
  const li = el("li", "dest");
  li.dataset.dest = d.id;
  const head = el("div", "dest-head");
  head.append(el("strong", "", d.name), el("span", "dest-kind", destKind(d)));
  const actions = el("div", "dest-actions");
  // 拉取口没有「测试」：它不往外发，等接收端来取；它的令牌是这边生成的，只能换一个新的
  if (!pull) actions.append(smallButton("测试", `测试「${d.name}」`, (b) => testDest(d, b)));
  actions.append(pull ? smallButton("换一个令牌", `给「${d.name}」换一个拉取令牌`, (b) => rotateToken(d, b))
    : smallButton("更新令牌", `更新「${d.name}」的令牌`, () => openToken(d)));
  actions.append(smallButton("删除", `删除「${d.name}」`, () => deleteDest(d), "danger"));
  head.append(actions);
  const where = pull ? `接收端用拉取令牌从拉取口取：${feedAddress()}` : d.url;
  const url = el("div", "dest-url", where);
  url.title = where;
  li.append(head, url, el("div", "dest-status"), el("div", "dest-used", used.length ? `监控组：${used.join("、")}` : "还没有监控组发到这里"));
  return li;
}

// 每个目的地的状态块：状态没变不动它
function syncStatus(list, broken) {
  const days = state.view.settings?.retention_days ?? 0;
  for (const li of byId("dest-list").children) {
    const d = list.find((x) => x.id === li.dataset.dest);
    const box = li.querySelector(".dest-status");
    if (!d || !box) continue;
    const key = JSON.stringify([queueOf(d.id), broken, days]);
    if (box.statusKey === key) continue;
    box.statusKey = key;
    box.replaceChildren(...statusParts(d, broken, days));
  }
}

// 最近一次发出（拉取口是被取走）、排队数；暂停发送（到什么时候 / 要人处理）；有暂停、搁置的给「全部重试」「全部丢弃」；搁置的批次
function statusParts(d, broken, days) {
  const pull = d.type === "pull";
  const s = queueOf(d.id);
  const line = el("div", "dest-last");
  line.append(el("i"));
  if (broken) {
    line.dataset.ok = "false";
    line.append("读不到发件流（原因在上面）");
    return [line];
  }
  if (!s) {
    line.append("正在读发件流…");
    return [line];
  }
  const hold = s.hold;
  line.dataset.ok = s.parked.length || hold ? "false" : s.last_sent ? "true" : "";
  const last = pull ? (s.last_sent ? `最近一次被取走 ${s.last_sent}` : "还没被取走过") : (s.last_sent ? `最近一次发出 ${s.last_sent}` : "还没发出过");
  // 拉取口没人来取的批次跟着「保留多久」删（Ruling 9），删之前都在这里看得到
  const keep = pull && s.queued && days > 0 ? ` · 没取走的建批 ${days} 天后删` : "";
  line.append(`${last} · ${pull ? "等着取" : "排队"} ${s.queued}` + (s.parked.length ? ` · 搁置 ${s.parked.length} 批` : "") + keep);
  const parts = [line];
  if (hold) {
    const why = hold.reason || "原因不明";
    const note = el("p", "dest-hold", hold.permanent ? `要处理：${why}` : `暂停发送到 ${until(hold.until)}：${why}`);
    note.dataset.tone = hold.permanent ? "error" : "";
    parts.push(note);
  }
  if (hold || s.parked.length) {
    const fix = el("div", "dest-fix");
    fix.append(smallButton("全部重试", `「${d.name}」搁置的全部放回发件流，马上接着发`, (b) => retryAll(d, b)),
      smallButton("全部丢弃", `丢弃「${d.name}」排队和搁置的批次`, (b) => discardAll(d, b), "danger"));
    parts.push(fix);
  }
  if (s.parked.length) parts.push(parkedList(d, s.parked, days));
  return parts;
}

// 搁置的批次（发不出去、等人处理）：原因、第几批几条、什么时候建的（过了保留期删）；重试放回发件流，丢弃就不再发到这里
function parkedList(d, parked, days) {
  const ul = el("ul", "parked");
  ul.setAttribute("aria-label", `「${d.name}」搁置的批次`);
  for (const b of parked) {
    const li = el("li");
    const what = el("div", "parked-what");
    const meta = `第 ${b.seq} 批 · ${b.count} 条 · ${when(b.created)} 建` + (days > 0 ? `，${days} 天后删` : "");
    what.append(el("span", "parked-why", b.reason || "原因不明"), el("span", "parked-meta", meta));
    const actions = el("div", "parked-actions");
    actions.append(smallButton("重试", `重试第 ${b.seq} 批`, (button) => parkedAction("outbox-retry", d, b, button)),
      smallButton("丢弃", `丢弃第 ${b.seq} 批`, (button) => parkedAction("outbox-discard", d, b, button), "danger"));
    li.append(what, actions);
    ul.append(li);
  }
  return ul;
}

// 丢弃 = 这些消息不会再发到这个目的地（入过队的登记留着，「发到…」也不会再发；Ruling 11）
const discardNote = (d) => `这些消息不会再发到「${d.name}」（「发到…」也不会再发）；监控记录里的消息还在。`;

async function parkedAction(action, d, b, button) {
  const discard = action === "outbox-discard";
  if (discard && !window.confirm(`丢弃第 ${b.seq} 批（${b.count} 条）？${discardNote(d)}`)) return;
  button.disabled = true;
  try {
    await api(action, {dest: d.id, batch: b.batch_id});
    toast(discard ? "已丢弃。" : "放回发件流了，按顺序重新发。");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
    await loadOutbox();
  }
}

// 「全部重试」：搁置的全部放回发件流，排队的计时清零，解除暂停（改好令牌、地址之后点）
async function retryAll(d, button) {
  button.disabled = true;
  try {
    const r = await api("outbox-retry-all", {dest: d.id});
    toast(r.batches ? `放回发件流 ${r.batches} 批，接着往「${d.name}」发。` : `接着往「${d.name}」发了。`);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
    await loadOutbox();
  }
}

// 「全部丢弃」：排队的和搁置的都丢（正在发的那一批不动），解除暂停
async function discardAll(d, button) {
  const s = queueOf(d.id) ?? {queued: 0, parked: []};
  const n = s.queued + s.parked.length;
  if (!window.confirm(`丢弃「${d.name}」排队和搁置的 ${n} 批？${discardNote(d)}正在发的那一批不动。`)) return;
  button.disabled = true;
  try {
    const r = await api("outbox-discard-all", {dest: d.id});
    toast(`已丢弃 ${r.batches} 批，不会再发到「${d.name}」。`);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
    await loadOutbox();
  }
}

// 拉取口换一个令牌：旧的马上失效，新的用只显示一次的密钥框给
async function rotateToken(d, button) {
  if (!window.confirm(`给「${d.name}」换一个拉取令牌？旧令牌马上不能用，接收端要换上新的；没取走的批次还在。`)) return;
  button.disabled = true;
  try {
    const r = await api("destination-rotate-token", {dest: d.id});
    showSecret("pull", r.token, r.note);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

/* ---------- 更新令牌（对话框）：目的地 id 不变，发件流里排队、搁置的都还在 ---------- */
const TOKEN_KINDS = {
  weimporter: {label: "WeImporter 令牌", note: "WeImporter 里生成的接收令牌（至少 32 位），存进 macOS 钥匙串，不落盘。", required: true},
  qianshao: {label: "上传口令", note: "前哨管理员签发的口令，存进 macOS 钥匙串。同一个前哨网关的目的地共用一个口令：这里改了，它们都跟着换。", required: true},
  webhook: {label: "对方令牌", note: "推送时放进 Authorization: Bearer。留空 = 不带。", required: false},
};
const tokenDialog = byId("token-dialog");
const tokenForm = byId("token-form");
let tokenDest = null;

function openToken(d) {
  tokenDest = d;
  const kind = TOKEN_KINDS[d.type] ?? TOKEN_KINDS.weimporter;
  byId("token-title").textContent = `更新令牌 · ${d.name}`;
  byId("token-label").textContent = kind.label;
  byId("token-note").textContent = `${kind.note}改好后有暂停、搁置的，点「全部重试」。`;
  byId("token-value").value = "";
  byId("token-error").hidden = true;
  tokenDialog.showModal();
}

async function saveToken() {
  const d = tokenDest;
  const token = byId("token-value").value;
  const box = byId("token-error");
  if (!d) return;
  if ((TOKEN_KINDS[d.type]?.required ?? true) && !token.trim()) {
    box.textContent = "先填令牌。";
    box.hidden = false;
    byId("token-value").focus();
    return;
  }
  const save = byId("token-save");
  save.disabled = true;
  box.hidden = true;
  try {
    await api("destination-update-token", {dest: d.id, token});
    tokenDialog.close();
    toast(`「${d.name}」的令牌已更新。有暂停、搁置的，点「全部重试」接着发。`);
  } catch (error) {
    box.textContent = error.message;
    box.hidden = false;
  } finally {
    save.disabled = false;
  }
}

async function refreshDestinations() {
  const data = await api("destinations");
  setLocal("destinations", data.destinations);
  outboxAt = -Infinity;  // 新加的目的地也要有状态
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
  if (!window.confirm(`删除目的地「${d.name}」？用到它的监控组不再发给它；它排队和搁置的批次会一起丢弃，这些消息不会再发到这里。`)) return;
  try {
    await api("destination-delete", {id: d.id});
    await refreshDestinations();
    toast("已删除。");
  } catch (error) {
    toast(error.message, "error");
  }
}

/* ---------- 添加目的地（对话框） ---------- */
const destDialog = byId("dest-dialog");
const destForm = byId("dest-form");
const URL_LABEL = {webhook: "webhook 地址", qianshao: "前哨网关地址", weimporter: "WeImporter 地址"};
const URL_HINT = {webhook: "https://your-bot.example/wechat", qianshao: "https://ingest.example.org", weimporter: "https://import.example.org"};

// 每种类型要填的：webhook 地址 + 发送内容 + 可选令牌；前哨地址 + 上传口令（只收文章链接）；WeImporter 地址 + 令牌；拉取口只要名称
function syncDestForm() {
  const type = destForm.elements.type.value;
  const show = {"dest-url-field": type !== "pull", "dest-content-field": type === "webhook" || type === "qianshao",
    "dest-bearer-field": type === "webhook", "dest-password-field": type === "qianshao", "dest-token-field": type === "weimporter",
    "dest-pull-note": type === "pull", "dest-url-note": type === "weimporter"};
  for (const [id, on] of Object.entries(show)) byId(id).hidden = !on;
  // 藏起来的不参与表单校验（地址、令牌是必填）
  byId("dest-url").disabled = type === "pull";
  byId("dest-token").disabled = type !== "weimporter";
  byId("dest-url-label").textContent = URL_LABEL[type] ?? "地址";
  byId("dest-url").placeholder = URL_HINT[type] ?? "";
  // 前哨只收文章链接
  for (const radio of destForm.elements.content) {
    radio.disabled = type === "qianshao" && radio.value !== "links";
    if (type === "qianshao") radio.checked = radio.value === "links";
  }
}

function openDestDialog() {
  destForm.reset();
  syncDestForm();
  byId("dest-error").hidden = true;
  destDialog.showModal();
}

// 只发这种类型用得上的字段
function destPayload() {
  const type = destForm.elements.type.value;
  const payload = {type, name: byId("dest-name").value};
  if (type !== "pull") payload.url = byId("dest-url").value;
  if (type === "webhook") Object.assign(payload, {content: destForm.elements.content.value, bearer: byId("dest-bearer").value});
  if (type === "qianshao") Object.assign(payload, {content: "links", password: byId("dest-password").value});
  if (type === "weimporter") payload.token = byId("dest-token").value;
  return payload;
}

// 只显示一次的东西：webhook 的签名 secret、拉取口的拉取令牌（note 是服务端给的那句「只显示这一次」）
function showSecret(kind, value, note = "") {
  const pull = kind === "pull";
  byId("secret-title").textContent = pull ? "记下拉取令牌" : "记下签名 secret";
  byId("secret-label").textContent = pull ? "拉取令牌" : "签名 secret";
  byId("secret-note-webhook").hidden = pull;
  byId("secret-note-pull").hidden = !pull;
  byId("secret-pull-once").textContent = note || "拉取令牌只显示这一次";
  byId("secret-value").value = value;
  byId("secret-dialog").showModal();
}

export function init(callbacks) {
  hooks = callbacks;
  for (const radio of destForm.elements.type) radio.addEventListener("change", syncDestForm);
  byId("dest-open").addEventListener("click", openDestDialog);
  byId("g-dest-add").addEventListener("click", openDestDialog);
  byId("dest-cancel").addEventListener("click", () => destDialog.close());

  destForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = destPayload();
    const submit = byId("dest-add");
    submit.disabled = true;
    byId("dest-error").hidden = true;
    try {
      const r = await api("destination-add", payload);
      destDialog.close();
      await refreshDestinations();
      hooks.added(r.id);
      if (r.secret) showSecret("webhook", r.secret);
      else if (r.token) showSecret("pull", r.token, r.note);
      else toast("已添加。");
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

  tokenForm.addEventListener("submit", (event) => {
    event.preventDefault();
    saveToken();
  });
  byId("token-cancel").addEventListener("click", () => tokenDialog.close());
  tokenDialog.addEventListener("close", () => {
    byId("token-value").value = "";
    tokenDest = null;
  });
}
