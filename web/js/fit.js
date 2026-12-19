// 消息流里缩略图先占好的框（按记录里 media.width / height，图还没到就定好大小，晚到不挤动），和链接缩略图地址里的令牌。
// 不碰 DOM、不 import 别的，node 单测直接加载。
const BOX = 220;    // 图片、视频：等比缩进 220×220
const SHORT = 60;   // 特别细长的：短边最少 60，多出来的裁掉（object-fit: cover）

// 长边 220、短边按比例；短边算出来不到 60 就抬到 60，crop 为 true
export function fitImage(w, h) {
  const short = Math.round(BOX * Math.min(w, h) / Math.max(w, h));
  const side = Math.max(SHORT, short);
  return w >= h ? {width: BOX, height: side, crop: short < SHORT} : {width: side, height: BOX, crop: short < SHORT};
}

// 表情：等比缩进 132×120，小的不放大
export function fitSticker(w, h) {
  const scale = Math.min(1, 132 / w, 120 / h);
  return {width: Math.round(w * scale), height: Math.round(h * scale)};
}

// /api/media?k=thumb&p=<令牌>：网址按 UTF-8 编成 base64url，去掉末尾的 =
export function thumbToken(url) {
  let bin = "";
  for (const byte of new TextEncoder().encode(url)) bin += String.fromCharCode(byte);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
