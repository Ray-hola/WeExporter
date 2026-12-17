// 联系人（原来的查询历史）：左边选会话（200 行分块渐进加载 + rAF 搜索合并），右边微信 4.x 气泡画布（增量 DocumentFragment 前插）、搜关键词、导出。
// 记录的「看上下文」「在联系人里查看」走 #contacts?chat=…（&at=…，见 openContext）。链接化、媒体缩略图也给记录页用（linkify、mediaNode）
import {byId, el, svgEl, toast, api, state, setupFlags, centerIn, avatarNode, fileCardNode, webUrl} from "./core.js";
import {sessionInfo, chatName} from "./sessions.js";

const PAGE = 50;  // 与后端 PAGE_SIZE 一致
const PICKER_CHUNK = 200;
let historyChat = "";  // 空串 = 全部会话（只能配关键词）
// focusFromEnd：要高亮的那条是倒数第几条（从 0 起，-1 = 没有）；加载更早往前加，倒着数不变。
// seq：每次新查询加一，回来时不是最新的那次就不用（慢的旧查询不会盖掉「看上下文」刚发的）
const hist = {query: null, next: 0, items: [], title: "", search: false, hasMore: false, loading: false, focusFromEnd: -1, seq: 0};

let pickerRows = [];
let pickerRendered = 0;
let pickerRaf = 0;
let pickerObserver = null;

// 窄窗口里列表和历史只显示一个：list 只见左边的会话，detail 只见历史（顶栏左边「返回」回列表）；宽窗口两边都在，这个属性不起作用。
// moveFocus：焦点跟过去（列表藏起来了，焦点别留在看不见的地方）
const narrow = () => matchMedia("(max-width: 759px)").matches;
function setPane(pane, moveFocus = false) {
  byId("contacts-view").dataset.pane = pane;
  if (!moveFocus || !narrow()) return;
  (pane === "detail" ? byId("history-title") : byId("picker-list").querySelector("input:checked"))?.focus();
}

// 记录进来的：打开这个会话（chat 是会话 id 或会话名），有 at（Unix 秒）就以这一秒为止的那页、高亮那条，没有就看最新的。筛选条件清掉
export function openContext(chat, at) {
  setPane("detail");  // 先露出历史再查：定位到那条要量得出高度
  historyChat = chat;
  byId("history-form").reset();
  byId("picker-search").value = "";
  renderPicker();
  runHistory(false, at ? {at} : {});
}

function makePickRow(r) {
  const li = el("li");
  const label = el("label", "pick" + (r.chat ? "" : " pick-all"));
  const radio = el("input");
  radio.type = "radio";
  radio.name = "history-chat";
  radio.value = r.chat;
  radio.checked = r.chat === historyChat;
  radio.addEventListener("click", () => setPane("detail", true));  // 点已经选中的那行不触发 change，窄窗口也要进历史
  radio.addEventListener("change", () => {
    historyChat = r.chat;
    if (historyChat || byId("q-keyword").value.trim()) runHistory();
    else showHistoryHint("输入关键词，在全部会话里搜索。");
  });
  const kind = !r.chat ? "all" : r.username === "filehelper" ? "filehelper" : r.is_group ? "group" : "";
  const avatar = avatarNode(r.label, kind);
  const body = el("span", "wx-row-body");
  const top = el("span", "wx-row-top");
  top.append(el("span", "pick-name", r.label));
  if (r.time) top.append(el("span", "pick-time", r.time));
  body.append(top);
  const bottom = el("span", "wx-row-bottom");
  bottom.append(el("span", "pick-sub", r.sub || " "));
  // 未读数只在行尾（>99 写 99+），不在头像上重复；和记录的会话列表一样
  if (r.unread > 0) {
    const n = el("span", "wx-unread", r.unread > 99 ? "99+" : String(r.unread));
    n.setAttribute("aria-hidden", "true");
    bottom.append(n, el("span", "sr-only", `${r.unread} 条未读`));
  }
  body.append(bottom);
  label.append(radio, avatar, body);
  li.append(label);
  return li;
}

function appendNextPickerChunk() {
  const list = byId("picker-list");
  list.querySelector(".list-sentinel")?.remove();
  if (pickerRendered >= pickerRows.length) return;
  const end = Math.min(pickerRows.length, pickerRendered + PICKER_CHUNK);
  const frag = document.createDocumentFragment();
  for (let i = pickerRendered; i < end; i++) {
    frag.append(makePickRow(pickerRows[i]));
  }
  pickerRendered = end;
  if (pickerRendered < pickerRows.length) {
    const sentinel = el("li", "list-sentinel", `继续下滑加载其余 ${pickerRows.length - pickerRendered} 个会话…`);
    frag.append(sentinel);
    list.append(frag);
    ensurePickerObserver().observe(sentinel);
  } else {
    list.append(frag);
  }
}

function ensurePickerObserver() {
  if (!pickerObserver) {
    pickerObserver = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) appendNextPickerChunk();
    }, {root: byId("picker-list"), rootMargin: "260px"});
  }
  return pickerObserver;
}

export function renderPicker() {
  // 记录右键进来的是会话 id，左边的行用会话名（没有名字退到 id）：会话列表读完前认不出，读完重绘时再换
  if (historyChat) historyChat = chatName(historyChat);
  const term = byId("picker-search").value.trim().toLowerCase();
  const base = [{chat: "", label: "全部会话", sub: "用于跨会话关键词搜索", time: "", username: "", unread: 0, is_group: false}];
  for (const s of state.sessions) {
    if (s.missing) continue;
    const label = s.chat || s.username;
    const q = s._q ?? `${label} ${s.username || ""}`.toLowerCase();
    if (!term || q.includes(term) || label === historyChat) {
      base.push({
        chat: label,
        label,
        sub: s.last_message || "",
        time: s.time || "",
        username: s.username || "",
        unread: s.unread || 0,
        is_group: Boolean(s.is_group),
      });
    }
  }
  if (historyChat && !base.some((r) => r.chat === historyChat)) {
    base.splice(1, 0, {chat: historyChat, label: historyChat, sub: "当前选中的会话", time: "", username: historyChat, unread: 0, is_group: false});
  }
  pickerRows = base;
  pickerObserver?.disconnect();
  const list = byId("picker-list");
  list.replaceChildren();
  pickerRendered = 0;
  appendNextPickerChunk();
}

function schedulePickerRender() {
  if (pickerRaf) return;
  pickerRaf = requestAnimationFrame(() => {
    pickerRaf = 0;
    renderPicker();
  });
}

function historyQuery() {
  const form = byId("history-form");
  return {chat: historyChat, keyword: form.keyword.value.trim(), start: form.start.value, end: form.end.value, type: form.type.value};
}

function showHistoryHint(text) {
  settle(++hist.seq);  // 还在路上的查询作废
  hist.query = null;
  hist.items = [];
  byId("history-list").replaceChildren();
  byId("history-more").hidden = true;
  byId("history-title").textContent = "联系人";
  byId("history-count").textContent = "";
  byId("history-empty").textContent = text;
  byId("history-empty").hidden = false;
  syncExport();
}

// 新查询随时可以发（作废还在路上的）；「加载更早」在有查询在路上时不发
async function runHistory(more = false, extra = {}) {
  if (more && hist.loading) return;
  const query = more ? hist.query : {...historyQuery(), ...extra};
  if (!query.chat && !query.keyword) return showHistoryHint("先在左边选一个会话，或输入关键词搜全部会话。");
  if (query.start && query.end && query.start > query.end) return toast("开始日期不能晚于结束日期。", "error");
  const offset = more ? hist.next : 0;
  const seq = ++hist.seq;
  hist.loading = true;
  syncExport();
  byId("history-run").disabled = true;
  byId("history-more").disabled = true;
  if (!more) byId("history-count").textContent = "正在读取…";
  try {
    const r = await api("history", {...query, offset});
    if (seq !== hist.seq) return;
    const added = Array.isArray(r.messages) ? r.messages : [];
    Object.assign(hist, {
      query,
      title: r.title,
      search: r.search,
      hasMore: r.has_more,
      next: offset + added.length,
      items: more ? [...added, ...hist.items] : added,
      focusFromEnd: more ? hist.focusFromEnd : Number.isInteger(r.focus) ? added.length - 1 - r.focus : -1,
    });
    renderHistory(more, added);
  } catch (error) {
    if (seq !== hist.seq) return;
    if (!more) byId("history-count").textContent = "";
    toast(error.message, "error");
  } finally {
    settle(seq);
  }
}

// 最新的那次查询结束了（或作废了）：按钮恢复
function settle(seq) {
  if (seq !== hist.seq) return;
  hist.loading = false;
  byId("history-run").disabled = false;
  byId("history-more").disabled = false;
  syncExport();
}

function updateHistoryHeader() {
  const {query, items} = hist;
  byId("history-title").textContent = hist.search ? `「${query.keyword}」· ${query.chat || "全部会话"}` : hist.title;
  byId("history-count").textContent = `已显示 ${items.length} 条` + (hist.hasMore ? "" : items.length ? " · 已到最早" : "")
    + (hist.search && items.length ? " · 搜索结果每条最多 300 字" : "");
  byId("history-empty").hidden = items.length > 0;
  byId("history-empty").textContent = "没有符合条件的消息。";
  byId("history-more").hidden = !hist.hasMore;
}

const FILE_LINE_RE = /^\[文件\]\s*(.+?)(?:（(\d+(?:\.\d+)?\s*(?:B|KB|MB|GB))）)?\s*$/s;
const LINK_HEAD_RE = /^\[(链接|音乐|视频|卡片)\]\s*(.+)$/;
const MINI_LINE_RE = /^\[小程序\]\s*(.+?)(?:（([^（）]+)）)?\s*$/;
const CHANNELS_LINE_RE = /^\[(视频号|直播)\]\s*(.+)$/;
const SYS_LINE_RE = /^\[(?:系统|系统消息|撤回|拍一拍)\](?:\s*(.*))?$/s;

export function linkGlyphSvg() {
  const wrap = el("span", "card-glyph");
  wrap.setAttribute("aria-hidden", "true");
  const svg = svgEl("svg", {viewBox: "0 0 20 20", width: "18", height: "18"});
  svg.append(svgEl("path", {
    d: "M8.3 11.7a3.2 3.2 0 0 0 4.5 0l2.3-2.3a3.2 3.2 0 0 0-4.5-4.5L9.3 6.2m2.4 2.1a3.2 3.2 0 0 0-4.5 0l-2.3 2.3a3.2 3.2 0 0 0 4.5 4.5l1.3-1.3",
    fill: "none", stroke: "currentColor", "stroke-width": "1.6", "stroke-linecap": "round",
  }));
  wrap.append(svg);
  return wrap;
}

function buildParsedLinkCard(titleText, urlText, descText, sourceText, keyword) {
  const safeUrl = webUrl(urlText);
  const card = el(safeUrl ? "a" : "div", "card");
  if (safeUrl) Object.assign(card, {href: safeUrl, target: "_blank", rel: "noopener noreferrer"});
  const title = el("span", "card-title");
  title.append(...highlight(titleText, keyword));
  card.append(title);
  const mid = el("div", "card-mid");
  const desc = el("span", "card-desc");
  desc.append(...highlight(descText || safeUrl || sourceText || "微信卡片", keyword));
  mid.append(desc, linkGlyphSvg());
  card.append(mid);
  if (sourceText) card.append(el("span", "card-source", sourceText));
  return card;
}

function buildHistoryMessageNodes(rawText, mediaMatch, keyword) {
  const kind = mediaMatch?.[1] || "";
  const token = mediaMatch?.[2] || "";

  // 1. 微信文件卡片：[文件] 文件名.pdf（346.1 KB）
  const fileMatch = FILE_LINE_RE.exec(rawText);
  if (fileMatch || kind === "file") {
    const fileName = fileMatch ? fileMatch[1].trim() : (rawText.replace(/^\[文件\]\s*/, "").trim() || "微信文件");
    const sizeText = fileMatch?.[2] ? fileMatch[2].replace(/\s*KB$/i, "K").replace(/\s*MB$/i, "M").replace(/\s*GB$/i, "G") : "";
    const href = kind === "file" && token ? mediaSrc("file", token) : "";
    const wrap = el("div", "wx-bubble bare");
    wrap.append(fileCardNode({name: fileName, sizeText, href}));
    const out = [wrap];
    if (kind === "absent") {
      const note = mediaNode("absent", token);
      if (note) out.push(note);
    }
    return out;
  }

  // 2. 链接 / 音乐 / 视频 / 卡片
  const lines = rawText.split("\n");
  const linkHead = LINK_HEAD_RE.exec(lines[0] || "");
  if (linkHead) {
    let headRest = linkHead[2].trim();
    let source = linkHead[1] === "链接" ? "网页链接" : linkHead[1];
    const srcMatch = /^(.*)（([^（）]+)）$/.exec(headRest);
    if (srcMatch && srcMatch[1].trim()) {
      headRest = srcMatch[1].trim();
      source = srcMatch[2].trim();
    }
    const secondIsUrl = /^https?:\/\//i.test((lines[1] || "").trim());
    const urlLine = secondIsUrl ? lines[1].trim() : "";
    const descLine = lines.slice(secondIsUrl ? 2 : 1).join("\n").trim();
    const wrap = el("div", "wx-bubble bare");
    wrap.append(buildParsedLinkCard(headRest, urlLine, descLine, source, keyword));
    return [wrap];
  }

  // 3. 小程序卡片
  const miniMatch = MINI_LINE_RE.exec(rawText);
  if (miniMatch) {
    const wrap = el("div", "wx-bubble bare");
    wrap.append(buildParsedLinkCard(miniMatch[1].trim(), "", "微信小程序", miniMatch[2]?.trim() || "小程序", keyword));
    return [wrap];
  }

  // 4. 视频号 / 直播卡片
  const chMatch = CHANNELS_LINE_RE.exec(lines[0] || "");
  if (chMatch) {
    const card = el("div", "card channels-card");
    const grid = el("div", "card-body-grid");
    if (kind === "finder" && token) {
      const cover = mediaThumb("finder", token);
      if (cover) grid.append(cover);
    }
    const textCol = el("div", "card-text");
    const parts = chMatch[2].split("：");
    const author = parts.length > 1 ? parts[0] : chMatch[1];
    const desc = parts.length > 1 ? parts.slice(1).join("：") : chMatch[2];
    const tNode = el("span", "card-title");
    tNode.append(...highlight(author, keyword));
    const dNode = el("span", "card-desc");
    dNode.append(...highlight(desc, keyword));
    textCol.append(tNode, dNode);
    grid.append(textCol);
    card.append(grid, el("span", "card-source", chMatch[1] === "直播" ? "视频号直播" : "视频号"));
    const wrap = el("div", "wx-bubble bare");
    wrap.append(card);
    return [wrap];
  }

  // 5. 引用回复（正文 + \n  ↳ 回复 某人: ...）
  const quoteIdx = rawText.indexOf("\n  ↳ ");
  if (quoteIdx >= 0) {
    const replyText = rawText.slice(0, quoteIdx);
    const quoteText = rawText.slice(quoteIdx + 5).trim();
    const bubble = el("div", "wx-bubble");
    const body = el("p", "body");
    body.append(...linkify(replyText, keyword));
    bubble.append(body);
    const quote = el("div", "wx-quote");
    quote.append(...highlight(quoteText, keyword));
    return [bubble, quote];
  }

  // 6. 纯表情包 / 纯图片 / 纯视频（无底框直出；若缩略图加载失败则回退气泡文字）
  const pureMedia = (kind === "sticker" && rawText.trim() === "[表情]")
    || (kind === "img" && /^\[图片\]/.test(rawText.trim()))
    || (kind === "video" && /^\[视频\]/.test(rawText.trim()));
  if (pureMedia) {
    const fallbackBubble = el("div", "wx-bubble");
    const fallbackBody = el("p", "body");
    fallbackBody.append(...linkify(rawText, keyword));
    fallbackBubble.append(fallbackBody);
    fallbackBubble.hidden = true;
    const mNode = kind === "sticker"
      ? stickerImage(token, fallbackBubble, true)
      : mediaThumb(kind, token, () => { fallbackBubble.hidden = false; });
    const bare = el("div", "wx-bubble bare");
    bare.append(mNode);
    return [bare, fallbackBubble];
  }

  // 7. 常规文字气泡（可能附带语音条、缺媒体提示等）
  const bubble = el("div", "wx-bubble");
  const body = el("p", "body");
  body.append(...linkify(rawText, keyword));
  bubble.append(body);
  if (kind) {
    const extra = mediaNode(kind, token, body);
    if (extra) bubble.append(extra);
  }
  return [bubble];
}

function historyRowNode(m, query, isSearch, isFocused) {
  const media = MEDIA_RE.exec(m.text || "");
  const cleanText = media ? m.text.slice(0, media.index) : (m.text || "");
  const keyword = isSearch ? query.keyword : "";

  // 系统消息 / 撤回消息：居中灰字提示
  if ((!m.sender || m.sender === "系统") && SYS_LINE_RE.test(cleanText)) {
    const li = el("li", "wx-sys-msg" + (isFocused ? " focus" : ""));
    const timePart = (m.time || "").slice(11, 16);
    li.append(...highlight((timePart ? `${timePart}  ` : "") + cleanText, keyword));
    return li;
  }

  const sInfo = query.chat ? sessionInfo(query.chat) : null;
  const isFileHelper = query.chat === "文件传输助手" || sInfo?.username === "filehelper";
  const isOut = m.sender === "我" || (!m.sender && isFileHelper);

  const li = el("li", "wx-msg" + (isFocused ? " focus" : ""));
  li.dataset.side = isOut ? "out" : "in";

  const senderLabel = isOut ? "我" : (m.sender || m.chat || query.chat || "微");
  const avatar = avatarNode(senderLabel, isOut ? "self" : (isFileHelper && !m.sender ? "filehelper" : ""), {small: true});

  const col = el("div", "wx-msg-col");
  const meta = el("div", "msg-meta");
  const showSender = !isOut && m.sender && m.sender !== query.chat;
  if (showSender) meta.append(el("b", "", m.sender));
  if (isSearch && !query.chat && m.chat) meta.append(el("span", "chat-tag", m.chat));
  const timeStr = (m.time || "").slice(11, 16) || (m.time || "").slice(11) || m.time || "";
  if (timeStr) meta.append(el("time", "", timeStr));
  if (meta.childNodes.length) col.append(meta);

  const parts = el("div", "wx-parts");
  parts.append(...buildHistoryMessageNodes(cleanText, media, keyword));
  col.append(parts);

  li.append(avatar, col);
  return li;
}

function buildHistoryFragment(slice, focusIndex = -1) {
  const frag = document.createDocumentFragment();
  let focusRow = null;
  let day = "";
  let lastDay = "";
  for (let i = 0; i < slice.length; i++) {
    const m = slice[i];
    const date = (m.time || "").slice(0, 10);
    if (date && date !== day) {
      day = date;
      lastDay = date;
      const dayLi = el("li", "day", date);
      dayLi.dataset.day = date;
      frag.append(dayLi);
    }
    const li = historyRowNode(m, hist.query, hist.search, i === focusIndex);
    if (i === focusIndex) focusRow = li;
    frag.append(li);
  }
  return {frag, focusRow, lastDay};
}

function renderHistory(keepScroll, added = []) {
  const box = byId("results-scroll");
  const list = byId("history-list");
  const before = box.scrollHeight - box.scrollTop;
  updateHistoryHeader();

  // P7 增量前插：「加载更早」只把新拿到的 added 放进 DocumentFragment prepend 到顶部，不动已有 DOM 节点
  if (keepScroll && list.childElementCount > 0) {
    if (added.length > 0) {
      const firstEl = list.firstElementChild;
      const {frag, lastDay} = buildHistoryFragment(added, -1);
      if (lastDay && firstEl?.classList.contains("day") && firstEl.dataset.day === lastDay) {
        firstEl.remove();
      }
      list.prepend(frag);
    }
    box.scrollTop = box.scrollHeight - before;
    return;
  }

  const focus = hist.focusFromEnd >= 0 ? hist.items.length - 1 - hist.focusFromEnd : -1;
  const {frag, focusRow} = buildHistoryFragment(hist.items, focus);
  list.replaceChildren(frag);
  box.scrollTop = box.scrollHeight;
  if (focusRow) centerIn(box, focusRow);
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

export function mediaNode(kind, token, body) {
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
function stickerImage(token, body, alwaysShowOnErr = false) {
  const img = el("img", "sticker");
  img.alt = "[表情]";
  img.loading = "lazy";
  img.decoding = "async";
  img.addEventListener("load", () => { if (body && body.textContent.trim() === "[表情]") body.hidden = true; });
  img.addEventListener("error", () => {
    img.remove();
    if (body && (alwaysShowOnErr || body.textContent)) body.hidden = false;
  });
  img.src = mediaSrc("sticker", token);
  return img;
}

function mediaThumb(kind, path, onError = null) {
  const src = (v) => mediaSrc(kind, path, v);
  const button = el("button", "media-thumb");
  button.type = "button";
  button.dataset.kind = kind;
  button.setAttribute("aria-label", kind === "video" ? "播放视频" : kind === "finder" ? "查看视频号封面" : "查看大图");
  const img = el("img");
  img.alt = "";
  img.loading = "lazy";
  img.decoding = "async";
  img.addEventListener("error", () => {
    button.remove();
    if (onError) onError();
  });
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
export function linkify(text, keyword) {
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
  for (const id of ["export-md", "export-json"]) byId(id).disabled = hist.loading || !hist.query;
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
    // JSON 连同媒体文件打成 zip，后端直接存进「下载」，不经过页面
    if (format !== "json") download(r.content, r.filename, "text/markdown");
    toast(`已导出 ${r.count} 条` + (r.truncated ? "（已达上限，更早的没导出）" : "")
      + (r.saved ? `，存到「下载」：${r.filename}` : `：${r.filename}`));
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

export function init() {
  byId("picker-search").addEventListener("input", schedulePickerRender);
  byId("media-dialog").addEventListener("close", () => byId("media-stage").replaceChildren());
  byId("history-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runHistory();
  });
  byId("history-more").addEventListener("click", () => runHistory(true));
  byId("contacts-back").addEventListener("click", () => setPane("list", true));
  byId("export-md").addEventListener("click", () => exportHistory("md"));
  byId("export-json").addEventListener("click", () => exportHistory("json"));
  byId("export-links").addEventListener("click", exportLinks);
}
