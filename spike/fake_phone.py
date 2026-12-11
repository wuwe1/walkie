"""假手机：像通话页那样连 /ws（protobuf），实时播一段问话，量从说完到听到第一声要多久。

可以顺便当电话那头的 agent（--agent）：收到 heard 就 say 一句固定的话，这样量出来的是管线，不是人想的时间。
agent 收到的事件按时间记下来，用来检查断线重连有没有冒出 hangup / connected。

  python spike/fake_phone.py http://127.0.0.1:7870 问话.wav 录音.wav --agent $WALKIE_STATE/agent.sock
      --n 3                 同一通电话里问几遍
      --drop-for 5          问完第一遍，不挂断直接断开，5 秒后重连再问
      --vanish 20           最后不说挂断就断开，再等 20 秒，看 hangup 什么时候来

会连 /ws：别对着正在打电话的那个服务跑，会把通话顶掉。另起一个服务来测：
  WALKIE_STATE=<另一个目录，放一份 voices> WALKIE_PORT=7870 .venv/bin/python -I -m walkie.server
不要用 bin/walkie serve 起测试服务：它会把 tailscale serve 改指到测试端口上。
"""

import argparse
import asyncio
import json
import time

import aiohttp
import numpy as np
import soundfile as sf
from pipecat.frames.protobufs import frames_pb2 as pb
from scipy.signal import resample_poly

RATE = 16000
FRAME = 320  # 20ms，和通话页一样
LOUD = 600  # int16 峰值超过它算有声音


def audio_frame(pcm: np.ndarray) -> bytes:
    f = pb.Frame()
    f.audio.audio = pcm.tobytes()
    f.audio.sample_rate = RATE
    f.audio.num_channels = 1
    return f.SerializeToString()


def message(obj: dict) -> bytes:
    f = pb.Frame()
    f.message.data = json.dumps(obj)
    return f.SerializeToString()


class Line:
    """一条 WebSocket；收到的音频带着到达时间记下来。"""

    def __init__(self, ws):
        self.ws = ws
        self.got: list[tuple[float, np.ndarray, int]] = []  # (到达时刻, pcm, 采样率)
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        async for m in self.ws:
            if m.type != aiohttp.WSMsgType.BINARY:
                continue
            f = pb.Frame.FromString(m.data)
            if f.WhichOneof("frame") == "audio":
                self.got.append((time.monotonic(), np.frombuffer(f.audio.audio, dtype=np.int16), f.audio.sample_rate))

    async def ask(self, pcm: np.ndarray, speech_end_s: float, listen_s: float) -> dict:
        """实时发问话（之后接着发静音，像真麦克风），听 listen_s 秒。"""
        start = len(self.got)
        t0 = time.monotonic()
        total = int(listen_s * RATE)
        padded = np.concatenate([pcm, np.zeros(max(0, total - len(pcm)), dtype=np.int16)])
        for i in range(0, total, FRAME):
            await self.ws.send_bytes(audio_frame(padded[i : i + FRAME]))
            await asyncio.sleep(max(0, t0 + (i + FRAME) / RATE - time.monotonic()))
        said_at = t0 + speech_end_s
        reply = [(t, x, r) for t, x, r in self.got[start:] if t > said_at]
        result = {"first_frame_s": None, "first_sound_s": None, "lead_s": lead(reply), "frames": reply}
        if reply:
            # 第一帧：服务端开始发（TTS 第一块）。第一声：从第一帧到达起按 1x 播，播到第一个有声音的采样的时刻；
            # 按到达时间算会把 send-ahead 提前送到的部分也算成提前听到，但手机还是按 1x 放的。
            # 页面的 jitter buffer 另外再晚 90ms 开播，不在这里面
            audio = np.concatenate([x for _, x, _ in reply])
            loud = np.flatnonzero(np.abs(audio) > LOUD)
            result["first_frame_s"] = reply[0][0] - said_at
            if len(loud):
                result["first_sound_s"] = result["first_frame_s"] + loud[0] / reply[0][2]
        return result


def lead(frames: list[tuple[float, np.ndarray, int]]) -> float:
    """音频比实时提前到了多少秒（最大值）：到某一刻收到的音频时长，减去从第一帧到这一刻过了多久。"""
    if not frames:
        return 0.0
    t_first, best, have = frames[0][0], 0.0, 0.0
    for t, x, r in frames:
        have += len(x) / r
        best = max(best, have - (t - t_first) - len(x) / r)
    return best


async def agent(sock: str, reply: str, log: list, t_start: float):
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=sock)) as s:
        while True:
            # 短轮询：长轮询挂着时被取消，服务端那边还在等，下一个事件会被它拿走、发给已经断开的连接
            async with s.get("http://walkie/wait?timeout=1", timeout=aiohttp.ClientTimeout(total=5)) as r:
                body = await r.text()
            for line in body.splitlines():
                e = json.loads(line)
                log.append((time.monotonic() - t_start, e))
                print(f"  agent 收到 {time.monotonic() - t_start:6.2f}s {e}", flush=True)
                if e["t"] == "heard":
                    async with s.post("http://walkie/say", data=reply.encode()) as r:
                        await r.read()


def load_question(path: str) -> tuple[np.ndarray, float]:
    a, sr = sf.read(path, dtype="float32", always_2d=True)
    a = resample_poly(a[:, 0], RATE, sr)
    pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16)
    loud = np.flatnonzero(np.abs(pcm) > LOUD)
    return pcm, (loud[-1] + 1) / RATE  # 说完的时刻：最后一个有声音的采样


async def main(args):
    pcm, speech_end = load_question(args.question)
    url = args.base.replace("http", "ws", 1) + "/ws"
    log: list = []
    t_start = time.monotonic()
    helper = asyncio.create_task(agent(args.agent, args.reply, log, t_start)) if args.agent else None
    results, recorded = [], []
    async with aiohttp.ClientSession() as s:
        line = Line(await s.ws_connect(url))
        print(f"已接通 {url}；问话 {len(pcm) / RATE:.2f}s，{speech_end:.2f}s 说完", flush=True)
        for k in range(args.n):
            if k == 1 and args.drop_for:
                print(f"断开（不挂断），{args.drop_for}s 后重连", flush=True)
                await line.ws.close()
                await asyncio.sleep(args.drop_for)
                line = Line(await s.ws_connect(url))
                print("重连上了", flush=True)
            r = await line.ask(pcm, speech_end, args.listen)
            results.append(r)
            recorded += [x for _, x, _ in r["frames"]]
            if r["first_sound_s"] is None:
                print(f"第 {k + 1} 问：没听到回话", flush=True)
            else:
                print(
                    f"第 {k + 1} 问：说完到第一帧 {r['first_frame_s']:.2f}s、第一声 {r['first_sound_s']:.2f}s，"
                    f"音频最多提前 {r['lead_s']:.2f}s 到",
                    flush=True,
                )
        if args.vanish:
            print("不挂断，直接断开", flush=True)
            await line.ws.close()
            gone = time.monotonic() - t_start
            await asyncio.sleep(args.vanish)
            hung = [t for t, e in log if e["t"] == "hangup" and t > gone]
            print(f"断开后 {hung[0] - gone:.1f}s 收到 hangup" if hung else f"断开 {args.vanish}s 内没收到 hangup", flush=True)
        else:
            await line.ws.send_bytes(message({"hangup": True}))
            await line.ws.close()
            await asyncio.sleep(1)
    if helper:
        helper.cancel()
    firsts = sorted(r["first_sound_s"] for r in results if r["first_sound_s"] is not None)
    if firsts:
        print(f"说完到第一声：{' '.join(f'{x:.2f}' for x in firsts)}；中位 {firsts[len(firsts) // 2]:.2f}s", flush=True)
    if log:
        kinds = [e["t"] for _, e in log]
        print(f"agent 收到：connected {kinds.count('connected')} 次，hangup {kinds.count('hangup')} 次", flush=True)
    if recorded and args.out:
        sf.write(args.out, np.concatenate(recorded), results[0]["frames"][0][2])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("base", help="服务地址，比如 http://127.0.0.1:7870")
    p.add_argument("question", help="问话录音（任意采样率）")
    p.add_argument("out", nargs="?", help="把收到的声音存下来")
    p.add_argument("--agent", help="agent socket；给了就顺便当 agent，听到就回 --reply")
    p.add_argument("--reply", default="好的，我听到了，马上帮你看一下。")
    p.add_argument("--n", type=int, default=1, help="同一通电话里问几遍")
    p.add_argument("--listen", type=float, default=10, help="每问一遍听多少秒（从开始说算）")
    p.add_argument("--drop-for", type=float, default=0, help="问完第一遍断开几秒再重连（要 --n 2 以上）")
    p.add_argument("--vanish", type=float, default=0, help="最后不挂断直接断开，再等几秒看 hangup")
    asyncio.run(main(p.parse_args()))
