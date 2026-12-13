// 控制消息：MessageFrame 里的一个 JSON 对象。约定在 protocol/control.json，App 的 Control.swift 是同一份。

/** 页面 → 服务端。 */
export const ping = (ms) => ({ ping: ms }); // 毫秒时间戳，服务端原样回 pong
export const gate = (muted) => ({ gate: muted ? "muted" : "open" });
export const HANGUP = { hangup: true }; // 不然服务端当成断线，要等宽限期过了才告诉 agent 挂断了

/**
 * 服务端 → 页面：心跳的回音、在录音、听完的一轮、要念的一句、任务列表。一条消息里可能有几个键，都认；类型不对的不认。
 * 任务列表（tasks）页面现在不显示，认出来只为和 App 守同一份约定。
 */
export function readControl(msg) {
  const out = {};
  if (typeof msg.pong === "number") out.pong = msg.pong;
  if (msg.recording === true) out.recording = true;
  if (typeof msg.heard === "string") out.heard = msg.heard;
  if (typeof msg.say === "string") out.say = msg.say;
  if (Array.isArray(msg.tasks)) {
    const ok = (t) => t && ["id", "title", "state"].every((k) => typeof t[k] === "string");
    out.tasks = msg.tasks.filter(ok).map(({ id, title, state }) => ({ id, title, state }));
  }
  return out;
}
