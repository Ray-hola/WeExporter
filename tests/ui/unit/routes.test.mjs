// 旧地址 → 新地址：菜单栏 app（含已发布的 1.0.0）点通知打开的 #inbox…、第一阶段记录页的 #records…、书签里的 #history…、第一阶段「看上下文」的 #contacts?chat=…、#settings/destinations
import {test} from "node:test";
import assert from "node:assert/strict";
import {canonical} from "../../../web/js/routes.js";

const rewrites = [
  // 空的、不认识的 → 会话页
  ["", "#chats"],
  ["#", "#chats"],
  ["#nope", "#chats"],
  ["#chatsx", "#chats"],   // 只认整段，不认前缀
  ["#recordsx", "#chats"],
  ["#inboxy", "#chats"],
  ["#historyx", "#chats"],
  ["#nope?x=1", "#chats?x=1"],   // 落到会话页的，查询串也带着
  // 收件箱、第一阶段的记录 → 监控（记录并进了监控页）
  ["#inbox", "#monitor"],
  ["#inbox?x=1", "#monitor?x=1"],
  ["#inbox/", "#monitor"],
  ["#records", "#monitor"],
  ["#records?x=1", "#monitor?x=1"],
  ["#records/", "#monitor"],
  ["#inbox/msg/abc", "#monitor/msg/abc"],
  ["#inbox/msg/abc?x=1", "#monitor/msg/abc?x=1"],
  ["#inbox/msg/a%40b:1", "#monitor/msg/a%40b:1"],   // 消息 id 原样带过去，不解码
  ["#records/msg/a%40b:1", "#monitor/msg/a%40b:1"],
  ["#records/msg/abc?x=1", "#monitor/msg/abc?x=1"],
  ["#inbox/g1", "#monitor/g1"],
  ["#inbox/g1?x=1", "#monitor/g1?x=1"],
  ["#inbox/g1/settings", "#monitor/g1/settings"],
  ["#inbox/g1/settings?x=1", "#monitor/g1/settings?x=1"],
  ["#inbox/new/settings", "#monitor/new"],   // 「新建」不是组：没有设置这一层
  ["#records/123%40chatroom", "#monitor?chat=123%40chatroom"],   // 第一阶段记录页的一个会话：「全部」筛到这个会话
  ["#records/wxid_li4?x=1", "#monitor?chat=wxid_li4&x=1"],
  ["#records/a&b", "#monitor?chat=a%26b"],   // 路径里没编码的 & 编码好再放进查询串，不把会话 id 切开
  // 查询历史 → 会话（路径不要了，查询串原样带过去）
  ["#history", "#chats"],
  ["#history/x", "#chats"],
  ["#history?chat=x", "#chats?chat=x"],
  ["#history?chat=x&at=5", "#chats?chat=x&at=5"],
  // 第一阶段的「看上下文」「在联系人里查看」：带 chat 的 #contacts?… → 会话
  ["#contacts?chat=x&at=5", "#chats?chat=x&at=5"],
  ["#contacts?at=5&chat=x", "#chats?at=5&chat=x"],
  ["#contacts?chat=a%40b", "#chats?chat=a%40b"],
  // 设置里的目的地栏 → 目的地页
  ["#settings/destinations", "#destinations"],
  ["#settings/destinations?x=1", "#destinations?x=1"],
];
for (const [old, now] of rewrites) test(`${JSON.stringify(old)} → ${now}`, () => assert.equal(canonical(old), now));

// 不能绕圈：跳到的新地址自己不用再跳（否则 location.replace 会一直换下去）
for (const [old, now] of rewrites) test(`${now} 不会再跳（来自 ${JSON.stringify(old)}）`, () => assert.equal(canonical(now), null));

// 已经是新地址：不用跳
const current = [
  "#chats", "#chats?chat=x", "#chats?chat=x&at=5", "#chats?chat=123%40chatroom&at=1797385680",
  // 联系人页（不带 chat 的 #contacts 不是旧地址）
  "#contacts", "#contacts/wxid_a", "#contacts/123%40chatroom", "#contacts?x=1",
  "#monitor", "#monitor/g1", "#monitor/g1/settings", "#monitor/new", "#monitor/msg/a%40b:1", "#monitor?chat=x", "#monitor/g1?chat=a%40b",
  // 「加到监控组…」：组设置、新建带 ?add=<会话>
  "#monitor/g1/settings?add=a%40b", "#monitor/new?add=wxid_a",
  "#channels", "#destinations",
  "#settings", "#settings/general", "#settings/api", "#settings/destinationsx",
  "#setup", "#setup?x=1",
];
for (const hash of current) test(`${hash} 不用跳`, () => assert.equal(canonical(hash), null));
