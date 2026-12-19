// 消息流（监控页右边、会话页右边）：消息画成微信式的聊天：旧的在上、新的在下，隔 5 分钟以上插一条时间，别人的白气泡在左、自己的绿气泡在右，
// 链接、文件、语音、视频号这些是微信式卡片；悬停出工具条（收藏、发到…、原文、看上下文），右键是「复制」加同样几项；收藏过的旁边一颗星，发送失败的一个红感叹号。
// 会话页用只读模式（opts.readonly）：没有未读、星、红感叹号，工具条只有「原文」，搜索结果多「看上下文」。
// Keyed DOM 增量对账（keyed.js 的 reconcileChildren）：没变的消息 <li>（及其内部已解码的 <img>、正在播放的语音）跨轮询原地复用，不闪烁不重置。
// 不碰调用方的状态：收藏、发到… 交给调用方（opts.onAction），发送时的本地改动计数由调用方给（openSend 的 mutate）
import {byId, el, svgEl, api, toast, state, webUrl, foldToggle, isLong, avatarNode, fileCardNode, fmtBytes, setupFlags, isSelf} from "./core.js";
import {linkify, highlight, mediaNode, linkGlyphSvg} from "./media.js";
import {fitImage, fitSticker, thumbToken} from "./fit.js";
import {destKind} from "./destinations.js";
import {openMenu} from "./menu.js";
import {needsStamp, stampLabel} from "./stamps.js";
import {reconcileChildren} from "./keyed.js";

// 每个容器各记一份：scope 换了（换会话、组、视图）就全部重建；blocks 是块 key → entry，stamps 是块 key → 它上方的时间条。
// me：画这些块时认出的自己（state.me.id）；认出来了、重新提取密钥后忘了，左右和头像都要变，也全部重建
const views = new WeakMap();

/* ---------- 画流 ---------- */
// items：已加载的消息（旧的在前）。opts：
//   mixed：「全部」流、搜索结果（好几个会话混在一起，名字行写「会话名 · 发送人」）；scope：换了就不复用旧的元素；focus：高亮的那条消息 id
//   readonly：只读（会话页：微信里的聊天记录，没有已读、收藏、投递）：不画未读标记、星、红感叹号，工具条只有「原文」（有网址才有），右键「复制」「原文」
//   search：搜的关键词，正文、卡片、引用里高亮；只读时有它才多「看上下文」（监控页一直有）
//   onAction(kind, block)：「收藏」（"star"）、「发到…」（"send"，红感叹号也是）、右键「标为未读」（"unread"）；block 是 {key, parts, newest}，parts 是这一块的消息
//   onBlockAdded(li)、onBlockRemoved(li)：块元素放进流里、从流里拿走；onBlockChanged(li)：复用的块 data-unread 变了
// 每块是 li.msg：data-ids 是这块的消息 id（空格分开），data-unread 是还有没有未读
export function renderStream(container, items, opts) {
  let view = views.get(container);
  if (!view) views.set(container, view = {scope: null, me: "", blocks: new Map(), stamps: new Map(), opts});
  view.opts = opts;
  if (opts.scope !== view.scope || state.me.id !== view.me) {
    view.scope = opts.scope;
    view.me = state.me.id;
    view.blocks.clear();
    view.stamps.clear();
  }
  const before = new Set([...container.children].filter((li) => li.classList.contains("msg")));
  const now = Date.now() / 1000;
  const desired = [];
  const seen = new Set();
  let prev = null;  // 上面那块（更早的）最后一条的时间

  for (const b of toBlocks(items)) {
    seen.add(b.key);
    // 同微信：这块第一条比上面那块最后一条晚了 5 分钟以上（第一块也算），上方插一条时间，写这块第一条（这一串最早那条）的时间
    const ts = b.parts[0].timestamp;
    if (needsStamp(prev, ts)) desired.push(stampNode(view, b.key, stampLabel(ts, now)));
    else view.stamps.delete(b.key);
    prev = b.newest.timestamp;

    const contentSig = blockContentSig(b);
    const dlvSig = opts.readonly ? "" : blockDlvSig(b);
    const unread = !opts.readonly && b.parts.some((m) => !m.read);
    const starred = !opts.readonly && b.parts.some((m) => Boolean(m.starred));
    const focused = Boolean(opts.focus && b.parts.some((m) => m.id === opts.focus));

    let entry = view.blocks.get(b.key);
    if (!entry || entry.contentSig !== contentSig) {
      entry = {block: b, contentSig, dlvSig, unread, starred, focused, url: blockUrl(b), li: null};
      buildBlockRow(entry, view);
      view.blocks.set(b.key, entry);
    } else {
      entry.block = b;
      if (entry.unread !== unread) {
        entry.unread = unread;
        syncUnread(entry.li, unread);
        opts.onBlockChanged?.(entry.li);
      }
      if (entry.focused !== focused) {
        entry.focused = focused;
        entry.li.classList.toggle("focus", focused);
      }
      if (entry.starred !== starred || entry.dlvSig !== dlvSig) {
        Object.assign(entry, {starred, dlvSig});
        syncMarks(entry, view);
      }
    }
    desired.push(entry.li);
  }

  for (const key of view.blocks.keys()) {
    if (!seen.has(key)) view.blocks.delete(key);
  }
  for (const key of view.stamps.keys()) {
    if (!seen.has(key)) view.stamps.delete(key);
  }

  reconcileChildren(container, desired);
  for (const li of before) if (!li.isConnected) opts.onBlockRemoved?.(li);
  for (const li of desired) if (li.classList.contains("msg") && !before.has(li)) opts.onBlockAdded?.(li);
}

// 时间条：跟着它下面那块复用，过了午夜「14:12」变「昨天 14:12」就改字
function stampNode(view, key, label) {
  let node = view.stamps.get(key);
  if (!node) view.stamps.set(key, node = el("li", "wx-time-pill wx-stamp"));
  if (node.textContent !== label) node.textContent = label;
  return node;
}

// 同一个人连着发的（group.id 相同）合成一块，放在这块最新那条的位置：「全部」里别的会话插在两条中间时，补来的那条带着整块到最下面
// （块里多了一条本来就重画，不多挪什么）；块里按发的先后排。倒着认块（新的先占位），再翻回旧的在前
function toBlocks(items) {
  const byKey = new Map();
  for (const m of items.slice().reverse()) {
    const key = m.group?.id || m.id;
    if (!byKey.has(key)) byKey.set(key, []);
    byKey.get(key).push(m);
  }
  return [...byKey].reverse().map(([key, parts]) => {
    parts.sort((a, b) => (a.group?.index ?? 0) - (b.group?.index ?? 0) || a.timestamp - b.timestamp);
    return {key, parts, newest: parts.reduce((x, y) => (y.timestamp > x.timestamp ? y : x))};
  });
}

const blockContentSig = (b) => b.parts.map((m) =>
  `${m.id}:${m.type || ""}:${m.channels_state || ""}:${Boolean(m.yuanbao?.answer)}:${m.yuanbao?.error || ""}:${m.media?.url || ""}:${m.media?.available ?? ""}`,
).join("|");

const blockDlvSig = (b) => b.parts.flatMap((m) => m.deliveries ?? [])
  .map((d) => `${d.id}:${d.state ?? d.ok}:${d.detail || ""}:${d.name || ""}`)
  .join("|");

// 这块的原文网址：正文里的、卡片里的，第一个 http(s) 的
const blockUrl = (b) => [...b.parts.flatMap((m) => (m.links ?? []).map((l) => l.url)), ...b.parts.map((m) => m[m.type]?.url)].map(webUrl).find(Boolean) || "";

function syncUnread(li, unread) {
  li.dataset.unread = String(unread);
  const col = li.querySelector(".wx-msg-col");
  const flag = col.querySelector(".unread-flag");
  if (unread && !flag) col.prepend(el("span", "sr-only unread-flag", "未读"));
  else if (!unread && flag) flag.remove();
}

/* ---------- 一块：头像、名字行、气泡和卡片、旁边的星和红感叹号、悬停工具条 ---------- */
// 真头像用谁的微信号：自己的用 me.id，群里用发送人的，一对一（还有公众号、文件传输助手）用会话的
const avatarId = (m, isOut) => (isOut ? state.me.id : m.chat?.kind === "group" ? m.sender?.id : m.chat?.id) || "";

// 画好放在 entry.li。自己发的（isSelf：按 /api/me 认出的微信号，认不出时谁都不算）在右边
function buildBlockRow(entry, view) {
  const {block: b} = entry;
  const m0 = b.parts[0];
  const isOut = isSelf(m0.sender);
  const li = entry.li = el("li", "msg wx-msg");
  li.dataset.ids = b.parts.map((m) => m.id).join(" ");
  li.dataset.ts = String(b.newest.timestamp);
  li.dataset.unread = String(entry.unread);
  li.dataset.side = isOut ? "out" : "in";
  if (entry.focused) li.classList.add("focus");

  const senderLabel = isOut ? "我" : (m0.sender?.name || m0.chat?.name || m0.chat?.id || "微");
  const avatarKind = isOut ? "self" : (m0.chat?.kind === "filehelper" ? "filehelper" : "");

  const col = el("div", "wx-msg-col");
  if (entry.unread) col.append(el("span", "sr-only unread-flag", "未读"));
  const name = nameLine(m0, view.opts.mixed, isOut);
  if (name) col.append(el("div", "wx-msg-name", name));
  const partsWrap = el("div", "wx-parts");
  for (const m of b.parts) partsWrap.append(partNode(m, view.opts.search || "", Boolean(view.opts.readonly)));
  col.append(partsWrap);

  const side = el("div", "wx-msg-side");
  side.append(el("span", "wx-marks"));
  const tools = toolsNode(entry, view);
  if (tools) side.append(tools);
  li.append(avatarNode(senderLabel, avatarKind, {small: true, id: avatarId(m0, isOut)}), col, side);
  syncMarks(entry, view);
  li.addEventListener("contextmenu", (event) => toolsMenu(event, entry, view));
}

// 「全部」里写「会话名 · 发送人」（一对一两个一样、自己发的，只写会话名）；单个会话里只写发送人，自己发的不写
function nameLine(m, mixed, isOut) {
  const chat = m.chat?.name || m.chat?.id || "";
  const sender = isOut ? "" : m.sender?.name || "";
  if (!mixed) return sender;
  return sender && sender !== chat ? `${chat} · ${sender}` : chat || sender;
}

// 投递失败的目的地：一块里任一条发到哪儿失败了就算（接口给的每个目的地只有最近一次）
function failures(b) {
  const out = new Map();
  for (const d of b.parts.flatMap((m) => m.deliveries ?? [])) {
    if (d.state ? d.state === "failed" : !d.ok) out.set(d.id, {id: d.id, name: d.name || d.id, detail: d.detail || "原因不明"});
  }
  return [...out.values()];
}

// 旁边的标记跟着收藏、投递变：收藏过的一颗星；发送失败的一个红感叹号（点开就是「发到…」，对话框顶上写原因）；工具条上「收藏」换成「取消收藏」。只读的都没有
function syncMarks(entry, view) {
  if (view.opts.readonly) return;
  const marks = entry.li.querySelector(".wx-marks");
  const nodes = [];
  if (entry.starred) {
    const star = el("span", "wx-starred");
    star.title = "已收藏";
    star.append(icon("star"), el("span", "sr-only", "已收藏"));
    nodes.push(star);
  }
  const bad = failures(entry.block);
  if (bad.length) {
    const button = el("button", "wx-failed", "!");
    button.type = "button";
    const why = bad.map((d) => `发到「${d.name}」失败：${d.detail}`).join("；");
    button.title = why;
    button.setAttribute("aria-label", `${why}。点开重发`);
    button.addEventListener("click", () => view.opts.onAction("send", entry.block));
    nodes.push(button);
  }
  marks.replaceChildren(...nodes);
  const star = entry.li.querySelector(".wx-tool[data-act=star]");
  const text = entry.starred ? "取消收藏" : "收藏";
  star.dataset.on = String(entry.starred);
  star.title = text;
  star.setAttribute("aria-label", text);
}

// 工具条和右键菜单的几项：收藏（收藏过的写「取消收藏」）、发到…、原文（有网址才有）、看上下文（去会话页看这个会话、定位到这一条）。
// 只读的只有原文，搜索结果再加看上下文
function toolItems(entry, view) {
  const {readonly, search} = view.opts;
  const act = (kind) => () => view.opts.onAction(kind, entry.block);
  const {chat, timestamp} = entry.block.newest;
  return [
    !readonly && {act: "star", text: entry.starred ? "取消收藏" : "收藏", run: act("star")},
    !readonly && {act: "send", text: "发到…", run: act("send")},
    entry.url && {act: "open", text: "原文", href: entry.url},
    (!readonly || search) && {act: "context", text: "看上下文", run: () => go(`#chats?chat=${encodeURIComponent(chat?.id || chat?.name || "")}&at=${timestamp}`)},
  ].filter(Boolean);
}

// 换地址；和现在的一样（「看上下文」进来后在这个会话里搜，又点回同一条）不会有 hashchange，自己补一个，照样重新打开
function go(hash) {
  if (location.hash === hash) dispatchEvent(new HashChangeEvent("hashchange"));
  else location.hash = hash;
}

// 悬停（或键盘移进来）才看得见的小工具条；「原文」是真链接（新标签页、默认浏览器打开）。一项都没有（只读、没有网址）就不放
function toolsNode(entry, view) {
  const items = toolItems(entry, view);
  if (!items.length) return null;
  const bar = el("div", "wx-msg-tools");
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", "这条消息");
  for (const item of items) {
    const node = el(item.href ? "a" : "button", "wx-tool");
    if (item.href) Object.assign(node, {href: item.href, target: "_blank", rel: "noopener noreferrer"});
    else {
      node.type = "button";
      node.addEventListener("click", item.run);
    }
    node.dataset.act = item.act;
    node.title = item.text;
    node.setAttribute("aria-label", item.text);
    node.append(icon(item.act));
    bar.append(node);
  }
  return bar;
}

// 右键一块：「复制」+ 工具条那几项的浮层菜单（「原文」点工具条上那个链接），读过的块（不是只读）最后多「标为未读」。
// 键盘（菜单键、Shift+F10）打开的没有鼠标位置：放在这块左上。选着字、点在链接或图片上的不管：让浏览器自己的菜单出来（拷贝、拷贝链接、拷贝图片）
function toolsMenu(event, entry, view) {
  if (!getSelection().isCollapsed || event.target.closest("a[href], img")) return;
  event.preventDefault();
  const r = entry.li.getBoundingClientRect();
  const items = toolItems(entry, view).map((item) => ({text: item.text,
    run: item.href ? () => entry.li.querySelector(".wx-tool[data-act=open]").click() : item.run}));
  items.unshift({text: "复制", run: () => copyBlock(entry.block)});
  if (!view.opts.readonly && !entry.unread) items.push({text: "标为未读", run: () => view.opts.onAction("unread", entry.block)});
  openMenu(items, event.clientX || r.left + 48, event.clientY || r.top + 8, {from: event.target.closest("a, button"), label: "这条消息"});
}

// 「复制」：卡片拷标题和链接（一行一个），引用回复拷回复那句，别的拷正文；连着的几条空一行
async function copyBlock(b) {
  const text = b.parts.map((m) => {
    if (CARDS.has(m.type)) return [cardTitle(m), cardUrl(m)].filter(Boolean).join("\n");
    if (m.type === "quote" && m.quote?.reply) return m.quote.reply;
    return m.text || "";
  }).filter(Boolean).join("\n\n");
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制");
  } catch {
    toast("复制不了：浏览器没让写剪贴板", "error");
  }
}

// 工具条、星标的小图标（16×16，线条跟着字色）
const ICONS = {
  star: "M8 1.9l1.8 3.7 4 .6-2.9 2.8.7 4L8 11.1 4.4 13l.7-4L2.2 6.2l4-.6Z",
  send: "M9.2 3.4 13.8 8l-4.6 4.6M13.6 8H6.4C4 8 2.4 9.6 2.4 12.2",
  open: "M9.5 2.5h4v4M13.3 2.7 7.6 8.4M12 9.5v3.2c0 .4-.3.8-.8.8H3.3c-.4 0-.8-.3-.8-.8V4.8c0-.5.4-.8.8-.8h3.2",
  context: "M2.5 3.2h11v7.6H7.6l-3 2.4v-2.4H2.5ZM5.2 6h5.6M5.2 8h3.6",
};
function icon(name) {
  const svg = svgEl("svg", {viewBox: "0 0 16 16", width: "16", height: "16", "aria-hidden": "true"});
  svg.append(svgEl("path", {d: ICONS[name], fill: "none", stroke: "currentColor", "stroke-width": "1.3", "stroke-linecap": "round", "stroke-linejoin": "round"}));
  return svg;
}

/* ---------- 各类消息的样子 ---------- */
const CARDS = new Set(["link", "music", "card", "miniprogram", "note"]);
const THUMB_ONLY = new Set(["image", "video", "emoji"]);
const FILE_TEXT_RE = /^\[文件\]\s*(.+?)(?:（(\d+(?:\.\d+)?\s*(?:B|KB|MB|GB))）)?\s*$/s;

function parseFileFallback(text) {
  const m = FILE_TEXT_RE.exec(text || "");
  if (!m) return {name: (text || "").replace(/^\[文件\]\s*/, "").trim(), sizeText: ""};
  return {
    name: m[1].trim(),
    sizeText: (m[2] || "").replace(/\s*KB$/i, "K").replace(/\s*MB$/i, "M").replace(/\s*GB$/i, "G"),
  };
}

// 控制台取文件的地址里带着种类（k）和 token（p）
const mediaQuery = (m) => new URLSearchParams((m.media?.url || "").split("?")[1] || "");

// kw：搜的关键词，正文、文件名、卡片标题和摘要、引用里高亮（没有就是空串）；readonly：只读的不写控制台自己的状态（视频号下载）
function partNode(m, kw, readonly) {
  const part = el("div", "part");
  part.dataset.id = m.id;
  part.dataset.type = m.type || "";

  if (m.yuanbao) {
    const bare = el("div", "wx-bubble bare");
    bare.append(yuanbaoNode(m));
    part.append(bare);
  } else if (m.type === "file") {
    const fb = parseFileFallback(m.text);
    const name = m.file?.name || fb.name || "微信文件";
    const sizeText = fmtBytes(m.file?.size) || fb.sizeText;
    const ext = m.file?.ext || "";
    const q = mediaQuery(m);
    const href = q.get("k") === "file" && q.get("p") ? m.media.url : "";
    const bare = el("div", "wx-bubble bare");
    const card = fileCardNode({name, sizeText, href, ext});
    if (kw) card.querySelector(".wx-file-name").replaceChildren(...highlight(name, kw));
    bare.append(card);
    part.append(bare);
    if (!href && m.media?.available === false) {
      const absent = mediaNode("absent", "file");
      if (absent) part.append(absent);
    }
  } else if (m.type === "voice") {
    const bubble = el("div", "wx-bubble");
    bubble.append(voiceNode(m));
    part.append(bubble);
    if (m.voice?.transcript) {
      const said = el("div", "wx-bubble");
      said.append(richTextNode(m.voice.transcript, "voice:" + m.id, kw));
      part.append(said);
    }
  } else if (m.type === "channels" || m.type === "channels_live") {
    const cover = mediaFor(m, null);
    const [card, note] = channelsCard(m, cover, kw);
    const bare = el("div", "wx-bubble bare");
    bare.append(card);
    part.append(bare);
    if (note) part.append(note);
  } else if (CARDS.has(m.type)) {
    const bare = el("div", "wx-bubble bare");
    bare.append(linkCard(m, kw));
    part.append(bare);
  } else if (m.type === "quote" && m.quote) {
    const replyText = m.quote.reply || (m.text || "").split("\n  ↳ ")[0] || "";
    const bubble = el("div", "wx-bubble");
    bubble.append(richTextNode(replyText, "text:" + m.id, kw));
    part.append(bubble);
    const q = m.quote.quoted;
    if (q?.text || q?.sender) {
      const quote = el("div", "wx-quote");
      quote.append(...highlight((q.sender ? `${q.sender}：` : "") + (q.text || ""), kw));
      part.append(quote);
    }
  } else if (THUMB_ONLY.has(m.type)) {
    const fallbackBubble = el("div", "wx-bubble");
    const text = textNode(m, kw);
    fallbackBubble.append(text);
    const media = mediaFor(m, fallbackBubble);
    if (media) {
      // 视频缩略图右下角写时长
      if (m.type === "video" && m.video?.duration && media.matches?.(".media-thumb")) media.append(el("span", "wx-video-len", duration(m.video.duration)));
      const bare = el("div", "wx-bubble bare");
      bare.append(media);
      part.append(bare, fallbackBubble);
    } else {
      part.append(fallbackBubble);
    }
  } else {
    const bubble = el("div", "wx-bubble");
    const text = textNode(m, kw);
    bubble.append(text);
    const media = mediaFor(m, text);
    if (media) bubble.append(media);
    part.append(bubble);
  }

  // 正文里的视频号分享链接：下载状态，点进视频号页（要登录的直接去「设置 → 账号」）。
  // 状态（channels_state）是 /api/inbox 按下载任务加的，会话页读的 /api/messages 没有：只读的不写这一行，免得一律写成「未下载」
  if (!readonly && m.links?.some((l) => l.kind === "channels")) {
    const st = el("a", "ch-state", "视频号下载：" + (m.channels_state || "未下载"));
    st.href = m.channels_state === "要登录" ? "#settings/account" : "#channels";
    st.dataset.state = m.channels_state || "";
    part.append(st);
  }
  return part;
}

// 记录里带了缩略图宽高的（media.width / height，整数像素）：图片、视频等比缩进 220×220（细长的短边 60、裁掉多的），表情缩进 132×120；
// 视频号封面照旧固定 68×90；没带的（旧记录）照第一阶段 160px 高
function frameOf(m) {
  const {width: w, height: h} = m.media ?? {};
  if (!(Number.isInteger(w) && Number.isInteger(h) && w > 0 && h > 0)) return null;
  if (m.type === "image" || m.type === "video") return fitImage(w, h);
  return m.type === "emoji" ? fitSticker(w, h) : null;
}

// 图片、视频、文件、表情、视频号封面：交给 media.js 那套缩略图
function mediaFor(m, textContainer) {
  const media = m.media;
  if (!media) return null;
  const q = mediaQuery(m);
  if (!q.get("k") || !q.get("p")) {
    const absent = {image: "img", video: "video", file: "file"}[media.kind];
    return media.available === false && absent ? mediaNode("absent", absent) || null : null;
  }
  const node = mediaNode(q.get("k"), q.get("p"), textContainer, frameOf(m)) || null;
  if (node && textContainer && THUMB_ONLY.has(m.type)) {
    textContainer.hidden = true;
    node.querySelector?.("img")?.addEventListener("error", () => { textContainer.hidden = false; });
  }
  return node;
}

// 语音：微信式气泡，波形 + 秒数（越长越宽），点一下放、再点停。声音点了才去取（要转码一两秒）；
// 本机放不了（没装解码库、没有这条）就只写秒数，放的时候出错换成一行说明
function voiceNode(m) {
  const sec = Math.max(1, Math.round(Number(m.voice?.duration) || Number(/(\d+)\s*秒/.exec(m.text || "")?.[1]) || 1));
  const q = mediaQuery(m);
  const button = el("button", "wx-voice");
  button.type = "button";
  button.style.setProperty("--voice-sec", String(Math.min(sec, 60)));
  button.setAttribute("aria-label", `语音 ${sec} 秒`);
  const wave = svgEl("svg", {viewBox: "0 0 16 16", width: "16", height: "16", "aria-hidden": "true"});
  wave.append(svgEl("circle", {cx: "3.2", cy: "8", r: "1.3", fill: "currentColor"}),
    ...["M6 5.2a4 4 0 0 1 0 5.6", "M8.8 2.6a7.6 7.6 0 0 1 0 10.8"].map((d) => svgEl("path", {d, fill: "none", stroke: "currentColor", "stroke-width": "1.5", "stroke-linecap": "round"})));
  button.append(wave, el("span", "wx-voice-sec", `${sec}"`));
  if (q.get("k") !== "voice" || !q.get("p") || !setupFlags().voice) {
    button.disabled = true;
    button.title = "本机放不了这条语音";
    return button;
  }
  const audio = el("audio");
  audio.preload = "none";
  audio.addEventListener("playing", () => { button.dataset.playing = "true"; });
  for (const type of ["pause", "ended"]) audio.addEventListener(type, () => { button.dataset.playing = "false"; });
  audio.addEventListener("error", () => button.replaceWith(el("span", "media-note", "这条语音本机没有，或转不出来。")));
  button.append(audio);
  button.addEventListener("click", () => {
    if (!audio.src) audio.src = `/api/media?k=voice&p=${encodeURIComponent(q.get("p"))}`;
    if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
  });
  return button;
}

function richTextNode(text, foldKey, kw = "") {
  const body = el("p", "body");
  body.append(...linkify(text, kw));
  if (!isLong(text)) return body;
  const wrap = el("div", "fold");
  wrap.append(body, foldToggle(wrap, foldKey, "fold-toggle", ["展开全文", "收起"]));
  return wrap;
}

function textNode(m, kw) {
  return richTextNode(m.text || "", "text:" + m.id, kw);
}

// 链接、小程序、笔记：微信式卡片，标题最多两行，下面摘要 + 右边缩略图位，底部细线下写来源；不写网址
// 卡片的网址：卡片里带的（links 里 from=card 的是去掉跟踪参数的）
const cardUrl = (m) => webUrl(m.links?.find((l) => l.from === "card")?.url) || webUrl(m[m.type]?.url);
// 卡片上不写网址：去掉开头「[链接]」这类标签和网址后，剩下的第一行字
const URLS_RE = /https?:\/\/\S+/g;
const plainLine = (text) => (text || "").split("\n").map((line) => line.replace(/^\[[^\]\n]{1,6}\]\s*/, "").replace(URLS_RE, "").trim()).find(Boolean) || "";
const CARD_NAMES = {link: "链接", music: "音乐", card: "名片", miniprogram: "小程序", note: "笔记"};
// 卡片标题：没有标题的退到来源名、正文里不是网址的第一行字，再没有就写类型（链接写「链接」）
const cardTitle = (m) => {
  const d = m[m.type] || {};
  return d.title || d.source || d.app_name || plainLine(m.text) || CARD_NAMES[m.type];
};

function linkCard(m, kw) {
  const d = m[m.type] || {};
  const url = cardUrl(m);
  const card = el(url ? "a" : "div", "card wx-link-card");
  if (url) Object.assign(card, {href: url, target: "_blank", rel: "noopener noreferrer"});
  card.append(marked("card-title", cardTitle(m), kw));
  const mid = el("div", "card-mid");
  const desc = (d.description || "").replace(URLS_RE, "").trim();
  if (desc) mid.append(marked("card-desc", desc, kw));
  mid.append(webUrl(d.thumb_url) ? cardThumb(d.thumb_url) : linkGlyphSvg());
  card.append(mid);
  card.append(el("span", "card-source", d.source || d.app_name || (m.type === "miniprogram" ? "微信小程序" : m.type === "note" ? "笔记" : "网页链接")));
  return card;
}

// 卡片右边的缩略图位：记录带 thumb_url 的（链接、音乐、名片）放 48×48 的缩略图，后端代取（/api/media?k=thumb，令牌见 fit.js，同表情的规则）；
// 没带的、取不到的是链接图标
function cardThumb(url) {
  const img = el("img", "card-thumb");
  img.alt = "";
  img.loading = "lazy";
  img.decoding = "async";
  img.width = img.height = 48;
  img.addEventListener("error", () => img.replaceWith(linkGlyphSvg()));
  img.src = `/api/media?k=thumb&p=${thumbToken(url)}`;
  return img;
}

const duration = (sec) => `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;

// 一段字（卡片标题、摘要）：关键词高亮
function marked(cls, text, kw) {
  const node = el("span", cls);
  node.append(...highlight(text, kw));
  return node;
}

// 视频号卡片：封面、作者、文案、时长。聊天里的卡片没有分享链接，下载不了（视频号页能下的是分享链接）
function channelsCard(m, cover, kw) {
  const c = m[m.type] || {};
  const card = el("div", "card channels-card");
  const grid = el("div", "card-body-grid");
  if (cover) grid.append(cover);
  const text = el("div", "card-text");
  text.append(marked("card-title", c.author || "视频号", kw));
  if (c.description) text.append(marked("card-desc", c.description, kw));
  grid.append(text);
  card.append(grid);
  const bits = [m.type === "channels_live" ? "视频号直播" : "视频号"];
  if (c.duration) bits.push(duration(c.duration));
  else if (c.image_count) bits.push(`${c.image_count} 张图`);
  card.append(el("span", "card-source", bits.join(" · ")));
  if (m.links?.some((l) => l.kind === "channels")) return [card, null];
  return [card, el("p", "ch-note", "卡片没有分享链接，下载不了")];
}

// 元宝在微信里的回复：显示它的总结，长的收起、可展开
function yuanbaoNode(m) {
  const yb = m.yuanbao;
  const wrap = el("div", "yb");
  const head = el("div", "yb-head");
  head.append(el("span", "yb-label", "元宝总结"));
  const asked = yb.channels?.[0];
  if (asked?.author) head.append(el("span", "yb-about", `视频号「${asked.author}」` + (asked.description ? `：${asked.description}` : "")));
  wrap.append(head);
  if (!yb.answer) {
    wrap.append(el("p", "yb-error", "元宝的回复页打不开" + (yb.error ? `：${yb.error}` : "") + "。点「原文」去看。"));
    return wrap;
  }
  wrap.append(el("p", "yb-answer", yb.answer));
  if (isLong(yb.answer, 90, 3)) wrap.append(foldToggle(wrap, "yb:" + m.id, "yb-toggle", ["展开", "收起"]));
  else wrap.dataset.open = "true";
  return wrap;
}

/* ---------- 发到…（对话框） ---------- */
let sending = null;  // 要发的那一块，和调用方给的 {mutate, onDone}

// 发过失败的：对话框顶上写失败原因，先选好失败的那个目的地（重发）。
// mutate(send)：调用方记本地改动（发的时候和它重叠的刷新作废）；onDone()：发完了（成功、失败都叫），调用方拿回带这次投递的结果
export function openSend(b, {mutate, onDone}) {
  const list = state.view.destinations ?? [];
  const bad = failures(b);
  sending = {block: b, mutate, onDone, bad};
  const retry = bad.find((d) => list.some((x) => x.id === d.id))?.id ?? list[0]?.id;
  byId("send-what").textContent = b.parts.length > 1 ? `连着的 ${b.parts.length} 条` : "";
  showFailures(bad);
  byId("send-dests").replaceChildren(...list.map((d) => {
    const label = el("label", "check");
    const radio = el("input");
    Object.assign(radio, {type: "radio", name: "send-dest", value: d.id, checked: d.id === retry});
    label.append(radio, el("span", "", d.name), el("span", "quiet", destKind(d)));
    const li = el("li");
    li.append(label);
    return li;
  }));
  byId("send-empty").hidden = list.length > 0;
  byId("send-go").disabled = !list.length;
  byId("send-result").hidden = true;
  byId("send-dialog").showModal();
}

// 对话框顶上的失败原因：一个目的地一行，没有就收起来
function showFailures(bad) {
  const failed = byId("send-failed");
  failed.hidden = !bad.length;
  failed.replaceChildren(...bad.map((d) => el("span", "", `发到「${d.name}」失败：${d.detail}`)));
}

async function send() {
  const dest = document.querySelector("input[name=send-dest]:checked")?.value;
  if (!dest || !sending) return;
  const current = sending;
  const {block, mutate, onDone} = current;
  const go = byId("send-go");
  const result = byId("send-result");
  go.disabled = true;
  result.hidden = false;
  result.dataset.tone = "";
  result.textContent = "正在发…";
  try {
    const out = [];
    await mutate(async () => {
      for (const m of block.parts) out.push(await api("inbox-send", {id: m.id, dest}));
    });
    const bad = out.find((r) => !r.ok);
    result.dataset.tone = bad ? "error" : "";
    result.textContent = bad ? `发送失败：${bad.detail}` : `已发到「${out[0].name}」：${out.at(-1).detail}`;
    if (bad) toast(`发到「${bad.name}」失败：${bad.detail}`, "error");
    else if (sending === current) showFailures(current.bad = current.bad.filter((d) => d.id !== dest));
  } catch (error) {
    result.dataset.tone = "error";
    result.textContent = error.message;
  } finally {
    go.disabled = false;
    onDone();
  }
}

// 对话框的按钮（页面载入时接一次）
export function initSend() {
  byId("send-go").addEventListener("click", send);
  byId("send-close").addEventListener("click", () => byId("send-dialog").close());
  byId("send-dialog").addEventListener("close", () => { sending = null; });
}
