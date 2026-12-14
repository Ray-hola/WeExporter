// 查询历史：左边选会话，右边查消息、搜关键词、导出。收件箱的「看上下文」走 #history?chat=…&at=…（见 openContext）。
// 链接化、媒体缩略图也给收件箱用（linkify、mediaNode）
import {byId, el, toast, api, state, setupFlags, centerIn} from "./core.js";

const PAGE = 50;  // 与后端 PAGE_SIZE 一致
let historyChat = "";  // 空串 = 全部会话（只能配关键词）
// focusFromEnd：要高亮的那条是倒数第几条（从 0 起，-1 = 没有）；加载更早往前加，倒着数不变。
// seq：每次新查询加一，回来时不是最新的那次就不用（慢的旧查询不会盖掉「看上下文」刚发的）
const hist = {query: null, next: 0, items: [], title: "", search: false, hasMore: false, loading: false, focusFromEnd: -1, seq: 0};

export function openHistory(chat) {
  historyChat = chat;
  renderPicker();
  location.hash = "#history";
  runHistory();
}

// 收件箱的「看上下文」：打开这个会话、以 at（Unix 秒）这一秒为止的那页，高亮那条。筛选条件清掉
export function openContext(chat, at) {
  historyChat = chat;
  byId("history-form").reset();
  byId("picker-search").value = "";
  renderPicker();
  runHistory(false, at ? {at} : {});
}

export function renderPicker() {
  const term = byId("picker-search").value.trim().toLowerCase();
  const rows = [{chat: "", label: "全部会话", sub: "只用于关键词搜索"}]
    .concat(state.sessions.filter((s) => !s.missing).map((s) => ({chat: s.chat || s.username, label: s.chat || s.username,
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
  byId("history-title").textContent = "查询历史";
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
    Object.assign(hist, {query, title: r.title, search: r.search, hasMore: r.has_more, next: offset + r.messages.length,
      items: more ? [...r.messages, ...hist.items] : r.messages,
      focusFromEnd: more ? hist.focusFromEnd : Number.isInteger(r.focus) ? r.messages.length - 1 - r.focus : -1});
    renderHistory(more);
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
  const focus = hist.focusFromEnd >= 0 ? items.length - 1 - hist.focusFromEnd : -1;
  let focusRow = null;
  let day = "";
  for (const [i, m] of items.entries()) {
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
    if (i === focus) {
      li.classList.add("focus");
      focusRow = li;
    }
    rows.push(li);
  }
  byId("history-list").replaceChildren(...rows);
  // 新查询停在最新一条（从收件箱来的停在高亮那条，放到中间）；加载更早时保持当前看到的位置不跳
  box.scrollTop = keepScroll ? box.scrollHeight - before : box.scrollHeight;
  if (focusRow && !keepScroll) centerIn(box, focusRow);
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
  byId("picker-search").addEventListener("input", renderPicker);
  byId("media-dialog").addEventListener("close", () => byId("media-stage").replaceChildren());
  byId("history-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runHistory();
  });
  byId("history-more").addEventListener("click", () => runHistory(true));
  byId("export-md").addEventListener("click", () => exportHistory("md"));
  byId("export-json").addEventListener("click", () => exportHistory("json"));
  byId("export-links").addEventListener("click", exportLinks);
}
