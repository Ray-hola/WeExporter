// 浮层菜单：自己画（不用系统右键菜单），监控页的组行、「全部会话 ▾」、消息、会话行、「加到监控组…」共用。
// Esc、点外面、Tab 走开、窗口失焦、改窗口大小都关；↑↓ Home End 换项（跳过点不了的）
import {el} from "./core.js";

let menu = null;  // 开着的：{node, trigger, back}；back 是关掉后焦点回到哪儿

// 开着的菜单是哪个按钮打开的（再点一次那个按钮就关）
export const menuTrigger = () => menu?.trigger ?? null;

// 按在菜单和打开它的按钮以外的地方、窗口失焦、改窗口大小：关掉（只在菜单开着时挂这几个监听）
const outside = (event) => {
  if (menu && !menu.node.contains(event.target) && !menu.trigger?.contains(event.target)) closeMenu();
};
const away = () => closeMenu();

// items 每项 {text, run, role?, checked?, disabled?, key?, lead?, trail?}，"-" 是分隔线；x、y 是左上角（视口坐标），放不下往回挪；
// 比窗口还高的（style.css 给 .wx-menu 的 max-height）贴着窗口上沿放，在菜单里滚。
// key 记在这一项的 data-key 上（开着的时候调用方好找到它改数）；lead 是放在字前面的节点（「全部会话 ▾」里会话的头像），trail 放在后面（未读数）；
// disabled 的项照样列出来、点不了，键盘也跳过它（「加到监控组…」里已经有这个会话的组）
// from：关掉后焦点回到哪儿（右键的那一行；Safari 里右键不会把焦点放到链接上，不能靠 document.activeElement）。
// above：按钮的上沿（视口坐标）；给了它、下面又放不下，菜单就翻到按钮上面，不盖住按钮（名片底部的「加到监控组…」）
export function openMenu(items, x, y, {trigger = null, from = trigger, label = "", above = null} = {}) {
  closeMenu();
  const node = el("div", "wx-menu");
  node.setAttribute("role", "menu");
  if (label) node.setAttribute("aria-label", label);
  for (const item of items) {
    if (item === "-") {
      node.append(el("hr"));
      continue;
    }
    const button = el("button", "wx-menu-item");
    if (item.lead || item.trail) button.append(...[item.lead, el("span", "wx-menu-text", item.text), item.trail].filter(Boolean));
    else button.textContent = item.text;
    if (item.key !== undefined) button.dataset.key = item.key;
    button.type = "button";
    button.tabIndex = -1;
    button.disabled = Boolean(item.disabled);
    button.setAttribute("role", item.role ?? "menuitem");
    if (item.role) button.setAttribute("aria-checked", String(Boolean(item.checked)));
    button.addEventListener("pointermove", () => { if (document.activeElement !== button) button.focus(); });
    button.addEventListener("click", () => {
      closeMenu(true);
      item.run();
    });
    node.append(button);
  }
  node.addEventListener("keydown", (event) => {
    const buttons = [...node.querySelectorAll("button:not(:disabled)")];
    const i = buttons.indexOf(document.activeElement);
    const to = {ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: buttons.length - 1}[event.key];
    if (to !== undefined) {
      event.preventDefault();
      // 项多、菜单在自己滚的时候：移到的那项滚进看得见的地方，只滚到刚好露出来（focus 自带的滚动不用：各浏览器放的位置不一样）
      const next = buttons[(to + buttons.length) % buttons.length];
      next?.focus({preventScroll: true});
      next?.scrollIntoView({block: "nearest"});
    } else if (event.key === "Escape" || event.key === "Tab") {
      if (event.key === "Escape") event.preventDefault();
      closeMenu(true);  // Tab：焦点先回原处，再照常往后走
    }
  });
  document.body.append(node);
  const rect = node.getBoundingClientRect();
  node.style.left = `${Math.max(4, Math.min(x, innerWidth - rect.width - 4))}px`;
  const top = above !== null && y + rect.height + 4 > innerHeight ? above - rect.height - 4 : y;
  node.style.top = `${Math.max(4, Math.min(top, innerHeight - rect.height - 4))}px`;
  menu = {node, trigger, back: from ?? document.activeElement};
  trigger?.setAttribute("aria-expanded", "true");
  document.addEventListener("pointerdown", outside, true);
  addEventListener("blur", away);
  addEventListener("resize", away);
  node.querySelector("button:not(:disabled)")?.focus();
}

export function closeMenu(restore = false) {
  if (!menu) return;
  const {node, trigger, back} = menu;
  menu = null;
  document.removeEventListener("pointerdown", outside, true);
  removeEventListener("blur", away);
  removeEventListener("resize", away);
  node.remove();
  trigger?.setAttribute("aria-expanded", "false");
  if (restore && back?.isConnected) back.focus();
}
