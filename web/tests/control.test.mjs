// 通话页的控制消息和 protocol/control.json 对得上（服务端由 server/tests 对照，App 由 ios/WalkieTests 对照）
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { gate, HANGUP, ping, readControl } from "../control.js";

const C = JSON.parse(readFileSync(new URL("../../protocol/control.json", import.meta.url)));

test("上行：发的 JSON 和约定一字不差", () => {
  const up = C.upstream;
  assert.equal(JSON.stringify(ping(JSON.parse(up.ping).ping)), up.ping); // encodeMessage 发的就是 JSON.stringify
  assert.equal(JSON.stringify(gate(true)), up.muted);
  assert.equal(JSON.stringify(gate(false)), up.open);
  assert.equal(JSON.stringify(HANGUP), up.hangup);
});

test("下行：认出的和约定一致，类型不对的不认", () => {
  for (const { json, reads } of C.downstream) assert.deepEqual(readControl(JSON.parse(json)), reads, json);
});
