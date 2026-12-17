// 消息流里的时间分隔：隔多久插一个、写成什么（台北时间）
import {test} from "node:test";
import assert from "node:assert/strict";
import {GAP_SEC, needsStamp, stampLabel} from "../../../web/js/stamps.js";

// 台北时间（UTC+8）的年月日时分 → 秒级时间戳
const tp = (y, mo, d, h = 0, mi = 0) => Date.UTC(y, mo - 1, d, h - 8, mi) / 1000;

test("GAP_SEC 是 5 分钟", () => assert.equal(GAP_SEC, 300));

test("needsStamp：第一条一定要", () => {
  assert.equal(needsStamp(null, 1), true);
  assert.equal(needsStamp(undefined, 1), true);
});
test("needsStamp：恰好 5 分钟不要，多 1 秒要", () => {
  assert.equal(needsStamp(1000, 1300), false);
  assert.equal(needsStamp(1000, 1301), true);
});
test("needsStamp：间隔很短不要", () => assert.equal(needsStamp(1000, 1001), false));

const now = tp(2026, 12, 16, 18, 0);

test("同一天只写时分", () => assert.equal(stampLabel(tp(2026, 12, 16, 14, 12), now), "14:12"));
test("前一天写「昨天」", () => assert.equal(stampLabel(tp(2026, 12, 15, 14, 12), now), "昨天 14:12"));
test("同一年更早写月日", () => assert.equal(stampLabel(tp(2026, 12, 14, 14, 12), now), "12月14日 14:12"));
test("不同年写年月日", () => assert.equal(stampLabel(tp(2025, 12, 14, 14, 12), now), "2025年12月14日 14:12"));

test("时分补零，月日不补零", () => {
  assert.equal(stampLabel(tp(2026, 12, 16, 9, 5), now), "09:05");
  assert.equal(stampLabel(tp(2026, 1, 5, 9, 5), now), "1月5日 09:05");
  assert.equal(stampLabel(tp(2025, 1, 5, 9, 5), now), "2025年1月5日 09:05");
});

test("按台北的日子算，不按 UTC：UTC 还是前一天", () => {
  // 台北 12-16 01:00 = UTC 12-15 17:00；现在是台北 12-16 18:00
  assert.equal(stampLabel(tp(2026, 12, 16, 1, 0), now), "01:00");
  // 台北 12-15 23:30 = UTC 12-15 15:30，也是昨天；现在改成台北 12-16 00:10（UTC 12-15 16:10）
  assert.equal(stampLabel(tp(2026, 12, 15, 23, 30), tp(2026, 12, 16, 0, 10)), "昨天 23:30");
});

test("昨天跨月、跨年仍写「昨天」", () => {
  assert.equal(stampLabel(tp(2026, 11, 30, 23, 59), tp(2026, 12, 1, 10, 0)), "昨天 23:59");
  assert.equal(stampLabel(tp(2026, 12, 31, 23, 0), tp(2027, 1, 1, 8, 0)), "昨天 23:00");
});

test("前天不算昨天", () => assert.equal(stampLabel(tp(2026, 12, 14, 23, 59), now), "12月14日 23:59"));
