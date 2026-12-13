"""量从说完到听到第一声要多久：合成一句问话，像通话页那样连 /ws 实时播出去，自己当会话回一句固定的话。

第一声通常是前台（或者垫话的预合成短句）；会话的回话随后到。量的是管线（turn 判断、前台、TTS、send-ahead），
不含会话想的时间；其中 turn 判断（说完到交出这一轮）单独报。顺便核对：每一句都到了会话，walkie/front 的 reply 就是前台念的话，会话的话原样念了。
最后把收到的声音识别一遍，确认量到的是回话。

会连 /ws、会从 agent 接口取事件：别对着正在用的服务跑，会把通话和事件抢走（正在通话时直接拒绝）。
另起一个服务来测，voices 可以链到正在用的那份：
  WALKIE_STATE=<另一个目录> WALKIE_PORT=7870 server/.venv/bin/python -I -m walkie.server
  WALKIE_STATE=<同一个目录> WALKIE_PORT=7870 bin/walkie bench
不要用 bin/walkie serve 起测试服务：它会把 tailscale serve 改指到测试端口上。
"""

import argparse
import asyncio
import json
import time

import aiohttp
import numpy as np
from pipecat.frames.protobufs import frames_pb2 as pb
from scipy.signal import resample_poly

from walkie.qwen import ASR_MODEL
from walkie.server import PORT, SOCK

RATE = 16000
FRAME = 320  # 20ms，和通话页一样
LOUD = 600  # int16 峰值超过它算有声音
QUESTION = "喂，你好，帮我看一下现在服务器的状态怎么样？"
REPLY = "好的，我听到了，马上帮你看一下。"
# 问话换一个预设音色（CustomVoice），和回话的克隆声音分开
QUESTION_MODEL = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-bf16"

Frames = list[tuple[float, np.ndarray, int]]  # (到达时刻, pcm, 采样率)


def to_pcm(audio: np.ndarray, rate: int) -> np.ndarray:
    return (np.clip(resample_poly(audio, RATE, rate), -1, 1) * 32767).astype(np.int16)


def question(text: str = QUESTION) -> tuple[np.ndarray, float]:
    """合成问话，前面垫一秒静音；返回 16k PCM 和说完的时刻（最后一个有声音的采样）。"""
    from mlx_audio.tts.utils import load_model

    tts = load_model(QUESTION_MODEL)
    gen = tts.generate_custom_voice(text=text, speaker="Dylan", language="Chinese")
    pcm = np.concatenate([np.zeros(RATE, np.int16), to_pcm(np.concatenate([np.array(r.audio) for r in gen]), tts.sample_rate)])
    return pcm, (np.flatnonzero(np.abs(pcm) > LOUD)[-1] + 1) / RATE


def first_sound(frames: Frames, said_at: float) -> tuple[float | None, float | None]:
    """说完到第一帧、到第一声各多少秒。

    第一声：从第一帧到达起按 1x 播，播到第一个有声音的采样的时刻。按到达时间算会把 send-ahead 提前送到的
    部分也算成提前听到，但手机还是按 1x 放的。页面的 jitter buffer 另外再晚 90ms 开播，不在这里面。
    """
    if not frames:
        return None, None
    first = frames[0][0] - said_at
    loud = np.flatnonzero(np.abs(np.concatenate([x for _, x, _ in frames])) > LOUD)
    return first, (first + loud[0] / frames[0][2] if len(loud) else None)


def lead(frames: Frames) -> float:
    """音频比实时最多提前到了多少秒：到某一帧之前收到的音频时长，减去从第一帧到这一帧过了多久。"""
    if not frames:
        return 0.0
    t_first, best, have = frames[0][0], 0.0, 0.0
    for t, x, r in frames:
        best = max(best, have - (t - t_first))
        have += len(x) / r
    return best


def quantile(xs: list[float], q: float) -> float:
    """排好序的 xs 的 q 分位（最近秩）。"""
    return xs[min(len(xs) - 1, max(0, int(np.ceil(q * len(xs))) - 1))]


def audio_frame(pcm: np.ndarray) -> bytes:
    f = pb.Frame()
    f.audio.audio = pcm.tobytes()
    f.audio.sample_rate = RATE
    f.audio.num_channels = 1
    return f.SerializeToString()


def hangup_frame() -> bytes:
    f = pb.Frame()
    f.message.data = json.dumps({"hangup": True})
    return f.SerializeToString()


async def listen(ws, got: Frames, page: list[dict]):
    """收音频，也收给页面的消息（heard：听到的；say：要念的）。"""
    async for m in ws:
        if m.type != aiohttp.WSMsgType.BINARY:
            continue
        f = pb.Frame.FromString(m.data)
        if f.WhichOneof("frame") == "audio":
            got.append((time.monotonic(), np.frombuffer(f.audio.audio, dtype=np.int16), f.audio.sample_rate))
        elif f.WhichOneof("frame") == "message":
            page.append({**json.loads(f.message.data), "at": time.monotonic()})


async def ask(ws, got: Frames, pcm: np.ndarray, speech_end: float, seconds: float) -> tuple[float, Frames]:
    """实时发问话，之后接着发静音（像真麦克风），共 seconds 秒；返回说完的时刻和之后收到的帧。"""
    start, t0 = len(got), time.monotonic()
    total = int(seconds * RATE)
    padded = np.concatenate([pcm, np.zeros(max(0, total - len(pcm)), dtype=np.int16)])
    for i in range(0, total, FRAME):
        await ws.send_bytes(audio_frame(padded[i : i + FRAME]))
        await asyncio.sleep(max(0, t0 + (i + FRAME) / RATE - time.monotonic()))
    said_at = t0 + speech_end
    return said_at, [f for f in got[start:] if f[0] > said_at]


async def agent(s: aiohttp.ClientSession, heard: list[dict]):
    """收到用户的每句话都回 REPLY（前台答过的也回，好量会话的话有没有原样念）。"""
    while True:
        async with s.get("http://walkie/next?timeout=30", timeout=aiohttp.ClientTimeout(total=40)) as r:
            body = await r.text()
        if r.status != 200:
            raise SystemExit(f"walkie next 失败：{body}")
        for line in body.splitlines():
            if (m := json.loads(line).get("message", {})).get("role") == "ROLE_USER":
                heard.append(m)
                async with s.post("http://walkie/reply", data=REPLY.encode()) as r:
                    r.raise_for_status()


async def call(pcm: np.ndarray, speech_end: float, n: int, seconds: float):
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(SOCK))) as local:
        async with local.get("http://walkie/status") as r:
            if (await r.json())["call"]:
                raise SystemExit(f"{SOCK} 那个服务正在通话：另起一个服务来测（见 walkie/bench.py 开头）")
        heard: list[dict] = []
        helper = asyncio.create_task(agent(local, heard))
        async with aiohttp.ClientSession() as http, http.ws_connect(f"ws://127.0.0.1:{PORT}/ws") as ws:
            got: Frames = []
            page: list[dict] = []
            reader = asyncio.create_task(listen(ws, got, page))
            replies = [await ask(ws, got, pcm, speech_end, seconds) for _ in range(n)]
            await ws.send_bytes(hangup_frame())
            reader.cancel()
        if helper.done():
            helper.result()  # 会话出错了就报出来，不当成"没听到回话"
        helper.cancel()
    return replies, heard, page


def check(heard: list[dict], page: list[dict], n: int) -> list[str]:
    """S5、S6：每一句都到了会话；前台念的就是 walkie/front 里的 reply；会话的话原样念了。返回不对的地方。

    页面按顺序收到每一句要念的话（say）。每一轮先是前台的回复，再是会话的 REPLY；预合成短句不算。
    """
    from walkie.front import CANNED

    problems = [] if len(heard) == n else [f"问了 {n} 遍，会话收到 {len(heard)} 句"]
    said = [m["say"] for m in page if "say" in m and m["say"] not in CANNED]
    for k, m in enumerate(heard, 1):
        for who, want in (("前台", m["metadata"]["walkie/front"].get("reply", "")), ("会话", REPLY)):
            got = ""
            while said and len(got) < len(want) and want.startswith(got + said[0]):
                got += said.pop(0)
            if got != want:
                problems.append(f"第 {k} 句：{who}该念「{want}」，念的是「{got}」，接着是 {said[:2]}")
    if said:
        problems.append(f"多念了 {said}")
    return problems


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--n", type=int, default=3, help="同一通电话里问几遍（默认 3）")
    p.add_argument("--listen", type=float, default=10, help="每遍从开口算听多少秒（默认 10）")
    p.add_argument("--question", default=QUESTION, help="问话的文字")
    args = p.parse_args()

    pcm, speech_end = question(args.question)
    print(f"问话 {len(pcm) / RATE:.2f}s，{speech_end:.2f}s 说完；连 127.0.0.1:{PORT}", flush=True)
    replies, heard, page = asyncio.run(call(pcm, speech_end, args.n, args.listen))
    firsts, turns = [], []
    for k, (said_at, frames) in enumerate(replies, 1):
        frame_s, sound_s = first_sound(frames, said_at)
        front = heard[k - 1]["metadata"]["walkie/front"]["handled"] if k <= len(heard) else "?"
        if sound_s is None:
            print(f"第 {k} 遍：没听到回话（前台 {front}）")
            continue
        firsts.append(sound_s)
        # 页面收到 heard 的时刻就是交出这一轮的时刻：之前是 turn 判断，之后是前台和 TTS
        heard_at = next((m["at"] for m in page if "heard" in m and m["at"] > said_at), None)
        after = ""
        if heard_at:
            turns.append(heard_at - said_at)
            after = f"，其中 turn 判断 {heard_at - said_at:.2f}s、交出到第一声 {said_at + sound_s - heard_at:.2f}s"
        print(f"第 {k} 遍：说完到第一帧 {frame_s:.2f}s、第一声 {sound_s:.2f}s{after}，"
              f"音频最多提前 {lead(frames):.2f}s 到（前台 {front}）")
    if not firsts:
        raise SystemExit("一遍都没听到回话")
    firsts.sort()
    turns.sort()
    print(f"说完到第一声：p50 {quantile(firsts, 0.5):.2f}s，p90 {quantile(firsts, 0.9):.2f}s（{len(firsts)} 遍）")
    if turns:
        print(f"其中 turn 判断（说完到交出）：p50 {quantile(turns, 0.5):.2f}s，p90 {quantile(turns, 0.9):.2f}s")
    problems = check(heard, page, args.n)
    print("\n".join(problems) if problems else "每一句都到了会话；前台念的和 walkie/front 一致；会话的话原样念了")

    from mlx_audio.stt import load as load_stt

    heard = next(f for _, f in replies if f)
    reply = np.concatenate([x for _, x, _ in heard]).astype(np.float32) / 32768
    text = load_stt(ASR_MODEL).generate(resample_poly(reply, RATE, heard[0][2]).astype(np.float32), language="Chinese").text
    print(f"回话识别：「{text}」（应为「{REPLY}」）")


if __name__ == "__main__":
    main()
