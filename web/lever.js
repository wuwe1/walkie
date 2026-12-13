// 挂断拨杆的判定。人说话时会顺手点屏幕，点按式的挂断键很容易误触，所以挂断要一个点按做不出来的动作：
// 按住拨杆向右拖过行程的 COMMIT（92%）再松手。点按、中途松手、系统拿走触摸、第二根手指都让它弹回原位。
// 键盘用右方向键分 KEY_STEPS 步拨到底。
//
// 这里只有纯函数，不碰 DOM：call.js 把 pointer、触摸、键盘事件翻译成下面的 event 交给 step()，再按返回的 state 画。
export const COMMIT = 0.92;
export const KEY_STEPS = 3;

/** 拨杆在起点、没人拖着。x：离起点多少 px；pointer：正拖着它的 pointerId；grab：按下时手指在拨杆上的位置。 */
export const REST = Object.freeze({ x: 0, pointer: null, grab: 0 });

const KEYS = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 };

/** 拨到这里松手就挂断。 */
export const committed = (x, max) => max > 0 && x >= max * COMMIT;

/** 这个键拨杆管不管（管的话 call.js 要 preventDefault）。 */
export const isLeverKey = (key) => key in KEYS;

const clamp = (x, max) => Math.min(Math.max(x, 0), Math.max(max, 0));

/**
 * @param {{x: number, pointer: number|null, grab: number}} state
 * @param {{type: "down", id: number, x: number, primary: boolean, button: number}
 *   | {type: "move", id: number, x: number}
 *   | {type: "up", id: number}
 *   | {type: "cancel"}
 *   | {type: "key", key: string}} ev  x 是 clientX；cancel：pointercancel、第二根手指、页面藏起来
 * @param {number} max 拨杆能走的行程（px）
 * @returns {{state: typeof REST, fire: boolean}} fire：这一下挂断了
 */
export function step(state, ev, max) {
  const stay = { state, fire: false };
  switch (ev.type) {
    case "down":
      // 拖着的时候又按下一根手指：多半是捏合或握持时碰到，作废这次拖动
      if (state.pointer !== null) return { state: REST, fire: false };
      if (!ev.primary || ev.button !== 0) return stay;
      return { state: { x: state.x, pointer: ev.id, grab: ev.x - state.x }, fire: false };
    case "move":
      if (ev.id !== state.pointer) return stay;
      return { state: { ...state, x: clamp(ev.x - state.grab, max) }, fire: false };
    case "up":
      if (ev.id !== state.pointer) return stay;
      return { state: REST, fire: committed(state.x, max) };
    case "cancel":
      return { state: REST, fire: false };
    case "key": {
      if (state.pointer !== null || !isLeverKey(ev.key)) return stay;
      const x = clamp(state.x + (KEYS[ev.key] * max) / KEY_STEPS, max);
      if (committed(x, max)) return { state: REST, fire: true };
      return { state: { ...state, x }, fire: false };
    }
    default:
      return stay;
  }
}

/** 拨杆上方的提示。 */
export function hint(state, max) {
  if (committed(state.x, max)) return "松手挂断";
  return state.x > 0 ? "继续向右拨" : "向右拨到底";
}
