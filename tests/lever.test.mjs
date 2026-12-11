// 挂断拨杆：人说话时会顺手点屏幕，点按式的挂断键很容易误触。这里钉住：点按不算，拖过 92% 再松手才算，其余一律弹回。
import assert from "node:assert/strict";
import { test } from "node:test";
import { COMMIT, KEY_STEPS, REST, committed, hint, step } from "../src/walkie/web/lever.js";

const MAX = 266; // 390pt 宽的 iPhone 上的行程
const X0 = 40; // 按下时手指的 clientX

/** 依次喂事件，返回最后的 state 和挂断了几次。 */
function run(events, state = REST, max = MAX) {
  let fired = 0;
  for (const ev of events) {
    const r = step(state, ev, max);
    state = r.state;
    if (r.fire) fired += 1;
  }
  return { state, fired };
}
const down = (id = 1, x = X0, more = {}) => ({ type: "down", id, x, primary: true, button: 0, ...more });
const move = (dx, id = 1) => ({ type: "move", id, x: X0 + dx });
const up = (id = 1) => ({ type: "up", id });

test("点一下不挂断，连点也不挂断", () => {
  assert.equal(run([down(), up()]).fired, 0);
  const taps = Array.from({ length: 10 }, (_, i) => [down(i), up(i)]).flat();
  const { state, fired } = run(taps);
  assert.equal(fired, 0);
  assert.deepEqual(state, REST);
});

test("拖过 92% 再松手才挂断，只挂一次", () => {
  const { fired, state } = run([down(), move(MAX * 0.5), move(MAX * COMMIT), up(), up()]);
  assert.equal(fired, 1);
  assert.deepEqual(state, REST);
});

test("拖到不够 92% 就松手：弹回，不挂断", () => {
  let r = step(REST, down(), MAX);
  r = step(r.state, move(MAX * COMMIT - 1), MAX);
  assert.equal(hint(r.state, MAX), "继续向右拨");
  r = step(r.state, up(), MAX);
  assert.equal(r.fire, false);
  assert.deepEqual(r.state, REST);
});

test("拖过 92% 又拖回来再松手：不挂断", () => {
  assert.equal(run([down(), move(MAX), move(MAX * 0.5), up()]).fired, 0);
});

test("到位以后提示松手；拖出行程也只停在终点", () => {
  const { state } = run([down(), move(MAX * 3)]);
  assert.equal(state.x, MAX);
  assert.equal(hint(state, MAX), "松手挂断");
  assert.equal(hint(REST, MAX), "向右拨到底");
});

test("到位后被系统拿走（pointercancel）：弹回，不挂断", () => {
  const { state, fired } = run([down(), move(MAX), { type: "cancel" }, up()]);
  assert.equal(fired, 0);
  assert.deepEqual(state, REST);
});

test("拖着的时候又按下第二根手指：作废，之后松手也不挂断", () => {
  const { state, fired } = run([down(1), move(MAX, 1), down(2), up(1), up(2)]);
  assert.equal(fired, 0);
  assert.deepEqual(state, REST);
});

test("不是主指针、不是左键，或者别的指针在动：不理", () => {
  assert.deepEqual(run([down(1, X0, { primary: false }), move(MAX, 1), up(1)]), { state: REST, fired: 0 });
  assert.deepEqual(run([down(1, X0, { button: 2 }), move(MAX, 1), up(1)]), { state: REST, fired: 0 });
  const { state, fired } = run([down(1), move(MAX, 7), up(7)]);
  assert.equal(fired, 0);
  assert.equal(state.x, 0); // 7 号指针的 move 和 up 都没算
});

test("按下的位置不会让拨杆跳：拖动量才算行程", () => {
  const { state } = run([down(1, 200), { type: "move", id: 1, x: 210 }]);
  assert.equal(state.x, 10);
});

test("键盘：右方向键分 3 步拨到底，第 3 步挂断；左方向键往回拨", () => {
  const right = { type: "key", key: "ArrowRight" };
  let r = run(Array(KEY_STEPS - 1).fill(right));
  assert.equal(r.fired, 0);
  assert.ok(!committed(r.state.x, MAX));
  r = run([{ type: "key", key: "ArrowLeft" }, right, right], r.state);
  assert.equal(r.fired, 1);
  assert.deepEqual(r.state, REST);
});

test("键盘：别的键（空格、回车）不动拨杆；拖着的时候按键也不算", () => {
  assert.deepEqual(run([" ", "Enter", "Tab"].map((key) => ({ type: "key", key }))), { state: REST, fired: 0 });
  const { fired } = run([down(), ...Array(KEY_STEPS).fill({ type: "key", key: "ArrowRight" }), up()]);
  assert.equal(fired, 0);
});

test("行程为 0（还没排版好）时怎么拖都不挂断", () => {
  assert.equal(run([down(), move(500), up()], REST, 0).fired, 0);
});
