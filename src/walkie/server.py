"""通话服务：手机的网页经 WebSocket 打进来，Qwen3-ASR 听、Qwen3-TTS 说，中间接一个 agent 会话。

为什么不用 WebRTC：手机上的 tailscale 如果跑在别的 VPN 里，就不是系统网卡，Safari 的 ICE 候选只有
那个 VPN 的 TUN 地址和代理出口，没有 tailnet 地址。所以音频也走网页那条 HTTPS：wss://<本机>.ts.net/ws。

页面是自己写的（web/），/ 给页面，/ws 给 WebSocket。不用 Pipecat 的 prebuilt 网页和 runner：prebuilt
断线从不重连、播放没有 jitter buffer；runner 要 bot() 写在 __main__ 里，还要覆盖它的 /start。

agent 不在这个进程里：它用 `walkie wait` 收到用户说的话，用 `walkie say` 把回复送回来念。
这样电话那头可以是任何会跑命令的东西（比如一个 Claude Code 会话）。

跑法：WALKIE_PORT=7860 python -I -m walkie.server
"""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    Frame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.settings import TTSSettings
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams
from pipecat.workers.runner import WorkerRunner

from walkie import STATE
from walkie.call import Call
from walkie.qwen import VOICES, Qwen3ASRService, Qwen3TTSService, load_models, voices
from walkie.transport import PhoneSerializer, PhoneTransport

WEB = Path(__file__).parent / "web"
PORT = int(os.environ.get("WALKIE_PORT", "7860"))
# 下行音频最多比手机的播放进度领先几秒（send-ahead，见 transport.SendAheadOutput）。
# 按实测的 ping 轨迹模拟：0.5s 时 60 秒里没有断音，0.3s 时 8 秒的回复有 15% 会断一下
LEAD_S = float(os.environ.get("WALKIE_LEAD_S", "0.5"))
# 断线后等几秒重连（见 call.Call）：这期间接上来还是同一通电话，agent 收不到 hangup / connected
GRACE_S = float(os.environ.get("WALKIE_GRACE_S", "15"))

ASR = TTS = None  # main() 里加载
voice = ""  # 下一通电话也沿用；重启服务回到 WALKIE_VOICE

# 给 agent 的事件：{"t": "connected"} / {"t": "heard", "text": ...} / {"t": "hangup"}
events: asyncio.Queue[dict] = asyncio.Queue()
call: Call | None = None  # 同一时间只有一通电话


class PipelineConnection:
    """一条 WebSocket 连接和它的 pipeline（call.Connection）。"""

    def __init__(self, worker: PipelineWorker):
        self.worker = worker

    async def speak(self, sentences: list[str]) -> None:
        # 每句先告诉页面要念什么（转写栏），再交给 TTS。消息只经过这条连接，不落盘
        frames = []
        for s in sentences:
            frames += [OutputTransportMessageUrgentFrame(message={"say": s}), TTSSpeakFrame(s)]
        await self.worker.queue_frames(frames)

    async def close(self) -> None:
        await self.worker.cancel()


def call_ended():
    global call
    call = None
    events.put_nowait({"t": "hangup"})


class Bridge(FrameProcessor):
    """把识别出的话交给 agent，也告诉页面；用户一开口就打断正在念的回复。"""

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            events.put_nowait({"t": "heard", "text": frame.text})
            # 页面据此亮"想"（听完了、还没出声）并放进转写栏。只经过这条连接，不落盘
            await self.push_frame(OutputTransportMessageUrgentFrame(message={"heard": frame.text}))
            return  # 原帧不往下传：TranscriptionFrame 也是 TextFrame，传下去 TTS 会把用户的话念一遍
        if isinstance(frame, VADUserStartedSpeakingFrame):
            await self.broadcast_interruption()
        await self.push_frame(frame, direction)


phone = FastAPI()  # 通话端口：经 tailscale serve 给手机


@phone.middleware("http")
async def no_stale_page(request: Request, call_next):
    # 页面和脚本改了以后，手机上的 Safari 不能还用缓存里的旧版：每次都来问一下（没改就是 304）
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache"
    return response


@phone.get("/", include_in_schema=False)
async def page():
    return FileResponse(WEB / "index.html")


phone.mount("/web", StaticFiles(directory=WEB), name="web")


@phone.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    conn: PipelineConnection

    async def on_message(msg: dict):
        """页面发来的控制消息：心跳、静音、挂断。"""
        mine = call is not None and call.conn is conn
        if "ping" in msg:  # 页面靠 pong 判断连接还活着
            await conn.worker.queue_frame(OutputTransportMessageUrgentFrame(message={"pong": msg["ping"]}))
        elif msg.get("gate") in ("muted", "open") and mine:
            call.muted = msg["gate"] == "muted"
            logger.info("手机静音了" if call.muted else "手机取消静音")
        elif msg.get("hangup") and mine:
            logger.info("手机挂断了")
            call.end()  # 不等宽限期；连接随后由页面关掉
        else:
            logger.warning(f"页面发来的消息没处理：{msg}")

    transport = PhoneTransport(
        websocket,
        FastAPIWebsocketParams(audio_in_enabled=True, audio_out_enabled=True, serializer=PhoneSerializer(on_message)),
        lead_s=LEAD_S,
    )
    pipeline = Pipeline(
        [
            transport.input(),
            # stop_secs：停顿多久算说完。太短会把一句话切成两半，太长回得慢
            VADProcessor(vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=0.6))),
            Qwen3ASRService(model=ASR),
            Bridge(),
            Qwen3TTSService(model=TTS, voice=voice),
            transport.output(),
        ]
    )
    # agent 想一轮可能要几十秒，不能因为"没人说话"就把电话挂了。页面不说 RTVI，不要它的消息
    conn = PipelineConnection(PipelineWorker(pipeline, idle_timeout_secs=None, enable_rtvi=False))

    @transport.event_handler("on_client_connected")
    async def on_connected(_transport, _client):
        global call
        if call is None:
            call = Call(conn, grace_s=GRACE_S, on_end=call_ended)
            events.put_nowait({"t": "connected"})
        else:
            await call.attach(conn)  # 重连，或者顶掉旧连接：还是这通电话

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(_transport, _client):
        if call is not None:
            call.detach(conn)
        await conn.close()

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(conn.worker)
    await runner.run()


# 句末切开：Qwen3-TTS 先把整段文字 prefill 再出声，切短了第一句才出得快
_SENTENCE = re.compile(r"(?<=[。！？!?；;\n])")


# agent 用的接口（say / wait / status）不挂在通话端口上：通话端口要经 tailscale serve 给手机，
# 挂在那里，手机那边的人也能替 agent 说话、偷听 agent 收到的话。所以单开一个 unix socket，
# 放在只有本人能进的目录里，tailscale serve 怎么配都暴露不到它。
SOCK = STATE / "agent.sock"
agent = FastAPI()


@agent.post("/say")
async def say(request: Request):
    text = (await request.body()).decode().strip()
    if call is None:
        raise HTTPException(409, "现在没有通话：等手机打进来（walkie wait 会收到 connected）再说")
    parts = [p.strip() for p in _SENTENCE.split(text) if p.strip()]
    held = await call.say(parts)  # 手机正在重连就先攒着，接回来再念
    return {"ok": True, "sentences": len(parts), "held": held}


@agent.post("/voice")
async def set_voice(request: Request):
    """换音色：正在通话就立刻生效，之后的电话也沿用。"""
    global voice
    name = (await request.body()).decode().strip()
    if name not in voices():
        raise HTTPException(400, f"没有声音 {name!r}，可选：{', '.join(voices())}")
    voice = name
    if call is not None and isinstance(call.conn, PipelineConnection):
        await call.conn.worker.queue_frame(TTSUpdateSettingsFrame(delta=TTSSettings(voice=name)))
    return {"voice": voice}


@agent.get("/wait")
async def wait(timeout: float = 600):
    """阻塞到有事件，再把当时攒下的事件一起带走，每行一个 JSON。"""
    try:
        first = await asyncio.wait_for(events.get(), timeout)
    except TimeoutError:
        return PlainTextResponse("", status_code=204)
    got = [first]
    while not events.empty():
        got.append(events.get_nowait())
    return PlainTextResponse("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in got))


@agent.get("/status")
async def status():
    return {
        "in_call": call is not None,
        "reconnecting": call is not None and call.reconnecting,
        "muted": call is not None and call.muted,
        "pending_events": events.qsize(),
        "voice": voice,
        "voices": voices(),
    }


# 通话内容不落盘：pipecat 在 DEBUG 级会把要念的句子打进日志，所以只留 INFO 以上
LOG_LEVEL = "INFO"


def quiet_logs():
    logger.remove()
    logger.add(sys.stderr, level=LOG_LEVEL)


async def serve():
    SOCK.parent.mkdir(parents=True, exist_ok=True)
    SOCK.parent.chmod(0o700)
    SOCK.unlink(missing_ok=True)
    servers = [
        # ws ping：手机那头没了（中继断了、TCP 没收到 FIN）也能在 10 秒内发现，开始算宽限期
        uvicorn.Server(uvicorn.Config(phone, host="127.0.0.1", port=PORT, ws_ping_interval=5, ws_ping_timeout=5)),
        uvicorn.Server(uvicorn.Config(agent, uds=str(SOCK), log_level="warning")),
    ]
    logger.info(f"通话：http://127.0.0.1:{PORT}/  agent 接口：{SOCK}")
    # 两个 server 各自接管 SIGINT；后装的先退，退出时把信号还给前一个，所以 Ctrl-C 两个都会停
    await asyncio.gather(*(s.serve() for s in servers))


def main():
    global ASR, TTS, voice
    quiet_logs()
    if not 0 <= LEAD_S <= 2:
        raise SystemExit(f"WALKIE_LEAD_S={LEAD_S}：要在 0 到 2 秒之间，0.3 到 0.5 比较合适")
    if GRACE_S < 0:
        raise SystemExit(f"WALKIE_GRACE_S={GRACE_S}：不能是负的；0 就是一断就算挂断")
    if not voices():
        raise SystemExit(f"还没有声音：先跑 spike/design_voices.py 生成（{VOICES}）")
    voice = os.environ.get("WALKIE_VOICE", voices()[0])
    if voice not in voices():
        raise SystemExit(f"WALKIE_VOICE={voice} 不在 {VOICES} 里，可选：{', '.join(voices())}")
    ASR, TTS = load_models()
    logger.info("模型已加载")
    asyncio.run(serve())


if __name__ == "__main__":
    main()
