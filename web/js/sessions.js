// 会话列表（选会话、查询历史共用）和「选会话」对话框
import {byId, el, toast, api, state} from "./core.js";

let sessionsLoaded = false;
let loadingSessions = false;
const loadedHooks = [];
// 会话列表（重新）读完后要重绘的地方：查询历史的选择列、监控组里的会话标签，由用到的模块登记
export const onSessionsLoaded = (fn) => loadedHooks.push(fn);
// 就绪后第一次进来读一遍；已经读过（或正在读）就不动
export function ensureSessions() {
  if (!sessionsLoaded && !loadingSessions) loadSessions();
}
// 重新提取密钥后，下一次 ensureSessions 会再读
export function forgetSessions() {
  sessionsLoaded = false;
}

export async function loadSessions() {
  loadingSessions = true;
  byId("chat-refresh").disabled = true;
  try {
    state.sessions = (await api("sessions")).sessions;
  } catch (error) {
    // 读失败也算加载过，不自动重试刷屏；点「刷新列表」再来
    state.sessions = [];
    toast(error.message, "error");
  } finally {
    sessionsLoaded = true;
    loadingSessions = false;
    byId("chat-refresh").disabled = false;
    if (chatDialog.open) renderChatList();
    for (const fn of loadedHooks) fn();
  }
}
export const chatName = (username) => {
  const s = state.sessions.find((x) => x.username === username);
  return s ? s.chat || s.username : username;
};

/* ---------- 选会话 ---------- */
const chatDialog = byId("chat-dialog");
let picked = new Set();
let pickDone = null;

// 打开选会话对话框：current 是已选的会话（username）；点「完成」时用选中的集合调 onDone，由调用方合并进自己的列表
export function openChatPicker(current, onDone) {
  picked = new Set(current);
  pickDone = onDone;
  byId("chat-search").value = "";
  document.querySelector("input[name=chat-filter][value=all]").checked = true;
  renderChatList();
  chatDialog.showModal();
}

function renderChatList() {
  const term = byId("chat-search").value.trim().toLowerCase();
  const onlyPicked = document.querySelector("input[name=chat-filter]:checked").value === "picked";
  // 组里有、但不在会话列表里的（很久没动静）也要能看到并取消
  const all = state.sessions.concat([...picked].filter((u) => !state.sessions.some((s) => s.username === u))
    .map((u) => ({chat: "", username: u, missing: true})));
  const shown = all.filter((s) => (!onlyPicked || picked.has(s.username))
    && (!term || (s.chat + " " + s.username).toLowerCase().includes(term)));
  byId("chat-list").replaceChildren(...shown.map((s, i) => chatRow(s, i)));
  byId("chat-picked").textContent = `已选 ${picked.size}`;
  const empty = byId("chat-empty");
  empty.hidden = shown.length > 0;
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
  const main = el("label", "session-main");
  main.htmlFor = id;
  const top = el("span", "session-top");
  top.append(el("span", "session-name", name));
  if (s.is_group) top.append(el("span", "session-tag", "群"));
  if (s.unread > 0) top.append(el("span", "session-unread", s.unread + " 未读"));
  main.append(top, el("span", "session-last", s.missing ? "不在最近的会话里" : s.last_message || ""));
  li.append(box, main, el("span", "session-time", s.time || ""));
  return li;
}

export function init() {
  byId("chat-search").addEventListener("input", renderChatList);
  for (const radio of document.querySelectorAll("input[name=chat-filter]")) radio.addEventListener("change", renderChatList);
  byId("chat-refresh").addEventListener("click", loadSessions);
  byId("chat-done").addEventListener("click", () => {
    pickDone(picked);
    chatDialog.close();
  });
}
