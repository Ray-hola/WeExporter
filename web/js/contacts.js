// 联系人（微信「通讯录」，地址 #contacts、#contacts/<微信号>）：左边目录，右边名片。
// 目录读 /api/contacts（后端已按段、字母、全拼排好）：上面「群聊」「公众号」「企业微信」三段（点段头展开、收起，默认收起，记在这台机器的 localStorage），
// 下面好友按字母分组（小标题吸顶）；搜索框有字时不分段，人和群混在一起按名字排。整个目录平铺成一列，200 项一块往下画（同会话列表），头像滚到了才取；
// 重画按 key 对账（keyed.js）：没变的行原地留着，键盘焦点跟着。
// 名片读 /api/contact?id=…（人的签名、群的成员墙、公众号的简介）；监控状态拿 state 里各组的 chats 比对，不问后端。
// 「加到监控组…」的小菜单（openAddToGroup）会话页的右键也用；会话页「查看名片」只给目录里有的人（isContact）
import {byId, el, toast, api, groups, avatarNode} from "./core.js";
import {openMenu, closeMenu, menuTrigger} from "./menu.js";
import {keyedRows} from "./keyed.js";
import {onSessionsLoaded} from "./sessions.js";

const CHUNK = 200;
const SECTIONS = [["group", "群聊"], ["official", "公众号"], ["openim", "企业微信"]];
const OPEN_KEY = "wx-contacts-open";
const enc = encodeURIComponent;
const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};
const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

let contacts = [];         // 目录（/api/contacts 的 contacts），每项多两个字段：_q 搜索用的字串、_key 搜索结果排序用的名字（全拼，没有用名字）
let index = new Map();     // 微信号 → 目录里的一项
let loading = null;        // 正在读、或读完了的那次（Promise，读完是 true / false）
let stale = false;         // 上次没读到（出错、库还读不到是空的），或会话列表重读过：下次要用时再读
let drawn = null;          // 左栏现在画的是哪一份目录（换了才重画）
let open = readOpen();     // 三段各自展开没有
let term = "";             // 搜索框里的字（小写）
let items = [];            // 左栏平铺的一列：段头 {type: "section"}、字母小标题 {type: "letter"}、联系人 {type: "row", c}
let shown = CHUNK;         // 画到第几项：滚到「继续下滑」加一块，换了搜索词回到一块
let observer = null;
let searchRaf = 0;
let sel = "";              // 地址里的微信号（空 = 没选）
let detail = null;         // 选中的人的名片（/api/contact 的结果；读失败是 {error}）
let cardSeq = 0;           // 后发的名片请求说了算

// 三段展开没有：存成 {"group": bool, "official": bool, "openim": bool}；读不到（没存过、坏的、浏览器不让读）当全收起
function readOpen() {
  try {
    const v = JSON.parse(localStorage.getItem(OPEN_KEY) ?? "null");
    return {group: v?.group === true, official: v?.official === true, openim: v?.openim === true};
  } catch {
    return {group: false, official: false, openim: false};
  }
}
function saveOpen() {
  try {
    localStorage.setItem(OPEN_KEY, JSON.stringify(open));
  } catch {
    // 存不进去（隐私模式、浏览器不让存）：这次照样展开，下次打开当收起
  }
}

/* ---------- 目录 ---------- */
// 读目录（读过就用读过的那份）；上次没读到、或会话列表重读过（见 init）才重读。会话页右键要知道谁在目录里，也调这里
export function loadContacts() {
  if (loading && !stale) return loading;
  stale = false;
  loading = api("contacts").then((r) => {
    setContacts(Array.isArray(r.contacts) ? r.contacts : []);
    stale = !contacts.length;  // 库还读不到（没有密钥、微信没装）：下次再读
    return true;
  }, (error) => {
    stale = true;
    toast(error.message, "error");
    return false;
  });
  return loading;
}

function setContacts(list) {
  for (const c of list) {
    // 微信号认名片上写的那个：有自定义的用它，没有用内部 id（wxid_…、…@chatroom）
    c._q = [c.name, c.remark, c.nick, c.alias || c.id, c.pinyin, c.abbr].join("\n").toLowerCase();
    c._key = (c.pinyin || c.name || "").toLowerCase();
  }
  contacts = list;
  index = new Map(list.map((c) => [c.id, c]));
}

// 这个微信号在不在目录里（好友、群、公众号、企业微信）：陌生人、文件传输助手、系统号不在，会话页右键就没有「查看名片」
export const isContact = (id) => index.has(id);
// 目录里的名字（没读过目录、不在目录里是空串）：组设置里不在会话列表里的会话标签用它
export const contactName = (id) => index.get(id)?.name ?? "";

/* ---------- 左栏：段头、字母小标题、联系人行平铺成一列，200 项一块往下画 ---------- */
function buildItems() {
  if (!contacts.length) return [];
  // 搜索：备注、昵称、微信号（没有自定义的是内部 id）、全拼、首字母都认（都转小写），不分段，按名字（全拼）排
  if (term) {
    return contacts.filter((c) => c._q.includes(term)).sort((a, b) => cmp(a._key, b._key) || cmp(a.name, b.name)).map((c) => ({type: "row", c}));
  }
  const out = [];
  for (const [kind, name] of SECTIONS) {
    const list = contacts.filter((c) => c.kind === kind);
    if (kind === "openim" && !list.length) continue;  // 一个企业微信联系人都没有：不出这一段
    out.push({type: "section", kind, name, count: list.length});
    if (open[kind]) out.push(...list.map((c) => ({type: "row", c})));
  }
  // 好友：目录里已经按字母（# 在最后）、全拼排好，换一个字母先出一个小标题
  let letter = null;
  for (const c of contacts) {
    if (c.kind !== "friend") continue;
    if (c.initial !== letter) out.push({type: "letter", letter: (letter = c.initial)});
    out.push({type: "row", c});
  }
  return out;
}

// 每一项的 key：段头按段、小标题按字母、联系人按微信号，「继续下滑」是它自己
const itemKey = (item) => (item.type === "row" ? "r:" + item.c.id : item.type === "section" ? "s:" + item.kind
  : item.type === "letter" ? "l:" + item.letter : "more");

// 造一项：段头的按钮、联系人的链接留着（焦点在它们上面），会变的（展开没有、人数、名字、头像、选中）在 fillItem 里填
function itemNode(item) {
  let li;
  if (item.type === "section") {
    const button = el("button", "ct-section-btn");
    button.type = "button";
    button.dataset.section = item.kind;
    button.append(el("span", "ct-section-name", item.name), el("span", "ct-count"));
    li = el("li", "ct-section");
    li.append(button);
  } else if (item.type === "letter") {
    li = el("li", "ct-letter", item.letter);
    li.dataset.letter = item.letter;
  } else if (item.type === "more") {
    li = el("li", "list-sentinel");
  } else {
    const a = el("a", "row-button ct-row");
    a.href = "#contacts/" + enc(item.c.id);
    a.dataset.id = item.c.id;
    li = el("li");
    li.append(a);
  }
  fillItem(li, item);
  return li;
}

// 填（或就地改）一项；联系人的名字、头像变了才换
const filled = new WeakMap();
function fillItem(li, item) {
  if (item.type === "section") {
    const button = li.firstElementChild;
    button.setAttribute("aria-expanded", String(open[item.kind]));
    const count = button.lastElementChild;
    if (count.textContent !== String(item.count)) count.textContent = String(item.count);
  } else if (item.type === "more") {
    const text = `继续下滑加载其余 ${item.left} 个联系人…`;
    if (li.textContent !== text) li.textContent = text;
  } else if (item.type === "row") {
    const {c} = item;
    const a = li.firstElementChild;
    a.setAttribute("aria-current", c.id === sel ? "true" : "false");
    const sig = `${c.kind}\n${c.name}`;
    if (filled.get(li) === sig) return;
    filled.set(li, sig);
    a.dataset.kind = c.kind;
    a.replaceChildren(avatarNode(c.name, "", {id: c.id}), el("span", "row-name", c.name));
  }
}

// 画前 shown 项（多的在「继续下滑」后面，滚到它再加一块）
function draw() {
  const list = byId("contact-list");
  const n = Math.min(items.length, shown);
  const rows = items.slice(0, n);
  if (n < items.length) rows.push({type: "more", left: items.slice(n).filter((x) => x.type === "row").length});
  observer?.disconnect();
  keyedRows(list, rows, itemKey, itemNode, fillItem);
  const sentinel = list.querySelector(".list-sentinel");
  if (sentinel) ensureObserver().observe(sentinel);
}

function appendChunk() {
  if (shown >= items.length) return;
  shown += CHUNK;
  draw();
}

function ensureObserver() {
  observer ??= new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting)) appendChunk();
  }, {root: byId("contact-list"), rootMargin: "260px"});
  return observer;
}

// 重画左栏。keepScroll：展开、收起一段时留在原处——点的段头上面的项没变，画回原来画到的那么多（段头可能在第一块后面，
// 展开了「群聊」之后的「公众号」），没变的行原地留着，滚动位置不动；搜索换了字（或目录头一次到）从第一块重来、回到顶上
function renderList(keepScroll = false) {
  const list = byId("contact-list");
  const top = list.scrollTop;
  drawn = contacts;
  items = buildItems();
  if (!keepScroll) shown = CHUNK;
  draw();
  list.scrollTop = keepScroll ? top : 0;
  setHint(!contacts.length ? "没有读到联系人" : term && !items.length ? "没有匹配的联系人" : "");
}

// 列表下面那句提示（空串收起）：目录头一次读回来之前「正在读取…」，之后是空目录、搜不到
function setHint(text) {
  const box = byId("contact-hint");
  box.hidden = !text;
  if (box.textContent !== text) box.textContent = text;
}

// 点段头：展开、收起这一段，记下来；焦点留在（重画出来的）段头上
function toggleSection(kind) {
  open = {...open, [kind]: !open[kind]};
  saveOpen();
  renderList(true);
  byId("contact-list").querySelector(`[data-section="${kind}"]`)?.focus();
}

const rowOf = (id) => (id ? byId("contact-list").querySelector(`a.ct-row[data-id="${CSS.escape(id)}"]`) : null);

// 选中的那一行（绿底）跟着地址
function syncCurrent() {
  for (const a of byId("contact-list").querySelectorAll('a.ct-row[aria-current="true"]')) if (a.dataset.id !== sel) a.setAttribute("aria-current", "false");
  rowOf(sel)?.setAttribute("aria-current", "true");
}

/* ---------- 窄窗口：列表和名片只显示一个（#contacts-view 的 data-pane="list|card"），名片顶栏左边「返回」 ---------- */
const narrow = () => matchMedia("(max-width: 759px)").matches;
function setPane(pane, moveFocus = false, back = sel) {
  byId("contacts-view").dataset.pane = pane;
  if (!moveFocus || !narrow()) return;
  if (pane === "card") (byId("contact-name") ?? byId("contacts-back")).focus();
  else rowOf(back)?.focus();
}

/* ---------- 路由（app.js 调） ---------- */
// rest 是 #contacts/ 后面那段（URI 编码的微信号），空 = 没选。moveFocus：从别处点进来的（不是刚打开页面），窄窗口里焦点跟过去
export function routeContacts(rest, moveFocus = false) {
  closeMenu();
  const was = sel;
  sel = decode(rest);
  syncCurrent();
  openCard();
  setPane(sel ? "card" : "list", moveFocus, was);
  if (!drawn) setHint("正在读取…");  // 目录头一次还没画出来：列表别空白着
  loadContacts().then(() => {
    if (byId("contacts-view").hidden) return;
    if (drawn !== contacts) renderList();
    drawCard();  // 目录到了：名片先拿目录里的那一项画出来
  });
}

/* ---------- 名片 ---------- */
// 先拿目录里的那一项画（名字、头像、微信号马上就有），/api/contact 回来再补签名、群的人数和成员墙
function openCard() {
  detail = null;
  const seq = ++cardSeq;
  const id = sel;
  drawCard();
  if (!id) return;
  api("contact?id=" + enc(id)).then((r) => {
    if (seq !== cardSeq) return;
    detail = r;
    drawCard();
  }, (error) => {
    if (seq !== cardSeq) return;
    detail = {error: error.message};
    if (index.has(id)) toast(error.message, "error");  // 名片照目录里有的画着，只说一声
    drawCard();
  });
}

function drawCard() {
  const box = byId("contact-card"), empty = byId("contact-empty");
  const base = index.get(sel), got = detail && !detail.error ? detail : null;
  if (!sel || (!base && !got)) {
    // 没选；或者还在读（先空着）；或者不在目录里（陌生人、系统号：「没有这个联系人」）、读失败了（写原因）
    box.hidden = true;
    box.replaceChildren();
    box.dataset.key = "";
    delete box.dataset.id;
    const text = !sel ? "在左边选一个联系人" : detail?.error ?? "";
    empty.hidden = false;
    if (empty.textContent !== text) empty.textContent = text;
    return;
  }
  const c = {...base, ...got};
  empty.hidden = true;
  box.hidden = false;
  // 内容没变不重画（目录、名片先后到，轮询也会来）：焦点、打开着的菜单都不动
  const key = JSON.stringify(c);
  if (box.dataset.key !== key) {
    const focused = box.contains(document.activeElement) ? document.activeElement.id : "";
    if (box.contains(menuTrigger())) closeMenu();
    box.dataset.key = key;
    box.dataset.id = c.id;
    box.replaceChildren(...cardNodes(c));
    if (focused) byId(focused)?.focus();
  }
  syncMonitor();
}

// 人（好友、企业微信）：昵称（和备注不同才写）、微信号（有自定义的用它，没有用内部 id）、个性签名；公众号：微信号、简介；群没有这几行
function facts(c) {
  const sig = typeof c.signature === "string" ? c.signature.trim() : "";
  if (c.kind === "group") return [];
  if (c.kind === "official") return [["微信号", c.alias || c.id], ...(sig ? [["简介", sig]] : [])];
  return [...(c.nick && c.nick !== c.name ? [["昵称", c.nick]] : []), ["微信号", c.alias || c.id], ...(sig ? [["个性签名", sig]] : [])];
}

function cardNodes(c) {
  const head = el("div", "ct-head");
  const face = el("span", "ct-face");
  face.append(avatarNode(c.name, "", {id: c.id}));
  const titles = el("div", "ct-titles");
  const name = el("h2", "ct-name", c.name);
  name.id = "contact-name";
  name.tabIndex = -1;
  titles.append(name);
  if (c.kind === "group" && Number.isInteger(c.count)) titles.append(el("p", "ct-sub", `${c.count} 人`));
  head.append(face, titles);
  const out = [head];

  const rows = facts(c);
  if (rows.length) {
    const dl = el("dl", "ct-facts");
    for (const [label, value] of rows) {
      const row = el("div");
      row.append(el("dt", "", label), el("dd", "", value));  // 签名可以有好几行：照原样换行（style.css 的 pre-wrap）
      dl.append(row);
    }
    out.push(dl);
  }
  out.push(el("div", "ct-monitor-box"));  // 监控状态：syncMonitor 填，跟着轮询变

  // 群的成员墙：每人一个头像加名字（备注优先，没有用昵称），一行 5 个，最多 40 个，多的写「还有 N 人」
  if (c.kind === "group" && Array.isArray(c.members) && c.members.length) {
    const wall = el("ul", "ct-members");
    wall.setAttribute("aria-label", "群成员");
    for (const m of c.members) {
      const li = el("li", "ct-member");
      li.title = m.name;
      li.append(avatarNode(m.name, "", {id: m.id}), el("span", "ct-member-name", m.name));
      wall.append(li);
    }
    out.push(wall);
    const rest = (Number(c.count) || 0) - c.members.length;
    if (rest > 0) out.push(el("p", "ct-more", `还有 ${rest} 人`));
  }

  const actions = el("div", "ct-actions");
  const chat = el("a", "btn primary", "看聊天记录");
  chat.id = "contact-chat";
  chat.href = "#chats?chat=" + enc(c.id);
  const add = el("button", "btn", "加到监控组…");
  add.id = "contact-add";
  add.type = "button";
  add.setAttribute("aria-haspopup", "menu");
  add.setAttribute("aria-expanded", "false");
  actions.append(chat, add);
  out.push(actions);
  return out;
}

// 监控状态：这个微信号在哪些组的会话里，「监控中 · 组名、组名」一行，暂停了的组另起一行「已暂停 · 组名」，组名链到这个组；不在任何组里不写
function syncMonitor() {
  const box = byId("contact-card").querySelector(".ct-monitor-box");
  if (!box) return;
  const mine = groups().filter((g) => g.chats?.includes(sel));
  const lines = [["running", "监控中", mine.filter((g) => g.running)], ["paused", "已暂停", mine.filter((g) => !g.running)]].filter(([, , gs]) => gs.length);
  const sig = JSON.stringify(lines.map(([mode, , gs]) => [mode, gs.map((g) => [g.id, g.name])]));
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.replaceChildren(...lines.map(([mode, label, gs]) => {
    const p = el("p", "ct-monitor");
    p.dataset.mode = mode;
    p.append(`${label} · `);
    gs.forEach((g, i) => {
      const a = el("a", "", g.name);
      a.href = "#monitor/" + enc(g.id);
      p.append(...(i ? ["、"] : []), a);
    });
    return p;
  }));
}

// 每次轮询后（app.js 登记）：名片上的监控状态跟着组变（别处暂停了、加了会话、改了组名）
export function renderContacts() {
  if (byId("contacts-view").hidden) return;
  syncMonitor();
}

/* ---------- 「加到监控组…」：名片上的按钮、会话页右键会话行 ---------- */
// 小菜单列出各组，已经有这个会话的打勾、点不了；最后「新建监控组…」。选了组去 #monitor/<组 id>/settings?add=<会话>，
// 新建去 #monitor/new?add=<会话>：组设置接住 add（加进会话列表、没保存），app.js 马上把地址里的 add 去掉。改着别的组没保存时，路由先问一句。
// trigger：名片上的按钮（再点一次收起）；会话页右键来的是那一行（菜单关掉后焦点回去）
export function openAddToGroup(username, x, y, trigger = null) {
  const go = (hash) => () => { location.hash = hash; };
  const add = "?add=" + enc(username);
  const items = groups().map((g) => {
    const has = Boolean(g.chats?.includes(username));
    return {text: g.name, role: "menuitemcheckbox", checked: has, disabled: has, run: go(`#monitor/${enc(g.id)}/settings${add}`)};
  });
  if (items.length) items.push("-");
  items.push({text: "新建监控组…", run: go("#monitor/new" + add)});
  const button = trigger?.getAttribute("aria-haspopup") === "menu" ? trigger : null;
  openMenu(items, x, y, {trigger: button, from: trigger, label: "加到监控组", above: button ? button.getBoundingClientRect().top : null});
}

function onAddClick(button) {
  if (menuTrigger() === button) return closeMenu(true);
  const r = button.getBoundingClientRect();
  openAddToGroup(sel, r.left, r.bottom + 4, button);
}

export function init() {
  byId("contact-search").addEventListener("input", (event) => {
    const val = event.target.value.trim().toLowerCase();
    if (searchRaf) cancelAnimationFrame(searchRaf);
    searchRaf = requestAnimationFrame(() => {
      searchRaf = 0;
      term = val;
      if (drawn) renderList();
    });
  });
  // 段头展开、收起；点一行：窄窗口里进名片（又点了现在这一行，地址不变没有 hashchange，这里直接换）
  byId("contact-list").addEventListener("click", (event) => {
    const section = event.target.closest("[data-section]");
    if (section) return toggleSection(section.dataset.section);
    const row = event.target.closest("a.ct-row");
    if (!row || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (row.getAttribute("href") === location.hash) setPane("card", true);
  });
  byId("contacts-back").addEventListener("click", () => setPane("list", true));
  byId("contact-card").addEventListener("click", (event) => {
    const button = event.target.closest("#contact-add");
    if (button) onAddClick(button);
  });
  // 会话列表重读了（「刷新列表」、重新提取密钥之后）：目录也可能变了（加了好友、换了备注、密钥换了库），下次要用时重读；
  // 正开着联系人页就当场重读，就地改（没变的行原地留着，滚动位置、焦点都不动）
  onSessionsLoaded(() => {
    stale = true;
    if (byId("contacts-view").hidden) return;
    loadContacts().then(() => {
      if (byId("contacts-view").hidden || drawn === contacts) return;
      renderList(true);
      drawCard();
    });
  });
}
