// 播放用的 jitter buffer（vendored unmute worklet）在 AudioWorklet 之外跑一遍，钉住本地改的两处：
// 真欠载（播到一半没数据了）要加大缓冲并重新攒；一轮末尾的静音不加大缓冲，但下一轮照样先攒够再播。
import assert from "node:assert/strict";
import { test } from "node:test";

const RATE = 24000;
const QUANTUM = 128;
let Processor;
globalThis.sampleRate = RATE;
globalThis.currentFrame = 0;
globalThis.AudioWorkletProcessor = class {
  constructor() {
    this.port = { postMessage() {}, onmessage: null };
  }
};
globalThis.registerProcessor = (_name, cls) => (Processor = cls);
await import("../src/walkie/web/audio-output-processor.js");

const ms = (n) => Math.round((n * RATE) / 1000);
const push = (p, samples, value) => p.port.onmessage({ data: { frame: new Float32Array(samples).fill(value) } });
const pull = (p) => {
  const out = new Float32Array(QUANTUM);
  p.process([], [[out]]);
  return out;
};
const loud = (out) => out.some((x) => Math.abs(x) > 1e-4);

test("攒够 80ms 再加 10ms 才开始放", () => {
  const p = new Processor();
  push(p, ms(60), 0.5);
  assert.equal(loud(pull(p)), false);
  push(p, ms(40), 0.5);
  assert.equal(p.started, true);
  let quanta = 0;
  while (!loud(pull(p))) quanta += 1;
  assert.equal(quanta, Math.ceil(ms(10) / QUANTUM)); // 先等 partial buffer（10ms）
});

test("播到一半没数据：加大缓冲，重新攒", () => {
  const p = new Processor();
  const partial = p.partialBufferSamples;
  push(p, ms(100), 0.5);
  while (p.currentSamples() > 0) pull(p);
  assert.equal(p.started, false);
  assert.equal(p.partialBufferSamples, partial + ms(5));
});

test("一轮末尾是静音：不加大缓冲，但下一轮也要重新攒", () => {
  const p = new Processor();
  const partial = p.partialBufferSamples;
  push(p, ms(100), 0);
  while (p.currentSamples() > 0) pull(p);
  assert.equal(p.started, false);
  assert.equal(p.partialBufferSamples, partial);
});

test("打断：reset 清空缓冲", () => {
  const p = new Processor();
  push(p, ms(200), 0.5);
  p.port.onmessage({ data: { type: "reset" } });
  assert.equal(p.currentSamples(), 0);
  assert.equal(loud(pull(p)), false);
});
