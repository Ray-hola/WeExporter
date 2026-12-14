// 设置：目的地（监控组里勾选发到哪儿）——列表、测试、删除、添加对话框、webhook 密钥对话框
import {byId, el, toast, api, changed, state, groups, render, setLocal} from "./core.js";

export const destKind = (d) => (d.type === "qianshao" ? "前哨" : "webhook") + " · " + (d.content === "links" ? "文章链接" : "JSON");

// 组设置（group-editor.js）也要知道：列表变了、添加成功后，通过 init(hooks) 传进来的回调通知它（app.js 接线）
//   hooks.listChanged()    目的地列表重画时（编辑器里的勾选框跟着重画）
//   hooks.added(id)        新目的地添加成功、列表已刷新之后（从监控组里加的，顺手勾上）
let hooks = {listChanged() {}, added(id) {}};

export function renderDestinations() {
  const list = state.view.destinations ?? [];
  byId("dest-empty").hidden = list.length > 0;
  const users = (d) => groups().filter((g) => g.destinations.includes(d.id)).map((g) => g.name);
  if (!changed("dests", [list, list.map(users)])) return;
  hooks.listChanged();
  byId("dest-list").replaceChildren(...list.map((d) => {
    const li = el("li", "dest");
    const head = el("div", "dest-head");
    head.append(el("strong", "", d.name), el("span", "dest-kind", destKind(d)));
    const actions = el("div", "dest-actions");
    const test = el("button", "btn small", "测试");
    test.type = "button";
    test.setAttribute("aria-label", `测试「${d.name}」`);
    test.addEventListener("click", () => testDest(d, test));
    const del = el("button", "btn small danger", "删除");
    del.type = "button";
    del.setAttribute("aria-label", `删除「${d.name}」`);
    del.addEventListener("click", () => deleteDest(d));
    actions.append(test, del);
    head.append(actions);

    const url = el("div", "dest-url", d.url);
    url.title = d.url;
    const last = el("div", "dest-last");
    last.append(el("i"));
    if (d.last) {
      last.dataset.ok = String(d.last.ok);
      last.append(`${d.last.detail} · ${d.last.time.slice(-8)}`);
    } else {
      last.append("还没有投递");
    }
    const used = users(d);
    li.append(head, url, last, el("div", "dest-used", used.length ? `监控组：${used.join("、")}` : "还没有监控组发到这里"));
    return li;
  }));
}

async function refreshDestinations() {
  const data = await api("destinations");
  setLocal("destinations", data.destinations);
  render();
}

async function testDest(d, button) {
  button.disabled = true;
  try {
    const r = await api("destination-test", {id: d.id});
    toast(r.ok ? `「${d.name}」测试成功：${r.detail}` : `「${d.name}」测试失败：${r.detail}`, r.ok ? "" : "error");
    await refreshDestinations();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function deleteDest(d) {
  if (!window.confirm(`删除目的地「${d.name}」？用到它的监控组不再发给它。`)) return;
  try {
    await api("destination-delete", {id: d.id});
    await refreshDestinations();
    toast("已删除。");
  } catch (error) {
    toast(error.message, "error");
  }
}

const destDialog = byId("dest-dialog");
const destForm = byId("dest-form");

function syncDestForm() {
  const qianshao = destForm.elements.type.value === "qianshao";
  byId("dest-url-label").textContent = qianshao ? "前哨网关地址" : "webhook 地址";
  byId("dest-url").placeholder = qianshao ? "https://ingest.example.org" : "https://your-bot.example/wechat";
  byId("dest-bearer-field").hidden = qianshao;
  byId("dest-password-field").hidden = !qianshao;
  // 前哨只收文章链接
  for (const radio of destForm.elements.content) {
    radio.disabled = qianshao && radio.value !== "links";
    if (qianshao) radio.checked = radio.value === "links";
  }
}

function openDestDialog() {
  destForm.reset();
  syncDestForm();
  byId("dest-error").hidden = true;
  destDialog.showModal();
}

export function init(callbacks) {
  hooks = callbacks;
  for (const radio of destForm.elements.type) radio.addEventListener("change", syncDestForm);
  byId("dest-open").addEventListener("click", openDestDialog);
  byId("g-dest-add").addEventListener("click", openDestDialog);
  byId("dest-cancel").addEventListener("click", () => destDialog.close());

  destForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = Object.fromEntries(new FormData(destForm));
    payload.content = destForm.elements.content.value;
    const submit = byId("dest-add");
    submit.disabled = true;
    byId("dest-error").hidden = true;
    try {
      const r = await api("destination-add", payload);
      destDialog.close();
      await refreshDestinations();
      hooks.added(r.id);
      if (r.secret) {
        byId("secret-value").value = r.secret;
        byId("secret-dialog").showModal();
      } else {
        toast("已添加。");
      }
    } catch (error) {
      byId("dest-error").textContent = error.message;
      byId("dest-error").hidden = false;
    } finally {
      submit.disabled = false;
    }
  });

  byId("secret-copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(byId("secret-value").value);
      byId("secret-copy").textContent = "已复制";
    } catch {
      byId("secret-value").select();
    }
  });
  byId("secret-dialog").addEventListener("close", () => {
    byId("secret-value").value = "";
    byId("secret-copy").textContent = "复制";
  });
}
