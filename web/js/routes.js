// 控制台地址的规范化（app.js 的 route() 先调它）：旧地址换成新地址，已经是新地址的返回 null。
// 菜单栏 app（含已发布的 1.0.0）点通知会打开 #inbox、#inbox/msg/<id>、#inbox/<组>，书签里还有 #history，靠这张表继续能用。
// 不碰 DOM、不 import 别的，node 单测直接加载。
const CURRENT = new Set(["records", "contacts", "monitor", "channels", "destinations", "settings", "setup"]);

export function canonical(hash) {
  const q = hash.indexOf("?");
  const path = (q < 0 ? hash : hash.slice(0, q)).replace(/^#/, "");
  const query = q < 0 ? "" : hash.slice(q);   // 查询串原样带过去
  const [head, second = ""] = path.split("/");
  const to = (target) => `#${target}${query}`;
  if (CURRENT.has(head)) return head === "settings" && second === "destinations" ? to("destinations") : null;
  if (head === "inbox") {
    if (path.startsWith("inbox/msg/")) return to(`records/msg/${path.slice("inbox/msg/".length)}`);
    return to(second ? `monitor/${second}` : "records");   // #inbox/<组>、#inbox/<组>/settings 都是监控页的这个组
  }
  if (head === "history") return to(`contacts${path.slice("history".length)}`);
  return to("records");   // 空的、不认识的
}
