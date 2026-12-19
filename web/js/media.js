// 消息里的零件（记录页、会话页的消息流都用）：正文链接化和关键词高亮、微信小表情、图片视频表情的缩略图、语音、文件下载、大图弹窗、链接图标。
// 第一阶段写在 history.js 里，原样搬过来；缩略图多了可选的 size（fit.js 算好的框，记录里带宽高时由消息流给）
import {byId, el, svgEl, toast, setupFlags} from "./core.js";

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

const ABSENT = {
  img: "这张图还没下载到本机：在微信里翻到这条消息，再回来重新查询。",
  video: "这段视频还没下载到本机：在微信里点开它，再回来重新查询。",
  file: "本机没找到这个文件：在微信里下载后，再回来重新查询。",
};
export const mediaSrc = (kind, token, v = "") => `/api/media?k=${kind}&p=${encodeURIComponent(token)}` + (v && `&v=${v}`);

// size：{width, height[, crop]}，图片、视频缩略图和表情先按它占好框（图晚到不挤动），没有就照第一阶段
export function mediaNode(kind, token, body, size = null) {
  if (kind === "absent") return ABSENT[token] ? el("span", "media-note", ABSENT[token]) : "";
  if (kind === "sticker") return stickerImage(token, body, false, size);
  if (kind === "voice") return voicePlayer(token);
  if (kind === "finder") return mediaThumb("finder", token);  // 视频号只有封面，视频本身放不了
  if (kind === "file") return fileLink(token);
  return mediaThumb(kind, token, null, size);
}

// <img> 上写好 width、height：图还没到就是这么大（样式表里 160px 高那条只管没写的）；特别细长的（crop）多出来的裁掉。
// 框定了就一律 cover：取回来的缩略图比例和记录里的宽高差一点（取整、缩略图另裁过）也不拉伸变形
function presize(img, size) {
  if (!size) return;
  img.width = size.width;
  img.height = size.height;
  img.style.objectFit = "cover";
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
export function stickerImage(token, body, alwaysShowOnErr = false, size = null) {
  const img = el("img", "sticker");
  img.alt = "[表情]";
  img.loading = "lazy";
  img.decoding = "async";
  presize(img, size);
  img.addEventListener("load", () => { if (body && body.textContent.trim() === "[表情]") body.hidden = true; });
  img.addEventListener("error", () => {
    img.remove();
    if (body && (alwaysShowOnErr || body.textContent)) body.hidden = false;
  });
  img.src = mediaSrc("sticker", token);
  return img;
}

export function mediaThumb(kind, path, onError = null, size = null) {
  const src = (v) => mediaSrc(kind, path, v);
  const button = el("button", "media-thumb");
  button.type = "button";
  button.dataset.kind = kind;
  button.setAttribute("aria-label", kind === "video" ? "播放视频" : kind === "finder" ? "查看视频号封面" : "查看大图");
  const img = el("img");
  img.alt = "";
  img.loading = "lazy";
  img.decoding = "async";
  presize(img, size);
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

export function highlight(text, keyword) {
  if (!keyword) return [text];
  const parts = text.split(new RegExp(`(${keyword.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi"));
  return parts.map((part, i) => (i % 2 ? el("mark", "", part) : part));
}
