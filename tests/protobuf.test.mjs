// 通话页的 protobuf 编解码和 protobuf_vectors.json 对得上（那份字节由 test_protobuf.py 对照 Pipecat）
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { decode, encodeAudio, encodeMessage, FIELD } from "../src/walkie/web/protobuf.js";

const V = JSON.parse(readFileSync(new URL("./protobuf_vectors.json", import.meta.url)));
const bytes = (hex) => Uint8Array.from(hex.match(/../g), (h) => parseInt(h, 16));
const hex = (u8) => Buffer.from(u8).toString("hex");

test("字段号和 Pipecat 的一致", () => {
  assert.deepEqual(FIELD, V.fields);
});

test("上行：编出来的字节和约定一致", () => {
  const a = V.upstream.audio;
  assert.equal(hex(encodeAudio(Int16Array.from(a.pcm), a.sample_rate, a.num_channels)), a.hex);
  assert.equal(hex(encodeMessage(V.upstream.message.data)), V.upstream.message.hex);
});

test("上行：Int16Array 是别的 buffer 的一段也照样编", () => {
  const a = V.upstream.audio;
  const big = new Int16Array(a.pcm.length + 3);
  big.set(a.pcm, 3);
  assert.equal(hex(encodeAudio(big.subarray(3), a.sample_rate, a.num_channels)), a.hex);
});

test("下行：音频（跳过 id、name）", () => {
  const a = V.downstream.audio;
  const f = decode(bytes(a.hex));
  assert.equal(f.type, "audio");
  assert.deepEqual(Array.from(f.pcm), a.pcm);
  assert.equal(f.sampleRate, a.sample_rate);
  assert.equal(f.numChannels, a.num_channels);
});

test("下行：音频字节不按 2 对齐也能解", () => {
  const raw = bytes(V.downstream.audio.hex);
  const shifted = new Uint8Array(raw.length + 1);
  shifted.set(raw, 1);
  assert.deepEqual(Array.from(decode(shifted.subarray(1)).pcm), V.downstream.audio.pcm);
});

test("下行：打断和消息", () => {
  assert.deepEqual(decode(bytes(V.downstream.interruption.hex)), { type: "interruption" });
  assert.deepEqual(decode(bytes(V.downstream.message.hex)), { type: "message", data: V.downstream.message.data });
  assert.deepEqual(decode(bytes("2a00")), { type: "interruption" });
});

test("下行：认不出的帧不报错", () => {
  assert.equal(decode(bytes("0a00")).type, "other"); // Frame.text
});

test("截断的帧报错，不静默给出半帧", () => {
  const raw = bytes(V.downstream.audio.hex);
  assert.throws(() => decode(raw.subarray(0, raw.length - 3)));
});
