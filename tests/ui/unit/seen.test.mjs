// 看到即已读：露出满 1 秒才算看到，看到的攒 300ms 一起报。计时器用手动推进的假的，不真等
import {test} from "node:test";
import assert from "node:assert/strict";
import {createSeenTracker, isSeenEnough, SEEN_THRESHOLDS} from "../../../web/js/seen.js";

// 按时间推进的小调度器：计时器编号从 0 起（浏览器不会给 0），顺带查实现有没有把 0 当成「没有计时器」
function makeClock() {
  let now = 0;
  let next = 0;
  const timers = new Map();   // 编号 → {at, fn}
  return {
    setTimer(fn, ms) {
      timers.set(next, {at: now + ms, fn});
      return next++;
    },
    clearTimer(id) { timers.delete(id); },
    advance(ms) {
      const end = now + ms;
      for (;;) {   // 一个个跑到点的，回调里新排的也跑
        const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0];
        if (!due) break;
        timers.delete(due[0]);
        now = due[1].at;
        due[1].fn();
      }
      now = end;
    },
    get pending() { return timers.size; },
  };
}

function setup(over = {}) {
  const clock = makeClock();
  const calls = [];
  const env = {active: true};
  const tracker = createSeenTracker({
    isActive: () => env.active,
    onSeen: (ids) => calls.push(ids),
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    ...over,
  });
  return {clock, calls, env, tracker};
}

test("露出满 1000ms 就报，攒批满 300ms 才发出", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(1000);
  assert.deepEqual(calls, []);   // 满了，还在攒批
  clock.advance(299);
  assert.deepEqual(calls, []);
  clock.advance(1);
  assert.deepEqual(calls, [["a"]]);
});

test("999ms 就挪开：不报", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(999);
  tracker.hidden("a");
  clock.advance(5000);
  assert.deepEqual(calls, []);
  assert.equal(clock.pending, 0);
});

test("挪开再露出：从头数 1 秒", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(600);
  tracker.hidden("a");
  tracker.visible("a");
  clock.advance(600);   // 重新露出后才 600ms
  clock.advance(300);
  assert.deepEqual(calls, []);
  clock.advance(100);   // 满 1000ms
  clock.advance(300);
  assert.deepEqual(calls, [["a"]]);
});

test("露出期间又 visible 一次：不重数", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(500);
  tracker.visible("a");
  clock.advance(500);
  clock.advance(300);
  assert.deepEqual(calls, [["a"]]);
  clock.advance(5000);   // 没有留下第二个计时器
  assert.deepEqual(calls, [["a"]]);
});

test("同一个 id visible 两次（轮询重绘复用元素）：只报一次", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(1300);
  assert.deepEqual(calls, [["a"]]);
  tracker.visible("a");   // 已经报过
  clock.advance(5000);
  tracker.hidden("a");
  tracker.visible("a");
  clock.advance(5000);
  assert.deepEqual(calls, [["a"]]);
});

test("满 1 秒、攒批还没发出时再 visible：不重复", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(1000);
  tracker.visible("a");
  clock.advance(5000);
  assert.deepEqual(calls, [["a"]]);
});

test("reset() 之后同一个 id 再露出满 1 秒：再报", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(1300);
  tracker.reset();
  tracker.visible("a");
  clock.advance(1300);
  assert.deepEqual(calls, [["a"], ["a"]]);
});

test("reset() 丢掉没满 1 秒的、还在攒批的，并清掉所有计时器", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(1000);    // a 满了，在攒批
  tracker.visible("b");   // b 还没满
  tracker.reset();
  assert.equal(clock.pending, 0);
  clock.advance(5000);
  assert.deepEqual(calls, []);
  // 上一个会话丢掉的 a 不能混进新会话的这一批
  tracker.visible("c");
  clock.advance(1300);
  assert.deepEqual(calls, [["c"]]);
});

test("三条同时露出：一次 onSeen 带三个 id", () => {
  const {clock, calls, tracker} = setup();
  for (const id of ["a", "b", "c"]) tracker.visible(id);
  clock.advance(1300);
  assert.deepEqual(calls, [["a", "b", "c"]]);
});

test("陆续露出、落在同一个攒批窗口里的：一起发；窗口外的下一批", () => {
  const {clock, calls, tracker} = setup();
  tracker.visible("a");
  clock.advance(100);
  tracker.visible("b");
  clock.advance(100);
  tracker.visible("c");
  clock.advance(1100);   // 到 1300：a 在 1000 满，攒批窗口 1000–1300；b、c 在 1100、1200 满，进同一批
  assert.deepEqual(calls, [["a", "b", "c"]]);
  tracker.visible("d");
  clock.advance(1300);
  assert.deepEqual(calls, [["a", "b", "c"], ["d"]]);
});

test("窗口不在前台：满 1 秒不报，resume() 后报", () => {
  const {clock, calls, env, tracker} = setup();
  env.active = false;
  tracker.visible("a");
  clock.advance(5000);
  assert.deepEqual(calls, []);
  tracker.resume();   // 还不在前台：继续等
  clock.advance(5000);
  assert.deepEqual(calls, []);
  env.active = true;
  tracker.resume();
  clock.advance(300);
  assert.deepEqual(calls, [["a"]]);
  tracker.resume();   // 报过的不再报
  clock.advance(5000);
  assert.deepEqual(calls, [["a"]]);
});

test("窗口不在前台时满了、resume() 前已经挪开：不报", () => {
  const {clock, calls, env, tracker} = setup();
  env.active = false;
  tracker.visible("a");
  tracker.visible("b");
  clock.advance(1000);
  tracker.hidden("a");
  env.active = true;
  tracker.resume();
  clock.advance(300);
  assert.deepEqual(calls, [["b"]]);
});

test("reset() 清掉等 resume 的", () => {
  const {clock, calls, env, tracker} = setup();
  env.active = false;
  tracker.visible("a");
  clock.advance(1000);
  tracker.reset();
  env.active = true;
  tracker.resume();
  clock.advance(5000);
  assert.deepEqual(calls, []);
});

test("hold(ids)：本地主动标成未读的，露着也不报（计时中的、等 resume 的都丢掉），reset() 后恢复", () => {
  const {clock, calls, env, tracker} = setup();
  tracker.visible("a");
  clock.advance(500);
  tracker.hold(["a", "b"]);   // a 在数、b 还没露出
  assert.equal(clock.pending, 0);
  tracker.visible("a");
  tracker.visible("b");
  clock.advance(5000);
  assert.deepEqual(calls, []);
  env.active = false;
  tracker.visible("c");
  clock.advance(1000);        // c 满了在等 resume
  tracker.hold(["c"]);
  env.active = true;
  tracker.resume();
  clock.advance(5000);
  assert.deepEqual(calls, []);
  tracker.reset();
  tracker.visible("a");
  clock.advance(1300);
  assert.deepEqual(calls, [["a"]]);
});

test("dwellMs、batchMs 可以改", () => {
  const {clock, calls, tracker} = setup({dwellMs: 200, batchMs: 50});
  tracker.visible("a");
  clock.advance(249);
  assert.deepEqual(calls, []);
  clock.advance(1);
  assert.deepEqual(calls, [["a"]]);
});

// ---------- 「露出」的判定：一半以上，或者高块占满半屏 ----------
const enough = (ratio, visibleHeight, rootHeight) => isSeenEnough({ratio, visibleHeight, rootHeight});

test("isSeenEnough：普通块露出一半以上才算，恰好一半算", () => {
  assert.equal(enough(0.5, 50, 600), true);     // 100px 的块露 50px
  assert.equal(enough(0.49, 49, 600), false);
  assert.equal(enough(1, 100, 600), true);
});

test("isSeenEnough：比屏幕还高的块，露出的部分占满半屏就算", () => {
  // 3000px 高的块、600px 高的视口：比例最多 0.2，到不了 0.5
  assert.equal(enough(0.1, 300, 600), true);    // 恰好半屏
  assert.equal(enough(0.0997, 299, 600), false);
  assert.equal(enough(0.2, 600, 600), true);    // 占满一屏
});

test("isSeenEnough：没露出、视口高度读不到时，高块那条不算（0 >= 0 不能当成立）", () => {
  assert.equal(enough(0, 0, 600), false);
  assert.equal(enough(0, 0, 0), false);
  assert.equal(enough(0.3, 100, 0), false);
});

test("SEEN_THRESHOLDS：从 0 到 1 递增、含 0.5，间隔够细（块最高到 10 倍屏高时仍会越过半屏那一档）", () => {
  const t = SEEN_THRESHOLDS;
  assert.equal(t[0], 0);
  assert.equal(t.at(-1), 1);
  assert.ok(t.includes(0.5));
  for (let i = 1; i < t.length; i++) assert.ok(t[i] > t[i - 1] && t[i] - t[i - 1] <= 0.05, `第 ${i} 档`);
});
