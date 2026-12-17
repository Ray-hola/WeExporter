// 看到即已读：一条消息露出一半以上并连续停留 dwellMs 才算看到；看到的 id 攒 batchMs 一起报，不逐条请求。
// createSeenTracker 不碰 DOM、计时器可注入（单测用手动推进的假的）；watchSeen 是 IntersectionObserver 的薄薄一层，由页面检查覆盖。

// isActive：窗口在前台才标已读。满了 dwellMs 时不在前台的先记着，resume()（回到前台）时再报。
// 同一个 id 在 reset()（换会话）之前只报一次，所以轮询重绘复用元素、visible 重复来也不怕。
export function createSeenTracker({dwellMs = 1000, batchMs = 300, isActive, onSeen, setTimer = setTimeout, clearTimer = clearTimeout}) {
  const dwelling = new Map();   // id → 计时器：露出中，还没满 dwellMs
  const parked = new Set();     // 满了 dwellMs 但窗口不在前台，等 resume()
  const taken = new Set();      // 已经排进攒批（或报过）的 id
  let queue = [];               // 攒批中，按看到的先后
  let flushTimer = null;

  const flush = () => {
    flushTimer = null;
    const ids = queue;
    queue = [];
    onSeen(ids);
  };
  const take = (id) => {
    taken.add(id);
    queue.push(id);
    if (flushTimer === null) flushTimer = setTimer(flush, batchMs);
  };

  return {
    visible(id) {
      if (taken.has(id) || parked.has(id) || dwelling.has(id)) return;   // 已经在数、在等、报过：不重数
      dwelling.set(id, setTimer(() => {
        dwelling.delete(id);
        if (isActive()) take(id);
        else parked.add(id);
      }, dwellMs));
    },
    hidden(id) {
      if (dwelling.has(id)) clearTimer(dwelling.get(id));
      dwelling.delete(id);
      parked.delete(id);   // 排进攒批的已经算数，不收回
    },
    resume() {
      if (!isActive()) return;
      for (const id of parked) take(id);
      parked.clear();
    },
    // 本地刚把这几条主动标成未读（右键「标为未读」）：到 reset() 为止当作报过了，别因为它们还露在眼前又被标回已读
    hold(ids) {
      for (const id of ids) {
        if (dwelling.has(id)) clearTimer(dwelling.get(id));
        dwelling.delete(id);
        parked.delete(id);
        taken.add(id);
      }
    },
    // 换会话：丢掉没满的、还没发出的，已报的清零
    reset() {
      for (const timer of dwelling.values()) clearTimer(timer);
      if (flushTimer !== null) clearTimer(flushTimer);
      dwelling.clear();
      parked.clear();
      taken.clear();
      queue = [];
      flushTimer = null;
    },
  };
}

// 「露出」：块有一半以上在视野里；比屏幕还高的块永远到不了一半，所以露出的部分占满半屏也算。
// ratio：露出的比例；visibleHeight：露出部分的高；rootHeight：滚动容器的高（读不到按 0，只剩「一半以上」这一条）
export function isSeenEnough({ratio, visibleHeight, rootHeight}) {
  return ratio >= 0.5 || (rootHeight > 0 && visibleHeight >= rootHeight * 0.5);
}

// IntersectionObserver 只在越过阈值时回调。高块的露出比例很小（10 倍屏高的块占满半屏才 0.05），
// 要靠细密的阈值才会在半屏那一刻被叫到
export const SEEN_THRESHOLDS = Array.from({length: 51}, (_, i) => i / 50);

// root：消息流的滚动容器。元素的 data-ids 是空格分开的消息 id（一个块可以有几条），整块一起 visible / hidden；
// 只管 data-unread="true" 的块。块在轮询里是原地复用的，ids 和未读状态会变，所以每次 observe 都按现在的重新对一遍。
export function watchSeen(root, tracker) {
  const watched = new Map();   // 在观察的块 → 现在是不是露出一半以上
  const idsOf = (el) => (el.dataset.ids ?? "").split(" ").filter(Boolean);
  const sync = (el) => {
    const on = watched.get(el) === true && el.dataset.unread === "true";
    for (const id of idsOf(el)) on ? tracker.visible(id) : tracker.hidden(id);
  };
  // 只在越过阈值时回调，isIntersecting 掉到一半以下后仍为真，得自己按比例和高度判
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (!watched.has(e.target)) continue;   // unobserve 之前排进队的
      watched.set(e.target, isSeenEnough({
        ratio: e.intersectionRatio,
        visibleHeight: e.intersectionRect.height,
        rootHeight: e.rootBounds?.height ?? 0,
      }));
      sync(e.target);
    }
  }, {root, threshold: SEEN_THRESHOLDS});
  const unobserve = (el) => {
    io.unobserve(el);
    watched.delete(el);
    sync(el);   // 不再观察了，它的 id 当作挪开
  };
  return {
    observe(el) {
      if (el.dataset.unread !== "true") return unobserve(el);   // 复用的块已经读过了
      if (!watched.has(el)) {
        watched.set(el, false);
        io.observe(el);
      }
      sync(el);   // 它露着的时候 ids 多了几条：补上
    },
    unobserve,
    disconnect() {
      for (const el of [...watched.keys()]) unobserve(el);
      io.disconnect();
    },
  };
}
