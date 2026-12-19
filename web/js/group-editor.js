// 组设置：监控组的编辑页（地址 #monitor/<组id>/settings，消息流顶栏的齿轮进来；新建是 #monitor/new），在监控页（#monitor-view）的右栏。
// 显示、隐藏由 monitor.js 的路由调 openEditor / closeEditor；离开前问不问：页面里换地址的地方先调 leaveOk，返回、前进键由 app.js 的路由调。
// 顶栏左边「‹ 消息」回这个组的消息（新建没有）；窄窗口里换成「返回」，回上一层（消息；新建回列表）
import {byId, el, svgEl, toast, api, changed, painted, state, groups, pill, recentError, POLL_CHOICES, fmtPoll, render, setLocal, avatarNode} from "./core.js";
import {chatName, sessionInfo, openChatPicker, onSessionsLoaded} from "./sessions.js";
import {destKind, queueOf} from "./destinations.js";
import {openBackfill} from "./backfill.js";
import {contactName} from "./contacts.js";

let selected = null;  // 正在编辑的组 id；"new" 是还没保存的新组；null = 没在编辑
let draft = null;     // 编辑中的组：会话、目的地在这里改，其余字段在表单里
let dirty = false;
let missing = 0;      // 连续几次轮询没看到这个组（被删了）；连着两次才算，免得被保存前发出的那次轮询骗了
let focusOnFill = false;  // 读到这个组、显示出来以后把焦点放进设置（窄窗口是「返回」，宽窗口是标题）
// 「加到监控组…」来的（地址里的 ?add=<会话>）：pendingAdd 是表单填好后要加进会话列表的那个（加一次就清掉，保存后重填不再加）；
// adding 记着这次是带着它来的：组不在了要说一声
let pendingAdd = "";
let adding = false;
const form = byId("group-form");
const blankGroup = () => ({id: "", name: "", chats: [], destinations: [], types: [], include: [], exclude: [], senders: [],
  archive: true, channels: true, poll_sec: null, notify: false});

// moveFocus：从别处点进来的（不是刚打开页面），焦点跟过来；只在设置原来没开着时才挪（别的页、窄窗口的列表进来），宽窗口里换组焦点留在列表上。
// add：「加到监控组…」带来的会话（微信号），填好表单后加进会话列表（见 fill）
export function openEditor(id, moveFocus = false, add = "") {
  focusOnFill = moveFocus && selected === null;
  selected = id;
  draft = null;
  missing = 0;
  pendingAdd = add;
  adding = Boolean(add);
  byId("group-editor").hidden = true;  // 读到这个组才显示；地址里的组不在就一直不显示，等 renderEditor 回监控页
  fill();
}

export function closeEditor() {
  selected = draft = null;
  dirty = false;
  pendingAdd = "";
  adding = false;
  byId("group-editor").hidden = true;
}

// 改了没保存要离开时问一句。页面里的链接、按钮换地址之前先问（取消就不换，返回键的历史不乱）；
// 确定就当没改过，路由那边不再问第二次（路由只管返回、前进键）
export function leaveOk() {
  if (dirty && !window.confirm("这个组改了还没保存，放弃修改？")) return false;
  dirty = false;
  return true;
}
export const isDirty = () => dirty;

// 刚打开页面时组列表还没读到：等轮询回来再填
function fill() {
  if (selected === null || draft) return;
  const g = selected === "new" ? blankGroup() : groups().find((x) => x.id === selected);
  if (!g) return;
  draft = structuredClone(g);
  painted.activity = painted["g-alert"] = "";
  byId("group-editor").hidden = false;
  fillForm();
  // 「加到监控组…」：这个会话还不在组里就加上，处于有改动没保存的状态（组名旁「未保存」），点「保存」才生效；已经在的不重复加
  if (pendingAdd && !draft.chats.includes(pendingAdd)) {
    draft.chats = [...draft.chats, pendingAdd];
    renderChips();
    setDirty(true);
  }
  pendingAdd = "";
  // 窄窗口有「返回」就放那里；宽窗口里「返回」不显示，放标题上（tabindex=-1）
  if (focusOnFill) (byId("g-back").getClientRects().length ? byId("g-back") : byId("g-title")).focus();
  focusOnFill = false;
}

function fillForm() {
  const isNew = !draft.id;
  byId("g-title").textContent = isNew ? "新建监控组" : draft.name;
  form.name.value = draft.name;
  for (const box of form.querySelectorAll("input[name=types]")) box.checked = draft.types.includes(box.value);
  form.include.value = draft.include.join("，");
  form.exclude.value = draft.exclude.join("，");
  form.senders.value = draft.senders.join("，");
  fillPoll();
  form.poll_sec.value = POLL_CHOICES.includes(draft.poll_sec) ? String(draft.poll_sec) : "";
  form.notify.checked = Boolean(draft.notify);
  form.archive.checked = draft.archive;
  form.channels.checked = draft.channels;
  byId("g-archive-note").hidden = isNew;
  byId("g-delete").textContent = isNew ? "放弃新建" : "删除这个组";
  byId("g-save").textContent = isNew ? "保存并开始" : "保存";
  byId("g-to-stream").hidden = isNew;
  byId("g-to-stream").setAttribute("href", isNew ? "#monitor" : "#monitor/" + encodeURIComponent(draft.id));
  renderChips();
  renderDestChecks();
  syncArchivePath();
  setDirty(false);
  renderEditor();
}

// 「多久查一次」：第一项跟随全局（写出现在的全局值），其余是可选的间隔
function fillPoll() {
  const select = byId("g-poll");
  const global = state.view.settings?.poll_sec ?? state.view.monitor?.poll_sec ?? 30;
  const first = `跟随全局（${fmtPoll(global)}）`;
  if (select.options.length) {
    if (select.options[0].textContent !== first) select.options[0].textContent = first;  // 下拉开着时别每次轮询都动它
    return;
  }
  select.append(new Option(first, ""), ...POLL_CHOICES.map((sec) => new Option(fmtPoll(sec), String(sec))));
}

function syncArchivePath() {
  const root = state.view.settings?.archive_dir ?? "~/Downloads/微信消息";
  byId("g-archive-path").textContent = `${root} / ${form.name.value.trim() || "组名"} / 日期.jsonl`;
}

function setDirty(on) {
  dirty = on;
  byId("g-save-state").textContent = on ? "有改动未保存" : "";
  byId("g-save").disabled = !on && Boolean(draft?.id);
  if (draft) syncStatus();
}

// 组名旁的状态：新建的、有改动没保存的写「未保存」，别的写监控中（每多久查一次）或已暂停
function syncStatus() {
  const live = groups().find((g) => g.id === selected);
  const unsaved = !draft.id || dirty;
  byId("g-status").dataset.unsaved = String(unsaved);  // 窄窗口里平时藏着，「未保存」照样露出来（style.css）
  pill(byId("g-status"), !unsaved && live?.running ? "running" : "idle",
    unsaved ? "未保存" : live?.running ? `监控中 · 每 ${fmtPoll(live.poll_sec_effective ?? live.poll_sec ?? 30)}` : "已暂停");
}

// 状态、活动、全局间隔跟着轮询变；表单里正在填的不动
export function renderEditor() {
  if (selected === null) return;
  fill();
  const live = groups().find((g) => g.id === selected);
  // 没有这个组（地址里的组不存在、或编辑时在别处删了）：回监控页（宽窗口选第一个组，窄窗口回列表）
  if (selected !== "new" && state.connected && !live) {
    if (++missing >= 2) {
      dirty = false;
      if (adding) toast("这个监控组已经不在了", "error");  // 「加到监控组…」选的组刚在别处删了
      location.replace("#monitor");
    }
    return;
  }
  missing = 0;
  if (!draft) return;
  fillPoll();
  syncQueues();
  syncStatus();
  renderAlert();
  const items = (state.view.monitor?.activity ?? []).filter((a) => a.group === draft.id || !a.group);
  byId("activity-empty").hidden = items.length > 0;
  if (!changed("activity", [draft.id, items])) return;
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

// 窄栏状态变红的那个错误是这个组的：顶栏下面写明原因（同第一阶段记录页顶栏的那句），并展开「最近活动」让出错那行看得见。
// 进组时、或出了新错误时展开一次：用户收起来后，下一次轮询不再替他展开（fill 里把 painted["g-alert"] 清掉）
function renderAlert() {
  const err = recentError();
  const mine = Boolean(draft.id) && err?.group === draft.id;
  const alert = byId("g-alert");
  const reason = mine ? `出错了（${err.time}）：` + (err.chat ? `${err.chat} · ` : "") + err.detail : "";
  alert.hidden = !mine;
  if (alert.textContent !== reason) alert.textContent = reason;
  if (changed("g-alert", mine ? [err.time, err.detail] : null) && mine) byId("g-activity-box").open = true;
}

// 会话标签：小头像（真头像，标签存的就是会话的微信号）、名字、×。不在会话列表里的（从联系人页加的、很久没聊过的）名字用联系人目录里的（读过才有）
function renderChips() {
  byId("g-chats").replaceChildren(...draft.chats.map((user) => {
    const name = chatName(user) !== user ? chatName(user) : contactName(user) || user;
    const kind = user === "filehelper" ? "filehelper" : sessionInfo(user)?.is_group ? "group" : "";
    const li = el("li", "chip");
    const remove = el("button", "chip-x", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `不再监控「${name}」`);
    remove.addEventListener("click", () => {
      draft.chats = draft.chats.filter((c) => c !== user);
      renderChips();
      setDirty(true);
    });
    li.append(avatarNode(name, kind, {small: true, id: user}), el("span", "", name), remove);
    return li;
  }));
  byId("g-chats").hidden = !draft.chats.length;
  byId("g-chats-add").textContent = draft.chats.length ? "增减会话" : "选择会话";
}

// 目的地类型的小图标（线条，颜色跟 CSS 的 currentColor）：webhook 尖括号、WeImporter 数据库、前哨链接网关 链子、拉取口 下载盘
const DEST_ICONS = {
  webhook: "M9 8 5 12l4 4M15 8l4 4-4 4",
  weimporter: "M5 7c0-1.1 3.1-2 7-2s7 .9 7 2-3.1 2-7 2-7-.9-7-2ZM5 7v10c0 1.1 3.1 2 7 2s7-.9 7-2V7M5 12c0 1.1 3.1 2 7 2s7-.9 7-2",
  qianshao: "M10 14a3.5 3.5 0 0 0 5 0l3-3a3.5 3.5 0 0 0-5-5l-.8.8M14 10a3.5 3.5 0 0 0-5 0l-3 3a3.5 3.5 0 0 0 5 5l.8-.8",
  pull: "M12 4v10m-4-4 4 4 4-4M5 19h14",
};
function destIcon(type) {
  const box = el("span", "dest-icon");
  box.dataset.type = type;
  box.setAttribute("aria-hidden", "true");  // 类型的字就在名字下面
  const svg = svgEl("svg", {viewBox: "0 0 24 24", width: 16, height: 16, fill: "none", stroke: "currentColor", "stroke-width": 1.7, "stroke-linecap": "round", "stroke-linejoin": "round"});
  svg.append(svgEl("path", {d: DEST_ICONS[type] ?? DEST_ICONS.webhook}));
  box.append(svg);
  return box;
}

function renderDestChecks() {
  const list = state.view.destinations ?? [];
  byId("g-dests-empty").hidden = list.length > 0;
  byId("g-dests").replaceChildren(...list.map((d) => {
    const label = el("label", "check");
    const box = el("input");
    box.type = "checkbox";
    box.checked = draft.destinations.includes(d.id);
    box.addEventListener("change", () => {
      draft.destinations = box.checked ? [...draft.destinations, d.id] : draft.destinations.filter((x) => x !== d.id);
      setDirty(true);
    });
    // 勾选框后面一个类型小图标；名字下面写类型和这个目的地最近一次的发送状态（点 + 字，.dest-last）；右边是发件流的排队 N · 失败 N（失败 = 搁置的批次）
    const main = el("span", "dest-main");
    const last = el("span", "dest-last");
    last.append(el("i"), el("span"));
    const sub = el("span", "dest-sub");
    sub.append(el("span", "quiet", destKind(d)), last);
    main.append(el("span", "dest-name", d.name), sub);
    label.append(box, destIcon(d.type), main, el("span", "dest-queue"));
    const li = el("li");
    li.dataset.dest = d.id;
    li.dataset.pull = String(d.type === "pull");
    li.append(label);
    return li;
  }));
  syncQueues();
}

// 排队数、最近一次发送跟着轮询变（destinations.js 看着组设置时会读 /api/outbox）：就地改字，勾选框不重画
function syncQueues() {
  for (const li of byId("g-dests").children) {
    const q = queueOf(li.dataset.dest);
    const span = li.querySelector(".dest-queue");
    const text = q ? `排队 ${q.queued} · 失败 ${q.parked.length}` : "";
    if (span.textContent !== text) span.textContent = text;
    span.dataset.bad = String(Boolean(q?.parked.length));
    // 最近一次发出（拉取口是被取走）的时间，台北「月-日 时:分」；有搁置的批次、暂停发送的标红，同目的地页
    const pull = li.dataset.pull === "true";
    const last = li.querySelector(".dest-last");
    const base = !q ? "" : q.last_sent ? `${pull ? "最近一次被取走" : "最近一次发出"} ${q.last_sent.slice(5, 16)}` : pull ? "还没被取走过" : "还没发出过";
    const line = base + (q?.parked.length ? ` · 搁置 ${q.parked.length} 批` : "") + (q?.hold ? " · 暂停发送" : "");
    if (last.lastChild.textContent !== line) last.lastChild.textContent = line;
    last.hidden = !line;
    last.dataset.ok = !q ? "" : q.parked.length || q.hold ? "false" : q.last_sent ? "true" : "";
  }
}

// 目的地列表变了（destinations.js 的回调）：勾选框跟着重画
export function destsChanged() {
  if (draft) renderDestChecks();
}

// 在编辑页里「添加目的地」加好的，顺手勾上
export function destAdded(id) {
  if (!draft || byId("group-editor").hidden || byId("monitor-view").hidden) return;
  draft.destinations = [...draft.destinations, id];
  renderDestChecks();
  setDirty(true);
}

// backfill：「保存并提取历史」。新建组：存好不开始监控，换到这个组、打开提取历史（提取完再开始，then_run）；
// 已有的组：有改动先存，存好打开提取历史（照原来的监控状态，做完照原样）；没改动就不存，直接打开
async function saveGroup(backfill = false) {
  if (!draft) return;
  if (backfill && draft.id && !dirty) return openBackfill(draft.id);
  const name = form.name.value.trim();
  if (!name) {
    form.name.focus();
    toast("先给这个组起个名字。", "error");
    return;
  }
  const isNew = !draft.id;
  if (isNew && !draft.chats.length) {
    toast("先选要盯的会话：点「选择会话」。", "error");
    return;
  }
  const {id, chats, destinations} = draft;
  const payload = {...(id ? {id} : {}), name, chats, destinations,
    types: [...form.querySelectorAll("input[name=types]:checked")].map((b) => b.value),
    include: form.include.value, exclude: form.exclude.value, senders: form.senders.value,
    poll_sec: form.poll_sec.value ? Number(form.poll_sec.value) : null, notify: form.notify.checked,
    archive: form.archive.checked, channels: form.channels.checked};
  byId("g-save").disabled = byId("g-save-backfill").disabled = true;
  byId("g-save-state").textContent = "保存中…";
  try {
    const r = await api("group-save", payload);
    setLocal("monitor", r.monitor);
    if (isNew && backfill) {
      dirty = false;
      const gid = r.group.id;
      // 路由换页时会关掉开着的对话框：等它换完再打开（hashchange 按登记顺序，路由在前）。留在这个组的设置里：进度行在这里
      window.addEventListener("hashchange", () => openBackfill(gid, true), {once: true});
      location.hash = `#monitor/${encodeURIComponent(gid)}/settings`;
      render();
      return;
    }
    if (isNew) {
      // 新建的「保存并开始」：存好就开始监控，换到这个组
      dirty = false;
      try {
        setLocal("monitor", await api("group-run", {id: r.group.id, running: true}));
        toast(destinations.length ? "已保存，开始监控了。" : "已保存，开始监控了。没选目的地，新消息只收进监控记录。");
      } catch (error) {
        toast(error.message, "error");
      }
      location.hash = `#monitor/${encodeURIComponent(r.group.id)}/settings`;
      render();
      return;
    }
    draft = null;
    fill();
    render();
    byId("g-save-state").textContent = "已保存";
    if (backfill) openBackfill(id);
  } catch (error) {
    setDirty(true);
    toast(error.message, "error");
  } finally {
    byId("g-save-backfill").disabled = false;
  }
}

async function deleteGroup() {
  if (!draft) return;
  if (!draft.id) {
    dirty = false;
    location.hash = "#monitor";
    return;
  }
  if (!window.confirm(`删除监控组「${draft.name}」？只在这个组里、没收藏的消息从监控记录里拿掉；已经存下的 JSON 不会删。`)) return;
  try {
    setLocal("monitor", await api("group-delete", {id: draft.id}));
    dirty = false;
    location.hash = "#monitor";
    render();
    toast("已删除。");
  } catch (error) {
    toast(error.message, "error");
  }
}

export function init() {
  form.addEventListener("input", (event) => {
    if (event.target === form.name) syncArchivePath();
    setDirty(true);
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    saveGroup();
  });
  byId("g-delete").addEventListener("click", deleteGroup);
  byId("g-save-backfill").addEventListener("click", () => saveGroup(true));
  // 窄窗口顶栏左边的「返回」：回上一层——这个组的消息，新建的回列表；改了没保存先问
  byId("g-back").addEventListener("click", () => {
    if (leaveOk()) location.hash = selected && selected !== "new" ? "#monitor/" + encodeURIComponent(selected) : "#monitor";
  });
  // 选会话（对话框在 sessions.js）：点「完成」时合并进 draft（这时组可能已经在别处删了）
  byId("g-chats-add").addEventListener("click", () => draft && openChatPicker(draft.chats, (picked) => {
    if (!draft) return;
    const before = draft.chats;
    draft.chats = [...before.filter((c) => picked.has(c)), ...[...picked].filter((c) => !before.includes(c))];
    if (JSON.stringify(before) !== JSON.stringify(draft.chats)) setDirty(true);
    renderChips();
  }));
  // 会话列表读完后，会话标签换成名字
  onSessionsLoaded(() => { if (draft) renderChips(); });
}
