// 会话列表（选会话、会话页共用）和「选会话」对话框：O(1) Map 索引 + 200 行分块渐进渲染 + rAF 搜索合并
import {byId, el, toast, api, state, avatarNode} from "./core.js";

const CHUNK = 200;
let sessionsLoaded = false;
let loadingSessions = false;
const loadedHooks = [];
let byUsername = new Map();
let byDisplay = new Map();

function indexSessions(list) {
  byUsername = new Map();
  byDisplay = new Map();
  for (const s of list) {
    s._q = `${s.chat || ""} ${s.username || ""}`.toLowerCase();
    byUsername.set(s.username, s);
    if (s.chat && !byDisplay.has(s.chat)) byDisplay.set(s.chat, s);
  }
}

// 会话列表（重新）读完后要重绘的地方：会话页的选择列、监控组里的会话标签、监控的消息流（自己是谁跟着读到了），由用到的模块登记
export const onSessionsLoaded = (fn) => loadedHooks.push(fn);

// 就绪后第一次进来读一遍；已经读过（或正在读）就不动
export function ensureSessions() {
  if (!sessionsLoaded && !loadingSessions) loadSessions();
}

// 重新提取密钥后，下一次 ensureSessions 会再读（自己是谁也跟着重新认）
export function forgetSessions() {
  sessionsLoaded = false;
  state.me = {id: "", name: ""};
}

const text = (v) => (typeof v === "string" ? v : "");

// 会话列表和自己是谁（/api/me）一起读：认自己要拿读微信库的锁，不放进 2 秒一次的 /api/state。
// 认不出（读失败）就让 me 保持原样（一开始、重新提取密钥后都是空串：谁都不算自己发的）
async function loadSessions() {
  loadingSessions = true;
  byId("chat-refresh").disabled = true;
  try {
    const [list, me] = await Promise.allSettled([api("sessions"), api("me")]);
    if (me.status === "fulfilled") state.me = {id: text(me.value?.id), name: text(me.value?.name)};
    if (list.status === "rejected") throw list.reason;
    state.sessions = list.value.sessions;
  } catch (error) {
    // 读失败也算加载过，不自动重试刷屏；点「刷新列表」再来
    state.sessions = [];
    toast(error.message, "error");
  } finally {
    indexSessions(state.sessions);
    sessionsLoaded = true;
    loadingSessions = false;
    byId("chat-refresh").disabled = false;
    if (chatDialog.open) renderChatList();
    for (const fn of loadedHooks) fn();
  }
}

export const chatName = (username) => {
  if (byUsername.size !== state.sessions.length) indexSessions(state.sessions);
  const s = byUsername.get(username);
  return s ? s.chat || s.username : username;
};

export const sessionInfo = (chatOrUsername) => {
  if (byUsername.size !== state.sessions.length) indexSessions(state.sessions);
  return byUsername.get(chatOrUsername) || byDisplay.get(chatOrUsername) || null;
};

/* ---------- 选会话（对话框） ---------- */
const chatDialog = byId("chat-dialog");
let picked = new Set();
let pickDone = null;
let filteredChats = [];
let renderedCount = 0;
let chatRaf = 0;
let chatObserver = null;

// 打开选会话对话框：current 是已选的会话（username）；点「完成」时用选中的集合调 onDone，由调用方合并进自己的列表
export function openChatPicker(current, onDone) {
  picked = new Set(current);
  pickDone = onDone;
  byId("chat-search").value = "";
  document.querySelector("input[name=chat-filter][value=all]").checked = true;
  renderChatList();
  chatDialog.showModal();
}

function appendNextChatChunk() {
  const list = byId("chat-list");
  list.querySelector(".list-sentinel")?.remove();
  if (renderedCount >= filteredChats.length) return;
  const end = Math.min(filteredChats.length, renderedCount + CHUNK);
  const frag = document.createDocumentFragment();
  for (let i = renderedCount; i < end; i++) {
    frag.append(chatRow(filteredChats[i], i));
  }
  renderedCount = end;
  if (renderedCount < filteredChats.length) {
    const sentinel = el("li", "list-sentinel", `继续下滑加载其余 ${filteredChats.length - renderedCount} 个会话…`);
    frag.append(sentinel);
    list.append(frag);
    ensureChatObserver().observe(sentinel);
  } else {
    list.append(frag);
  }
}

function ensureChatObserver() {
  if (!chatObserver) {
    chatObserver = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) appendNextChatChunk();
    }, {root: byId("chat-list"), rootMargin: "240px"});
  }
  return chatObserver;
}

function renderChatList() {
  if (byUsername.size !== state.sessions.length) indexSessions(state.sessions);
  const term = byId("chat-search").value.trim().toLowerCase();
  const onlyPicked = document.querySelector("input[name=chat-filter]:checked").value === "picked";
  // 组里有、但不在会话列表里的（很久没动静）也要能看到并取消（O(1) Map 查重）
  const extras = [];
  for (const u of picked) {
    if (!byUsername.has(u)) extras.push({chat: "", username: u, missing: true, _q: u.toLowerCase()});
  }
  const all = extras.length ? state.sessions.concat(extras) : state.sessions;
  filteredChats = all.filter((s) => (!onlyPicked || picked.has(s.username))
    && (!term || (s._q ?? `${s.chat || ""} ${s.username || ""}`.toLowerCase()).includes(term)));

  chatObserver?.disconnect();
  const list = byId("chat-list");
  list.replaceChildren();
  list.scrollTop = 0;
  renderedCount = 0;
  appendNextChatChunk();

  byId("chat-picked").textContent = `已选 ${picked.size}`;
  const empty = byId("chat-empty");
  empty.hidden = filteredChats.length > 0;
  empty.textContent = !sessionsLoaded ? "正在读会话列表…" : !state.sessions.length ? "没有读到会话。点「刷新列表」再试一次。"
    : onlyPicked && !term ? "还没有选中会话。" : "没有匹配的会话。";
}

function chatRow(s, i) {
  const name = s.chat || s.username;
  const li = el("li", "session");
  const id = "chat-" + i;
  const box = el("input");
  box.type = "checkbox";
  box.id = id;
  box.checked = picked.has(s.username);
  box.addEventListener("change", () => {
    box.checked ? picked.add(s.username) : picked.delete(s.username);
    byId("chat-picked").textContent = `已选 ${picked.size}`;
  });
  const kind = s.username === "filehelper" ? "filehelper" : s.is_group ? "group" : "";
  const avatar = avatarNode(name, kind, {small: true, id: s.username});
  const main = el("label", "session-main");
  main.htmlFor = id;
  const top = el("span", "session-top");
  top.append(el("span", "session-name", name));
  if (s.is_group) top.append(el("span", "session-tag", "群"));
  if (s.unread > 0) top.append(el("span", "session-unread", String(s.unread)));
  main.append(top, el("span", "session-last", s.missing ? "不在最近的会话里" : s.last_message || ""));
  li.append(box, avatar, main, el("span", "session-time", s.time || ""));
  return li;
}

function scheduleChatRender() {
  if (chatRaf) return;
  chatRaf = requestAnimationFrame(() => {
    chatRaf = 0;
    renderChatList();
  });
}

export function init() {
  byId("chat-search").addEventListener("input", scheduleChatRender);
  for (const radio of document.querySelectorAll("input[name=chat-filter]")) radio.addEventListener("change", renderChatList);
  byId("chat-refresh").addEventListener("click", loadSessions);
  byId("chat-done").addEventListener("click", () => {
    pickDone(picked);
    chatDialog.close();
  });
}
