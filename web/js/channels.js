// 视频号页：贴分享链接，用元宝解析后下载（见 wechat_yuanbao）；下载记录里一起显示元宝在微信里给的总结。
// 元宝登录在「设置 → 账号」（settings.js），这里没登录时只提示一句
import {byId, el, toast, api, changed, webUrl, foldToggle, isLong} from "./core.js";

let channelsTimer = 0;

export async function loadChannels() {
  clearTimeout(channelsTimer);
  let data;
  try {
    data = await api("channels");
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  renderChannels(data);
  if (location.hash === "#channels" && data.jobs.some((j) => j.state === "排队" || j.state === "进行中")) {
    channelsTimer = setTimeout(loadChannels, 2000);
  }
}

// 离开视频号页：还在等的下一次刷新不要了
export function leaveChannels() {
  clearTimeout(channelsTimer);
}

export function renderChannels(data) {
  const {logged_in: loggedIn, expired} = data.yuanbao;
  const hint = byId("channels-login");
  hint.hidden = loggedIn && !expired;
  if (!hint.hidden && changed("channels-login", expired)) {
    const go = el("a", "", "设置 → 账号");
    go.href = "#settings/account";
    hint.replaceChildren(expired ? "元宝登录过期了，下载会停下：到「" : "下载要先登录元宝：到「", go, expired ? "」重新登录。" : "」登录。");
  }
  byId("channels-dir").textContent = data.out_dir;
  if (!changed("channels", [data.jobs, data.items])) return;
  const rows = data.jobs.filter((j) => j.state !== "完成").map(jobRow).concat(data.items.map(channelRow));
  byId("channels-list").replaceChildren(...rows);
  byId("channels-empty").hidden = rows.length > 0;
}

function jobRow(job) {
  const li = el("li", "channel-job");
  li.dataset.state = job.state;
  const pct = job.total ? `${Math.round((job.done / job.total) * 100)}%` : "";
  const what = job.state === "进行中" ? [job.stage, pct].filter(Boolean).join(" ") : job.state;
  li.append(el("span", "", `weixin.qq.com/sph/${job.id}`), el("span", "quiet", what + (job.error ? `：${job.error}` : "")));
  return li;
}

function channelRow(item) {
  const li = el("li", "channel");
  const src = (v) => `/api/media?k=channels&p=${encodeURIComponent(item.folder)}&v=${v}`;
  const head = el("div", "meta");
  head.append(el("b", "", item.author || "视频号"));
  if (item.create_time) head.append(new Date(item.create_time * 1000).toLocaleDateString("zh-CN"));
  li.append(head);
  if (item.description) li.append(el("p", "body", item.description));
  if (item.video) {
    const video = el("video", "channel-video");
    Object.assign(video, {controls: true, preload: "none", playsInline: true});
    if (item.cover) video.poster = src("thumb");
    video.src = src("full");
    li.append(video);
  }
  if (item.summary) li.append(summaryNode(item));
  const actions = el("div", "channel-actions");
  const reveal = el("button", "btn link", "在访达中显示");
  reveal.type = "button";
  reveal.addEventListener("click", () => api("channels-reveal", {folder: item.folder}).catch((e) => toast(e.message, "error")));
  actions.append(reveal);
  const url = webUrl(item.share_url);
  if (url) {
    const link = el("a", "btn link", "原视频号链接");
    Object.assign(link, {href: url, target: "_blank", rel: "noopener noreferrer"});
    actions.append(link);
  }
  li.append(actions);
  return li;
}

// 元宝对这条视频的回答（收件箱里配上的）：长的收起成几行、可展开。一条回答带几个视频时，几个视频下是同一段
function summaryNode(item) {
  const wrap = el("div", "yb");
  const head = el("div", "yb-head");
  head.append(el("span", "yb-label", "元宝总结"));
  wrap.append(head, el("p", "yb-answer", item.summary));
  if (isLong(item.summary, 90, 3)) wrap.append(foldToggle(wrap, "ch:" + item.folder, "yb-toggle", ["展开", "收起"]));
  else wrap.dataset.open = "true";
  return wrap;
}

export function init() {
  byId("channels-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = byId("channels-input");
    try {
      const r = await api("channels-add", {text: input.value});
      toast(r.added ? `排进队了 ${r.added} 条` : "这些已经在队里了");
      input.value = "";
      loadChannels();
    } catch (error) {
      toast(error.message, "error");
    }
  });
}
