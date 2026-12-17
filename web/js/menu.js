// 浮层菜单：自己画（不用系统右键菜单），记录页的会话行、「全部组 ▾」、消息共用。
// Esc、点外面、Tab 走开、窗口失焦、改窗口大小都关；↑↓ Home End 换项
import {el} from "./core.js";

let menu = null;  // 开着的：{node, trigger, back}；back 是关掉后焦点回到哪儿

// 开着的菜单是哪个按钮打开的（再点一次那个按钮就关）
export const menuTrigger = () => menu?.trigger ?? null;

// 按在菜单和打开它的按钮以外的地方、窗口失焦、改窗口大小：关掉（只在菜单开着时挂这几个监听）
const outside = (event) => {
  if (menu && !menu.node.contains(event.target) && !menu.trigger?.contains(event.target)) closeMenu();
};
const away = () => closeMenu();

// items 每项 {text, run, role?, checked?}，"-" 是分隔线；x、y 是左上角（视口坐标），放不下往回挪。
// from：关掉后焦点回到哪儿（右键的那一行；Safari 里右键不会把焦点放到链接上，不能靠 document.activeElement）
export function openMenu(items, x, y, {trigger = null, from = trigger, label = ""} = {}) {
  closeMenu();
  const node = el("div", "wx-menu");
  node.setAttribute("role", "menu");
  if (label) node.setAttribute("aria-label", label);
  for (const item of items) {
    if (item === "-") {
      node.append(el("hr"));
      continue;
    }
    const button = el("button", "wx-menu-item", item.text);
    button.type = "button";
    button.tabIndex = -1;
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
    const buttons = [...node.querySelectorAll("button")];
    const i = buttons.indexOf(document.activeElement);
    const to = {ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: buttons.length - 1}[event.key];
    if (to !== undefined) {
      event.preventDefault();
      buttons[(to + buttons.length) % buttons.length].focus();
    } else if (event.key === "Escape" || event.key === "Tab") {
      if (event.key === "Escape") event.preventDefault();
      closeMenu(true);  // Tab：焦点先回原处，再照常往后走
    }
  });
  document.body.append(node);
  const rect = node.getBoundingClientRect();
  node.style.left = `${Math.max(4, Math.min(x, innerWidth - rect.width - 4))}px`;
  node.style.top = `${Math.max(4, Math.min(y, innerHeight - rect.height - 4))}px`;
  menu = {node, trigger, back: from ?? document.activeElement};
  trigger?.setAttribute("aria-expanded", "true");
  document.addEventListener("pointerdown", outside, true);
  addEventListener("blur", away);
  addEventListener("resize", away);
  node.querySelector("button")?.focus();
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
