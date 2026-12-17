// 旧地址 → 新地址：菜单栏 app（含已发布的 1.0.0）点通知打开的 #inbox…、书签里的 #history…、#settings/destinations
import {test} from "node:test";
import assert from "node:assert/strict";
import {canonical} from "../../../web/js/routes.js";

const rewrites = [
  // 空的、不认识的 → 记录页
  ["", "#records"],
  ["#", "#records"],
  ["#nope", "#records"],
  ["#recordsx", "#records"],   // 只认整段，不认前缀
  ["#inboxy", "#records"],
  ["#historyx", "#records"],
  ["#nope?x=1", "#records?x=1"],   // 落到记录页的，查询串也带着
  // 收件箱 → 记录 / 监控
  ["#inbox", "#records"],
  ["#inbox?x=1", "#records?x=1"],
  ["#inbox/", "#records"],
  ["#inbox/msg/abc", "#records/msg/abc"],
  ["#inbox/msg/abc?x=1", "#records/msg/abc?x=1"],
  ["#inbox/msg/a%40b:1", "#records/msg/a%40b:1"],   // 消息 id 原样带过去，不解码
  ["#inbox/g1", "#monitor/g1"],
  ["#inbox/g1?x=1", "#monitor/g1?x=1"],
  ["#inbox/g1/settings", "#monitor/g1"],
  ["#inbox/new/settings", "#monitor/new"],
  // 查询历史 → 联系人
  ["#history", "#contacts"],
  ["#history/x", "#contacts/x"],
  ["#history?chat=x&at=5", "#contacts?chat=x&at=5"],   // ? 后面的查询串原样带过去
  // 设置里的目的地栏 → 目的地页
  ["#settings/destinations", "#destinations"],
  ["#settings/destinations?x=1", "#destinations?x=1"],
];
for (const [old, now] of rewrites) test(`${JSON.stringify(old)} → ${now}`, () => assert.equal(canonical(old), now));

// 不能绕圈：跳到的新地址自己不用再跳（否则 location.replace 会一直换下去）
for (const [old, now] of rewrites) test(`${now} 不会再跳（来自 ${JSON.stringify(old)}）`, () => assert.equal(canonical(now), null));

// 已经是新地址：不用跳
const current = [
  "#records", "#records/msg/a%40b:1", "#records/g1", "#records?x=1",
  "#contacts", "#contacts?chat=x&at=5",
  "#monitor", "#monitor/g1",
  "#channels", "#destinations",
  "#settings", "#settings/general", "#settings/api", "#settings/destinationsx",
  "#setup", "#setup?x=1",
];
for (const hash of current) test(`${hash} 不用跳`, () => assert.equal(canonical(hash), null));
