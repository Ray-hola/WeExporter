// 组设置：收件箱里点「组设置」，右栏换成这个组的编辑页（#inbox/<组id>/settings；新建是 #inbox/new/settings）。
// 显示、隐藏由 inbox.js 的路由调 openEditor / closeEditor；离开前问不问：页面里换地址的地方先调 leaveOk，返回、前进键由 app.js 的路由调
import {byId, el, toast, api, changed, painted, state, groups, pill, POLL_CHOICES, fmtPoll, render, setLocal} from "./core.js";
import {chatName, openChatPicker, onSessionsLoaded} from "./sessions.js";
import {destKind, queueOf} from "./destinations.js";
import {openBackfill} from "./backfill.js";

let selected = null;  // 正在编辑的组 id；"new" 是还没保存的新组；null = 没在编辑
let draft = null;     // 编辑中的组：会话、目的地在这里改，其余字段在表单里
let dirty = false;
let missing = 0;      // 连续几次轮询没看到这个组（被删了）；连着两次才算，免得被保存前发出的那次轮询骗了
let focusOnFill = false;  // 读到这个组、显示出来以后把焦点放到「返回消息」
const form = byId("group-form");
const blankGroup = () => ({id: "", name: "", chats: [], destinations: [], types: [], include: [], exclude: [], senders: [],
  archive: true, channels: true, poll_sec: null, notify: false});

// moveFocus：从别处点进来的（不是刚打开页面），焦点跟过来
export function openEditor(id, moveFocus = false) {
  selected = id;
  draft = null;
  missing = 0;
  focusOnFill = moveFocus;
  byId("group-editor").hidden = true;  // 读到这个组才显示；地址里的组不在就一直不显示，等路由回「全部」
  fill();
}

export function closeEditor() {
  selected = draft = null;
  dirty = false;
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
  painted.activity = "";
  byId("group-editor").hidden = false;
  fillForm();
  if (focusOnFill) byId("g-back").focus();
  focusOnFill = false;
}

function fillForm() {
  const isNew = !draft.id;
  byId("g-title").textContent = isNew ? "新建监控组" : "组设置";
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
  byId("g-save-backfill").hidden = !isNew;  // 已有的组在组页头点「提取历史…」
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
}

// 状态、活动、全局间隔跟着轮询变；表单里正在填的不动
export function renderEditor() {
  if (selected === null) return;
  fill();
  const live = groups().find((g) => g.id === selected);
  // 没有这个组（地址里的组不存在、或编辑时在别处删了）：回「全部」
  if (selected !== "new" && state.connected && !live) {
    if (++missing >= 2) {
      dirty = false;
      location.replace("#inbox");
    }
    return;
  }
  missing = 0;
  if (!draft) return;
  fillPoll();
  syncQueues();
  pill(byId("g-status"), live?.running ? "running" : "idle",
    !draft.id ? "未保存" : live?.running ? `监控中 · 每 ${fmtPoll(live.poll_sec_effective ?? live.poll_sec ?? 30)}` : "已暂停");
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

function renderChips() {
  byId("g-chats").replaceChildren(...draft.chats.map((user) => {
    const name = chatName(user);
    const li = el("li", "chip");
    const remove = el("button", "chip-x", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `不再监控「${name}」`);
    remove.addEventListener("click", () => {
      draft.chats = draft.chats.filter((c) => c !== user);
      renderChips();
      setDirty(true);
    });
    li.append(el("span", "", name), remove);
    return li;
  }));
  byId("g-chats").hidden = !draft.chats.length;
  byId("g-chats-add").textContent = draft.chats.length ? "增减会话" : "选择会话";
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
    // 类型下面写这个目的地的发件流：排队 N · 失败 N（失败 = 搁置的批次）
    const meta = el("span", "dest-meta");
    meta.append(el("span", "quiet", destKind(d)), el("span", "dest-queue"));
    label.append(box, el("span", "", d.name), meta);
    const li = el("li");
    li.dataset.dest = d.id;
    li.append(label);
    return li;
  }));
  syncQueues();
}

// 排队数跟着轮询变（destinations.js 看着组设置时会读 /api/outbox）：就地改字，勾选框不重画
function syncQueues() {
  for (const li of byId("g-dests").children) {
    const q = queueOf(li.dataset.dest);
    const span = li.querySelector(".dest-queue");
    const text = q ? `排队 ${q.queued} · 失败 ${q.parked.length}` : "";
    if (span.textContent !== text) span.textContent = text;
    span.dataset.bad = String(Boolean(q?.parked.length));
  }
}

// 目的地列表变了（destinations.js 的回调）：勾选框跟着重画
export function destsChanged() {
  if (draft) renderDestChecks();
}

// 在编辑页里「添加目的地」加好的，顺手勾上
export function destAdded(id) {
  if (!draft || byId("group-editor").hidden || byId("inbox-view").hidden) return;
  draft.destinations = [...draft.destinations, id];
  renderDestChecks();
  setDirty(true);
}

// backfill：新建组的「保存并提取历史」——存好不开始监控，到这个组的消息、打开提取历史（提取完再开始，then_run）
async function saveGroup(backfill = false) {
  if (!draft) return;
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
      // 路由换页时会关掉开着的对话框：等它换完再打开（hashchange 按登记顺序，路由在前）
      window.addEventListener("hashchange", () => openBackfill(gid, true), {once: true});
      location.hash = "#inbox/" + gid;
      render();
      return;
    }
    if (isNew) {
      // 新建的「保存并开始」：存好就开始监控，回到这个组的消息
      dirty = false;
      try {
        setLocal("monitor", await api("group-run", {id: r.group.id, running: true}));
        toast(destinations.length ? "已保存，开始监控了。" : "已保存，开始监控了。没选目的地，新消息只收进收件箱。");
      } catch (error) {
        toast(error.message, "error");
      }
      location.hash = "#inbox/" + r.group.id;
      render();
      return;
    }
    draft = null;
    fill();
    render();
    byId("g-save-state").textContent = "已保存";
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
    location.hash = "#inbox";
    return;
  }
  if (!window.confirm(`删除监控组「${draft.name}」？只在这个组里、没收藏的消息从收件箱拿掉；已经存下的 JSON 不会删。`)) return;
  try {
    setLocal("monitor", await api("group-delete", {id: draft.id}));
    dirty = false;
    location.hash = "#inbox";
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
  // 返回这个组的消息（新建的回「全部」）；改了没保存先问
  byId("g-back").addEventListener("click", () => {
    if (leaveOk()) location.hash = draft?.id ? "#inbox/" + draft.id : "#inbox";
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
