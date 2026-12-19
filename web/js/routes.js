// 控制台地址的规范化（app.js 的 route() 先调它）：旧地址换成新地址，已经是新地址的返回 null。
// 菜单栏 app（含已发布的 1.0.0）点通知会打开 #inbox、#inbox/msg/<id>、#inbox/<组>，书签里还有 #history、第一阶段记录页的 #records…，
// 第一阶段的「看上下文」是 #contacts?chat=…，靠这张表继续能用。不碰 DOM、不 import 别的，node 单测直接加载。
const CURRENT = new Set(["chats", "contacts", "monitor", "channels", "destinations", "settings", "setup"]);

const decode = (s) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

export function canonical(hash) {
  const q = hash.indexOf("?");
  const path = (q < 0 ? hash : hash.slice(0, q)).replace(/^#/, "");
  const query = q < 0 ? "" : hash.slice(q);   // 查询串原样带过去
  const [head, second = "", third = ""] = path.split("/");
  const to = (target) => `#${target}${query}`;
  // 第一阶段的「看上下文」「在联系人里查看」：带 chat 的 #contacts?… 是会话页（不带 chat 的 #contacts 是联系人页，所以放在 CURRENT 前面判断）
  if (head === "contacts" && new URLSearchParams(query).has("chat")) return to("chats");
  if (CURRENT.has(head)) return head === "settings" && second === "destinations" ? to("destinations") : null;
  // 收件箱、第一阶段的记录页：都并进了监控页
  if (head === "inbox" || head === "records") {
    if (second === "msg") return to(`monitor/msg/${path.slice(head.length + "/msg/".length)}`);   // 消息 id 原样带过去，不解码
    if (!second) return to("monitor");
    // #records/<会话 id>：「全部」筛到这个会话。路径里的会话 id 解开再编码好放进查询串（没编码的 & 不把它切开），原来的查询串接在后面
    if (head === "records") return `#monitor?chat=${encodeURIComponent(decode(path.slice("records/".length)))}${query ? "&" + query.slice(1) : ""}`;
    // #inbox/<组>：这个组的消息；#inbox/<组>/settings：组设置（「新建」不是组，没有设置这一层）
    return to(third === "settings" && second !== "new" ? `monitor/${second}/settings` : `monitor/${second}`);
  }
  return to("chats");   // #history、#history/…（查询历史，路径不要了）和空的、不认识的
}
