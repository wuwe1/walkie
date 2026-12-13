// 通话页：一台扁平的仪器面板。上面是四个指示灯（听 / 想 / 说 / 链路）、一行大字状态、电平表和读数，
// 下面是最近 3 句转写；最底下是整行的静音键和挂断拨杆（没通时是"接通"）。
//
// - 每个指示都来自真实的信号：
//   - 听：本地麦克风的音量（AnalyserNode，RMS 门限）；
//   - 想：服务端发来 {"heard"}（听完了一句），到页面放出 walkie 的声音为止；
//   - 说：播放的音量；
//   - 链路：WebSocket 的连接、重连；延迟读数是心跳 ping 的 RTT。
//   转写栏是服务端发来的 {"heard"}（听到的）和 {"say"}（要念的），只留最近 3 句，只在内存里。
// - 服务端在录音模式下会发 {"recording": true}：顶栏亮"录音中"，这一页里一直亮着。
// - 说话不用按任何键。
// - 挂断是拨杆（lever.js）：按住向右拖过 92% 再松手才挂，点按无效、中途松手弹回。屏幕上点哪里都不会挂断。
// - 断了就重连，不限次数，退避 min(0.5s·1.6^n, 5s) 加抖动；联网、回到前台时立刻重拨。
// - AudioContext 和麦克风只在点"接通"时建一次，跨重连保留：iOS 要用户手势才给声音，重连时没有手势。
// - 播放用 unmute 的 jitter buffer（audio-output-processor.js）；服务端最多提前发 0.5s，攒在这里。
// - 心跳：每 2s 发一个 ping，6s 什么都没收到就当连接死了（DERP 断了，TCP 不一定知道），换一条重连。
// - 静音：麦克风的帧根本不发出去，同时告诉服务端一声。
// - 挂断：先告诉服务端再关连接。只是断线的话，服务端会等一会儿（宽限期），这期间重连上还是同一通电话。
import { REST, committed, hint, isLeverKey, step } from "./lever.js";
import { decode, encodeAudio, encodeMessage } from "./protobuf.js";

const IN_RATE = 16000; // 上行：ASR 要 16kHz
const OUT_RATE = 24000; // 下行：Qwen3-TTS 出 24kHz
const PING_MS = 2000;
const DEAD_MS = 6000;
const DIAL_MS = 8000; // 这么久还没连上就换一条：网络死着的时候，连接可能一直挂在 CONNECTING
// 指示用的音量门限（RMS，满幅是 1）。是估的起点（麦克风开着回声消除、降噪和 AGC），还没在 iPhone 上量过
const VOICE_RMS = 0.02;
const PLAY_RMS = 0.01;
const LINGER_MS = 400; // 字和字之间的停顿不让指示闪
const GRACE_S = 15; // 服务端默认的宽限期（WALKIE_GRACE_S）；页面不知道服务端实际设的是多少
const PAINT_MS = 100; // 电平表每 0.1 秒走一格
const BARS = 32;
const LOG_LINES = 3;
const KNOB_INSET = 4; // 拨杆离槽边的距离，和 CSS 的 #knob 一致

const $ = (id) => document.getElementById(id);
const ui = {
  note: $("note"),
  rec: $("rec"),
  mode: $("mode"),
  title: $("title"),
  sub: $("sub"),
  lamps: { listen: $("lamp-listen"), think: $("lamp-think"), talk: $("lamp-talk"), link: $("lamp-link") },
  meterLeft: $("meter-left"),
  meterRight: $("meter-right"),
  bars: $("bars"),
  segs: $("segs"),
  retryText: $("retry-text"),
  time: $("time"),
  lat: $("lat"),
  spkr: $("spkr"),
  mic: $("mic"),
  log: $("log"),
  mute: $("mute"),
  muteLabel: $("mute-label"),
  muteCode: $("mute-code"),
  lever: $("lever"),
  knob: $("knob"),
  leverHint: $("lever-hint"),
  answer: $("answer"),
  answerLabel: $("answer-label"),
  resume: $("resume"),
};
const bars = Array.from({ length: BARS }, () => ui.bars.appendChild(document.createElement("i")));
const segs = Array.from({ length: GRACE_S }, () => ui.segs.appendChild(document.createElement("i")));
const lampCodes = Object.fromEntries(Object.entries(ui.lamps).map(([k, el]) => [k, el.querySelector(".code")]));

// idle：没通（刚打开、接不通）；dialing：点了接通，还没连上；live：通着；reconnecting：断了在重连；ended：挂了
let phase = "idle";
let failure = null; // 接不通的原因：{ title, sub }
let sound = "idle"; // 量出来的：idle / listening（用户在说）/ speaking（walkie 在说）
let media = null; // { capture, play, stream, player, micMeter, playMeter }
let ws = null;
let wanted = false; // 用户想通着；断线时按它决定要不要重连
let muted = false;
let attempt = 0;
let retry = null;
let heartbeat = null;
let lastHeard = 0;
let wakeLock = null;
let startedAt = 0; // 第一次接通的时刻，重连不清零
let endedAt = 0;
let lostAt = 0; // 这次断线从什么时候开始
let rtt = null; // 最近一次心跳的往返（ms）
let thinkingSince = 0; // 服务端听完一句的时刻（performance.now）；walkie 出声就清零
let lines = []; // 转写：[{ who, text }]，最近 LOG_LINES 句，只在内存里
let linesDrawn = null;
let levels = new Array(BARS).fill(0);
let micRms = 0;
let outRms = 0;
let ticks = 0;

const mmss = (ms) => {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
};
const db = (rms) => (rms > 0.001 ? `${Math.round(20 * Math.log10(rms))} dB` : "— dB");
const set = (el, text) => el.textContent !== text && (el.textContent = text);
const lostS = () => Math.floor((Date.now() - lostAt) / 1000);
const thinkS = () => Math.floor((performance.now() - thinkingSince) / 1000);

// ---- 画 ----

// 大字状态那一行显示什么。用户一开口就会打断 walkie，所以"正在听"优先
function mode() {
  if (phase !== "live") return phase;
  if (sound === "listening") return "listen";
  if (sound === "speaking") return "talk";
  if (muted) return "muted";
  if (thinkingSince) return "think";
  return "quiet";
}

// [代号, 大字, 副标题, 电平表左上角]
const COPY = {
  idle: () => (failure ? ["NO MIC", failure.title, failure.sub, "NO LINK"] : ["STANDBY", "未接通", "点下面的“接通”，打给电脑上的 walkie", "NO LINK"]),
  dialing: () => ["DIAL", "正在接通…", "连到电脑上的 walkie", "DIAL"],
  quiet: () => ["IDLE", "安静", "直接说就行，不用按键", "IN · 环境"],
  listen: () => ["LISTEN", "正在听", "听到了，接着说", "IN · 你"],
  think: () => ["THINK", "正在想", `听完了，等它回话 · 已等 ${thinkS()} 秒`, `WAIT ${mmss(thinkS() * 1000)}`],
  talk: () => ["TALK", "walkie 在说", "开口就能打断它", "OUT · walkie"],
  muted: () => ["MIC OFF", "已静音", "你的麦克风关了，walkie 听不到", "IN · 已关"],
  reconnecting: () => ["LINK LOST", "重连中", `第 ${attempt} 次重连 · 这会儿说的话传不过去`, "RETRY"],
  ended: () => ["END", "通话结束", `时长 ${mmss(endedAt - startedAt)} · 你挂断了`, "END"],
};

function lamp(name, on, code, blink = false) {
  const el = ui.lamps[name];
  if (on) el.dataset.on = on;
  else delete el.dataset.on;
  el.toggleAttribute("data-blink", blink);
  set(lampCodes[name], code);
}

function render() {
  const m = mode();
  const live = phase === "live";
  const inCall = live || phase === "reconnecting" || phase === "dialing";
  const b = document.body;
  b.dataset.phase = phase;
  b.dataset.mode = m;

  const [code, title, sub, left] = COPY[m]();
  set(ui.mode, `MODE / ${code}`);
  set(ui.title, title);
  set(ui.sub, sub);

  const hearing = live && !muted && sound === "listening";
  const playing = inCall && sound === "speaking";
  lamp("listen", hearing && "accent", muted ? "MUTED" : "LISTEN");
  lamp("think", live && thinkingSince && !playing && "accent", "THINK", live && !!thinkingSince && !playing);
  lamp("talk", playing && "accent", "TALK");
  if (live) lamp("link", "ink", "LINK");
  else if (phase === "reconnecting") lamp("link", "accent", "LOST", true);
  else if (phase === "dialing") lamp("link", "ink", "DIAL", true);
  else lamp("link", false, "OFF");

  // 电平表
  set(ui.meterLeft, left);
  let right = "";
  if (m === "listen" || m === "quiet") right = db(micRms);
  else if (m === "talk") right = db(outRms);
  else if (m === "think") right = "等回话";
  else if (m === "muted") right = "— dB";
  else if (m === "reconnecting") right = `${Math.min(lostS(), GRACE_S)} / ${GRACE_S} s`;
  set(ui.meterRight, right);
  if (m === "think") {
    // 扫描光标来回走：服务端在等 agent，没有声音可量
    const span = 2 * BARS - 2;
    const pos = ticks % span;
    const at = pos < BARS ? pos : span - pos;
    bars.forEach((el, i) => {
      const d = Math.abs(i - at);
      el.style.height = `max(2px, calc(var(--bars) * ${d === 0 ? 0.66 : d === 1 ? 0.33 : 0}))`;
      el.classList.toggle("cursor", d <= 1);
    });
  } else {
    bars.forEach((el, i) => {
      el.style.height = `max(2px, calc(var(--bars) * ${levels[i].toFixed(2)}))`;
      el.classList.remove("cursor");
    });
  }
  if (phase === "reconnecting") {
    const n = lostS();
    segs.forEach((el, i) => el.classList.toggle("on", i < n));
    set(
      ui.retryText,
      !startedAt
        ? `还没接通过 · 第 ${attempt} 次`
        : n < GRACE_S
          ? `已断 ${n} 秒 · ${GRACE_S} 秒内连上仍是这通电话`
          : `已断 ${n} 秒 · 过了 ${GRACE_S} 秒，接上算新的一通`,
    );
  }

  // 读数
  set(ui.time, startedAt ? mmss((phase === "ended" ? endedAt : Date.now()) - startedAt) : "--:--");
  set(ui.lat, live && rtt !== null ? `${rtt} ms` : "—");
  set(ui.spkr, !inCall ? "—" : sound === "listening" ? "你" : sound === "speaking" ? "walkie" : "—");
  set(ui.mic, !inCall ? "—" : muted ? "关" : "开");

  renderLog();

  ui.mute.setAttribute("aria-pressed", String(muted));
  set(ui.muteLabel, muted ? "取消静音" : "静音");
  set(ui.muteCode, muted ? "MIC OFF" : "MIC ON");
  set(ui.answerLabel, phase === "ended" ? "再次接通" : "接通");
}

function renderLog() {
  if (linesDrawn !== lines) {
    linesDrawn = lines;
    const shown = lines.length ? lines : [{ who: "—", text: "接通后这里显示最近 3 句；只在这一页里，不存", empty: true }];
    ui.log.replaceChildren(
      ...shown.map(({ who, text, empty }) => {
        const li = document.createElement("li");
        if (empty) li.className = "empty";
        const w = document.createElement("span");
        w.className = "who k";
        w.textContent = who;
        const t = document.createElement("span");
        t.className = "said";
        t.textContent = text;
        li.append(w, t);
        return li;
      }),
    );
  }
  // 最后一句的人正在出声，句尾闪一个光标
  const last = ui.log.lastElementChild?.querySelector(".said");
  const who = lines.at(-1)?.who;
  if (last) last.classList.toggle("live", (who === "你" && sound === "listening") || (who === "walkie" && sound === "speaking"));
}

function addLine(who, text) {
  lines = [...lines, { who, text }].slice(-LOG_LINES);
  render();
}

function setPhase(next) {
  phase = next;
  render();
}

// ---- 声音 ----

async function openMedia() {
  // 两个 context 都在点击的同一个调用栈里建、里 resume，iOS 才认这是用户手势
  const capture = new AudioContext({ sampleRate: IN_RATE });
  const play = new AudioContext({ sampleRate: OUT_RATE });
  capture.resume();
  play.resume();
  if (navigator.audioSession) navigator.audioSession.type = "play-and-record";
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    await Promise.all([
      capture.audioWorklet.addModule("/web/capture-worklet.js"),
      play.audioWorklet.addModule("/web/audio-output-processor.js"),
    ]);
  } catch (e) {
    if (stream) stream.getTracks().forEach((t) => t.stop());
    capture.close();
    play.close();
    throw e;
  }
  // AnalyserNode 串在中间，声音原样穿过去，顺便给指示量音量
  const micMeter = new AnalyserNode(capture, { fftSize: 512 });
  const mic = new AudioWorkletNode(capture, "capture", { outputChannelCount: [1] });
  capture.createMediaStreamSource(stream).connect(micMeter).connect(mic);
  const sink = capture.createGain(); // 接到 destination 才会被拉着跑，增益 0 不出声
  sink.gain.value = 0;
  mic.connect(sink).connect(capture.destination);
  mic.port.onmessage = (e) => {
    if (!muted && ws && ws.readyState === WebSocket.OPEN) ws.send(encodeAudio(e.data, IN_RATE, 1));
  };
  const player = new AudioWorkletNode(play, "audio-output-processor", { outputChannelCount: [1] });
  const playMeter = new AnalyserNode(play, { fftSize: 1024 });
  player.connect(playMeter).connect(play.destination);
  return { capture, play, stream, player, micMeter, playMeter };
}

function closeMedia() {
  if (!media) return;
  media.stream.getTracks().forEach((t) => t.stop());
  media.capture.close();
  media.play.close();
  media = null;
}

function playPcm(pcm) {
  const f = new Float32Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) f[i] = pcm[i] / 32768;
  media.player.port.postMessage({ frame: f }, [f.buffer]);
}

// 切回前台时 iOS 的 AudioContext 可能是 interrupted，或者显示 running 但时间不走；那就要再点一下
async function checkAudio() {
  if (!media) return;
  await Promise.allSettled([media.capture.resume(), media.play.resume()]);
  const t = media.play.currentTime;
  await new Promise((r) => setTimeout(r, 300));
  const stuck = media.play.state !== "running" || media.play.currentTime === t;
  ui.resume.hidden = !stuck;
}

ui.resume.addEventListener("click", () => {
  if (media) {
    media.capture.resume();
    media.play.resume();
  }
  ui.resume.hidden = true;
});

// ---- 量音量：听没听到用户、walkie 在不在说 ----

let heardAt = -Infinity;
let saidAt = -Infinity;
let meterBuf = null;
let raf = 0;
let paintedAt = 0;

function rms(analyser) {
  if (!meterBuf || meterBuf.length < analyser.fftSize) meterBuf = new Float32Array(analyser.fftSize);
  const buf = meterBuf.subarray(0, analyser.fftSize);
  analyser.getFloatTimeDomainData(buf);
  let sum = 0;
  for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
  return Math.sqrt(sum / buf.length);
}

// 每帧量一次，每 PAINT_MS 画一次。requestAnimationFrame 在页面藏起来时自己停、回来自己接着跑；media 关了就不再排下一帧
function meter(now) {
  if (!media) {
    sound = "idle";
    micRms = outRms = 0;
    levels.fill(0);
    render();
    return;
  }
  micRms = muted ? 0 : rms(media.micMeter);
  outRms = rms(media.playMeter);
  if (micRms > VOICE_RMS) heardAt = now;
  if (outRms > PLAY_RMS) saidAt = now;
  sound = now - heardAt < LINGER_MS ? "listening" : now - saidAt < LINGER_MS ? "speaking" : "idle";
  if (sound === "speaking") thinkingSince = 0; // walkie 出声了，不再是"在想"
  if (now - paintedAt >= PAINT_MS) {
    paintedAt = now;
    ticks += 1;
    // 电平表：-60 dBFS 到 -6 dBFS 铺满高度；walkie 在说时量播放，否则量麦克风
    const v = sound === "speaking" ? outRms : micRms;
    levels = [...levels.slice(1), v > 0.001 ? Math.min(1, Math.max(0, (20 * Math.log10(v) + 60) / 54)) : 0];
    render();
  }
  raf = requestAnimationFrame(meter);
}

// ---- 屏幕常亮 ----

async function keepAwake() {
  if (wakeLock) return;
  if (!("wakeLock" in navigator)) {
    ui.note.textContent = "不能保持亮屏，屏幕可能会熄";
    return;
  }
  try {
    wakeLock = await navigator.wakeLock.request("screen");
    wakeLock.addEventListener("release", () => (wakeLock = null));
  } catch (e) {
    ui.note.textContent = `没拿到亮屏锁（${e.name}），屏幕可能会熄`;
  }
}

// ---- 连接 ----

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(encodeMessage(obj));
}

// 服务端的控制消息：心跳的回音、听完的一轮、要念的一句、在录音
function onControl(msg) {
  if (typeof msg.pong === "number") rtt = Math.max(0, Date.now() - msg.pong);
  if (msg.recording === true) ui.rec.hidden = false;
  if (typeof msg.heard === "string") {
    thinkingSince = performance.now();
    addLine("你", msg.heard);
  }
  if (typeof msg.say === "string") addLine("walkie", msg.say);
}

function connect() {
  clearTimeout(retry);
  retry = null;
  const sock = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  sock.binaryType = "arraybuffer";
  ws = sock;
  const dialing = setTimeout(() => ws === sock && sock.readyState === WebSocket.CONNECTING && drop(), DIAL_MS);
  sock.onopen = () => {
    clearTimeout(dialing);
    attempt = 0;
    lostAt = 0;
    lastHeard = Date.now();
    send({ gate: muted ? "muted" : "open" });
    send({ ping: Date.now() }); // 马上量一次延迟，不等第一个心跳
    if (!startedAt) startedAt = Date.now(); // 计时从第一次接通算起，重连不清零
    setPhase("live");
    heartbeat = setInterval(() => {
      if (Date.now() - lastHeard > DEAD_MS) drop();
      else send({ ping: Date.now() });
    }, PING_MS);
  };
  sock.onmessage = (e) => {
    lastHeard = Date.now();
    const frame = decode(e.data);
    if (frame.type === "audio" && media) playPcm(frame.pcm);
    else if (frame.type === "interruption" && media) media.player.port.postMessage({ type: "reset" });
    else if (frame.type === "message" && frame.data) onControl(frame.data);
  };
  sock.onclose = () => {
    if (ws === sock) drop();
  };
}

// 扔掉当前连接（关了、死了），想通着就排一次重连
function drop() {
  const sock = ws;
  ws = null;
  rtt = null;
  clearInterval(heartbeat);
  heartbeat = null;
  if (sock) {
    sock.onopen = sock.onmessage = sock.onclose = null;
    sock.close();
  }
  if (!wanted) return;
  if (!lostAt) lostAt = Date.now();
  attempt += 1;
  const delay = Math.min(500 * 1.6 ** (attempt - 1), 5000) * (0.8 + 0.4 * Math.random());
  setPhase("reconnecting");
  retry = setTimeout(connect, delay);
}

// 网络回来了、页面回到前台：不等退避，马上重拨
function redialNow() {
  if (!wanted || (ws && ws.readyState <= WebSocket.OPEN)) return;
  connect();
}

// ---- 按键 ----

async function start() {
  wanted = true;
  muted = false;
  startedAt = endedAt = lostAt = 0;
  rtt = null;
  thinkingSince = 0;
  lines = [];
  failure = null;
  ui.note.textContent = "";
  lever = REST;
  drawLever();
  setPhase("dialing");
  const opening = openMedia(); // 先于任何 await：建 AudioContext 要在手势里
  keepAwake();
  try {
    media = await opening;
  } catch (e) {
    wanted = false;
    failure =
      e.name === "NotAllowedError"
        ? { title: "没有麦克风权限", sub: "在设置里给这个网站开麦克风；还不行就彻底退出 Safari 再开" }
        : { title: "接不通", sub: `${e.name}: ${e.message}` };
    setPhase("idle");
    return;
  }
  if (!wanted) return closeMedia(); // 等权限的时候已经挂断了
  cancelAnimationFrame(raf);
  raf = requestAnimationFrame(meter);
  connect();
}

function hangup() {
  wanted = false;
  send({ hangup: true }); // 不然服务端当成断线，要等宽限期过了才告诉 agent 挂断了
  clearTimeout(retry);
  drop();
  closeMedia();
  if (wakeLock) wakeLock.release();
  ui.resume.hidden = true;
  endedAt = Date.now();
  setPhase(startedAt ? "ended" : "idle");
}

ui.answer.addEventListener("click", () => wanted || start());

ui.mute.addEventListener("click", () => {
  muted = !muted;
  send({ gate: muted ? "muted" : "open" });
  render();
});

// ---- 挂断拨杆：判定在 lever.js，这里只把事件翻译过去、把结果画出来 ----

let lever = REST;

const leverMax = () => Math.max(0, ui.lever.clientWidth - ui.knob.offsetWidth - 2 * KNOB_INSET);

function drawLever() {
  const max = leverMax();
  ui.lever.style.setProperty("--x", `${lever.x}px`);
  ui.lever.style.setProperty("--fill", lever.x > 0 ? `${lever.x + KNOB_INSET + ui.knob.offsetWidth / 2}px` : "0px");
  ui.lever.toggleAttribute("data-dragging", lever.pointer !== null);
  ui.lever.toggleAttribute("data-armed", committed(lever.x, max));
  set(ui.leverHint, hint(lever, max));
  ui.knob.setAttribute("aria-valuenow", String(max ? Math.round((lever.x / max) * 100) : 0));
  ui.knob.setAttribute("aria-valuetext", hint(lever, max));
}

function leverEvent(ev) {
  const r = step(lever, ev, leverMax());
  if (r.state === lever && !r.fire) return;
  lever = r.state;
  drawLever();
  if (r.fire && wanted) hangup();
}

ui.knob.addEventListener("pointerdown", (e) => {
  e.preventDefault(); // 不开始选字、不出长按菜单
  if (lever.pointer === null && e.isPrimary && e.button === 0) ui.knob.setPointerCapture(e.pointerId);
  leverEvent({ type: "down", id: e.pointerId, x: e.clientX, primary: e.isPrimary, button: e.button });
});
ui.knob.addEventListener("pointermove", (e) => leverEvent({ type: "move", id: e.pointerId, x: e.clientX }));
ui.knob.addEventListener("pointerup", (e) => leverEvent({ type: "up", id: e.pointerId }));
// pointercancel：系统把这次触摸拿去做手势了（来电、下拉通知栏）；lostpointercapture：指针被别处拿走了
for (const type of ["pointercancel", "lostpointercapture"]) ui.knob.addEventListener(type, () => leverEvent({ type: "cancel" }));
ui.knob.addEventListener("keydown", (e) => {
  if (!isLeverKey(e.key)) return;
  e.preventDefault();
  leverEvent({ type: "key", key: e.key });
});
// iOS Safari：拨杆上的触摸不滚动页面、不缩放、不出放大镜和长按菜单。pointer 事件照样会来
ui.lever.addEventListener("touchstart", (e) => e.preventDefault(), { passive: false });
ui.lever.addEventListener("touchmove", (e) => e.preventDefault(), { passive: false });
ui.lever.addEventListener("contextmenu", (e) => e.preventDefault());
// 屏幕上任何地方多了一根手指（捏合、握持时碰到）：这次拖动作废
document.addEventListener("touchstart", (e) => e.touches.length > 1 && leverEvent({ type: "cancel" }), { passive: true });
document.addEventListener("gesturestart", (e) => e.preventDefault()); // WebKit 的捏合缩放
window.addEventListener("blur", () => leverEvent({ type: "cancel" }));
window.addEventListener("resize", drawLever);

window.addEventListener("online", redialNow);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return leverEvent({ type: "cancel" });
  if (!wanted) return;
  keepAwake(); // 页面藏起来时亮屏锁会被系统收回
  checkAudio();
  redialNow();
});

drawLever();
render();
