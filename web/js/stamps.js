// 消息流里的时间分隔：两条间隔超过 5 分钟插一个居中的时间（台北时间）。
// 不碰 DOM、不 import 别的（台北时间是固定 UTC+8、没有夏令时，自己算），node 单测直接加载。
export const GAP_SEC = 300;

// prevTs：上一条的时间戳（秒），第一条是 null
export const needsStamp = (prevTs, ts) => prevTs == null || ts - prevTs > GAP_SEC;

const TAIPEI_SEC = 8 * 3600;
const pad = (n) => String(n).padStart(2, "0");

// 同一天 "14:12"；前一天 "昨天 14:12"；同一年更早 "12月14日 14:12"；不同年 "2025年12月14日 14:12"
export function stampLabel(ts, nowTs) {
  const t = new Date((ts + TAIPEI_SEC) * 1000);   // 平移到台北，下面都用 getUTC* 读
  const hm = `${pad(t.getUTCHours())}:${pad(t.getUTCMinutes())}`;
  const days = Math.floor((nowTs + TAIPEI_SEC) / 86400) - Math.floor((ts + TAIPEI_SEC) / 86400);
  if (days === 0) return hm;
  if (days === 1) return `昨天 ${hm}`;
  const md = `${t.getUTCMonth() + 1}月${t.getUTCDate()}日`;
  const sameYear = t.getUTCFullYear() === new Date((nowTs + TAIPEI_SEC) * 1000).getUTCFullYear();
  return `${sameYear ? "" : `${t.getUTCFullYear()}年`}${md} ${hm}`;
}
