// 页面和服务端之间的帧：Pipecat 的 ProtobufFrameSerializer（frames.proto）。只用到其中三种，手写编解码，
// 免得为了几个字段引一个 protobuf 库和打包工具。
// 字段号照 Pipecat 1.8.1 的 frames.proto；protocol/protobuf_vectors.json 里有同一份，
// Python 测试拿它对照 pipecat 自己的定义，Node 测试拿它对照这里，Pipecat 一改字段号两边就有一边红。

export const FIELD = {
  frameAudio: 2, // Frame.audio: AudioRawFrame
  frameMessage: 4, // Frame.message: MessageFrame
  frameInterruption: 5, // Frame.interruption: InterruptionFrame
  audioData: 3, // AudioRawFrame.audio
  audioSampleRate: 4, // AudioRawFrame.sample_rate
  audioChannels: 5, // AudioRawFrame.num_channels
  messageData: 1, // MessageFrame.data（JSON 字符串）
};

const VARINT = 0;
const I64 = 1;
const LEN = 2;
const I32 = 5;

function varint(n) {
  const out = [];
  while (n >= 0x80) {
    out.push((n % 0x80) | 0x80);
    n = Math.floor(n / 0x80);
  }
  out.push(n);
  return out;
}

function concat(parts) {
  const size = parts.reduce((s, p) => s + p.length, 0);
  const out = new Uint8Array(size);
  let at = 0;
  for (const p of parts) {
    out.set(p, at);
    at += p.length;
  }
  return out;
}

const tag = (field, wire) => varint(field * 8 + wire);
const lenField = (field, bytes) => concat([tag(field, LEN), varint(bytes.length), bytes]);
const intField = (field, n) => [...tag(field, VARINT), ...varint(n)];

/** 麦克风的一段 PCM16 → Frame{audio}。 */
export function encodeAudio(pcm, sampleRate, numChannels) {
  const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
  const inner = concat([
    lenField(FIELD.audioData, bytes),
    intField(FIELD.audioSampleRate, sampleRate),
    intField(FIELD.audioChannels, numChannels),
  ]);
  return lenField(FIELD.frameAudio, inner);
}

/** 控制消息（对象）→ Frame{message}，服务端收到的是 InputTransportMessageFrame。 */
export function encodeMessage(obj) {
  const data = new TextEncoder().encode(JSON.stringify(obj));
  return lenField(FIELD.frameMessage, lenField(FIELD.messageData, data));
}

class Reader {
  constructor(bytes) {
    this.b = bytes;
    this.at = 0;
  }
  done() {
    return this.at >= this.b.length;
  }
  varint() {
    let n = 0;
    let scale = 1;
    for (;;) {
      if (this.at >= this.b.length) throw new Error("protobuf: varint 被截断");
      const byte = this.b[this.at++];
      n += (byte & 0x7f) * scale;
      if (byte < 0x80) return n;
      scale *= 0x80;
    }
  }
  bytes() {
    const len = this.varint();
    if (this.at + len > this.b.length) throw new Error("protobuf: 长度超出帧");
    const out = this.b.subarray(this.at, this.at + len);
    this.at += len;
    return out;
  }
  /** 逐个字段：[字段号, 线型, 值]；LEN 的值是字节，VARINT 是数，其余跳过后给 null。 */
  *fields() {
    while (!this.done()) {
      const key = this.varint();
      const field = Math.floor(key / 8);
      const wire = key % 8;
      if (wire === VARINT) {
        yield [field, wire, this.varint()];
      } else if (wire === LEN) {
        yield [field, wire, this.bytes()];
      } else if (wire === I64 || wire === I32) {
        this.at += wire === I64 ? 8 : 4;
        yield [field, wire, null];
      } else {
        throw new Error(`protobuf: 不认识的线型 ${wire}`);
      }
    }
  }
}

/**
 * 服务端发来的一帧 →
 *   {type: "audio", pcm: Int16Array, sampleRate, numChannels}
 *   {type: "interruption"}
 *   {type: "message", data}
 *   {type: "other", field}（文字、转写这些，页面不用）
 */
export function decode(buf) {
  const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  for (const [field, wire, value] of new Reader(bytes).fields()) {
    if (wire !== LEN) continue;
    if (field === FIELD.frameAudio) {
      const frame = { type: "audio", pcm: new Int16Array(0), sampleRate: 0, numChannels: 1 };
      for (const [f, w, v] of new Reader(value).fields()) {
        // 复制一份：原字节不一定按 2 对齐，Int16Array 要求对齐
        if (f === FIELD.audioData && w === LEN) frame.pcm = new Int16Array(v.slice().buffer);
        else if (f === FIELD.audioSampleRate && w === VARINT) frame.sampleRate = v;
        else if (f === FIELD.audioChannels && w === VARINT) frame.numChannels = v;
      }
      return frame;
    }
    if (field === FIELD.frameInterruption) return { type: "interruption" };
    if (field === FIELD.frameMessage) {
      for (const [f, w, v] of new Reader(value).fields()) {
        if (f === FIELD.messageData && w === LEN) return { type: "message", data: JSON.parse(new TextDecoder().decode(v)) };
      }
      return { type: "message", data: null };
    }
    return { type: "other", field };
  }
  return { type: "other", field: 0 };
}
