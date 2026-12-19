// 按 key 对账（spec 10.1）：列表重画时没变的行原地留着，不整排换掉——键盘焦点、正在看的位置、已经解码的头像都不丢。
// 消息流（stream.js）用 reconcileChildren，会话页的会话列表、联系人目录、监控组列表用 keyedRows。

// 按 desired 的先后对齐容器的子元素：不要了的就地删掉，留着的只在位置真的变了时才挪。
// 挪 = 拿下来再插回去，会丢掉里面的键盘焦点、选中的字，所以上面拼进一页更早的、原来最上面那条时间条不要了，也只是在前面插、就地删，不把下面整排往后挪
export function reconcileChildren(container, desired) {
  const keep = new Set(desired);
  const drop = (node) => {
    const next = node.nextSibling;
    node.remove();
    return next;
  };
  let cursor = container.firstChild;
  for (const node of desired) {
    while (cursor && !keep.has(cursor)) cursor = drop(cursor);
    if (cursor === node) cursor = cursor.nextSibling;
    else container.insertBefore(node, cursor);
  }
  while (cursor) cursor = drop(cursor);
}

const keys = new WeakMap();   // keyedRows 造的行 → 它的 key
const FOCUSABLE = "a[href], button:not(:disabled), input:not(:disabled), [tabindex]";
const focusable = (row) => (row.matches(FOCUSABLE) ? row : row.querySelector(FOCUSABLE));

// 一列行按 key 对账：keyOf(item) 认行，旧行里有这个 key 的复用（update(row, item) 就地改），没有的 build(item) 造新的；
// 容器里的行照 items 的先后排，多出来的删掉。同一个 key 出现两次，第二次造新行。
// 焦点：重排前记下焦点在哪一行。那行还在，焦点就留在那行（挪过位置会掉焦点，放回去）；
// 那行被删了，焦点移到它下面一行（原来的先后里、还在列表里、能放焦点的），没有下面就移到上面一行。焦点不在列表里时不管
export function keyedRows(container, items, keyOf, build, update) {
  const rows = [...container.children];
  const old = new Map();
  for (const row of rows) {
    const key = keys.get(row);
    if (key !== undefined && !old.has(key)) old.set(key, row);
  }
  const active = document.activeElement;
  const holder = active && container.contains(active) ? rows.find((row) => row.contains(active)) ?? null : null;
  const desired = items.map((item) => {
    const key = keyOf(item);
    const row = old.get(key);
    if (row) {
      old.delete(key);
      update(row, item);
      return row;
    }
    const fresh = build(item);
    keys.set(fresh, key);
    return fresh;
  });
  reconcileChildren(container, desired);
  if (!holder || holder.contains(document.activeElement)) return;
  // 放回焦点不滚动列表：数据变了，眼前的位置不该跟着跳
  const put = (node) => node?.focus({preventScroll: true});
  if (holder.parentNode === container) return put(active.isConnected && holder.contains(active) ? active : focusable(holder));
  const at = rows.indexOf(holder);
  const live = (row) => row.parentNode === container && focusable(row);
  const next = rows.slice(at + 1).find(live) ?? rows.slice(0, at).reverse().find(live);
  if (next) put(focusable(next));
}
