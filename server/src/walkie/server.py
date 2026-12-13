"""通话服务：手机的网页经 WebSocket 打进来，Qwen3-ASR 听、Qwen3-TTS 说，前台先接话，后面接一个 agent 会话。

为什么不用 WebRTC：手机上的 tailscale 如果跑在别的 VPN 里，就不是系统网卡，Safari 的 ICE 候选只有
那个 VPN 的 TUN 地址和代理出口，没有 tailnet 地址。所以音频也走网页那条 HTTPS：wss://<本机>.ts.net/ws。

页面是自己写的（仓库的 web/，不打进 Python 包），/ 给页面，/ws 给 WebSocket。不用 Pipecat 的 prebuilt 网页和 runner：prebuilt
断线从不重连、播放没有 jitter buffer；runner 要 bot() 写在 __main__ 里，还要覆盖它的 /start。

一轮话的路线：turn 判断（turns）等用户说完、整轮识别，交给前台（front）。前台自己答，或者写一段话开个 Task
交给桥（bridge）；前台没接上才把原话交过去。会话用 `walkie next`（或者 `walkie channel`）取走，
用 `walkie reply` / `walkie task` 回话：在通话中就念，挂断了就留到下次接通先说。挂断时前台写个摘要交给会话。
会话不在这个进程里，所以电话那头可以是任何会跑命令的东西（比如一个 Claude Code 会话）。

跑法：WALKIE_PORT=7860 python -I -m walkie.server [--record]
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import OutputTransportMessageUrgentFrame, TTSUpdateSettingsFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.services.settings import TTSSettings
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams
from pipecat.workers.runner import WorkerRunner

from walkie import ROOT, STATE
from walkie.bridge import SPOKEN_STATE, Bridge, BridgeError, Usage
from walkie.call import Call
from walkie.floor import Floor, Speech, Spoken, Utterance, sentences
from walkie.front import CANNED, GREETING, NOBODY, NOBODY_SAID, Front
from walkie.qwen import VOICES, Qwen3TTSService, can, load_models, voices
from walkie.transport import PhoneSerializer, PhoneTransport
from walkie.turns import VAD_STOP_S, Judge, Recorder, Turns



def page_dir(root: Path) -> Path:
    """通话页在仓库的 web/ 里。找不到就别起来：起来了手机也只能打开一个 404。"""
    web = root / "web"
    if not (web / "index.html").is_file():
        raise RuntimeError(f"找不到通话页 {web / 'index.html'}：walkie 要在整个仓库里跑，server/ 旁边要有 web/")
    return web


WEB = page_dir(ROOT)
PORT = int(os.environ.get("WALKIE_PORT", "7860"))
# 下行音频最多比手机的播放进度领先几秒（send-ahead，见 transport.SendAheadOutput）。
# 按实测的 ping 轨迹模拟：0.5s 时 60 秒里没有断音，0.3s 时 8 秒的回复有 15% 会断一下
LEAD_S = float(os.environ.get("WALKIE_LEAD_S", "0.5"))
# 断线后等几秒重连（见 call.Call）：这期间接上来还是同一通电话，会话收不到 ended / connected
GRACE_S = float(os.environ.get("WALKIE_GRACE_S", "15"))

TTS = JUDGE = None  # main() 里加载
RECORDER: Recorder | None = None  # 录音模式（--record）才有；没有就不落盘
voice = ""  # 下一通电话也沿用；重启服务回到 WALKIE_VOICE

bridge = Bridge()
front = Front(key=os.environ.get("DEEPSEEK_API_KEY"))
call: Call | None = None  # 同一时间只有一通电话
held: list[Speech] = []  # 挂断以后会话说的话：下次接通，问候完先说
_turn = asyncio.Lock()  # 一轮一轮来：前台的回复和交给会话的顺序都跟用户说的顺序一致
_background: set[asyncio.Task] = set()


class PipelineConnection:
    """一条 WebSocket 连接和它的 pipeline（call.Connection）。"""

    def __init__(self, worker: PipelineWorker, floor: Floor):
        self.worker = worker
        self.floor = floor

    async def speak(self, items: list[Speech]) -> None:
        await self.floor.speak(items)

    async def close(self) -> None:
        await self.worker.cancel()


async def say(items: list[Speech]) -> bool:
    """念给手机那边听，返回是不是在通话中。挂断了的话，会话说的留到下次接通先说，前台说的丢掉。"""
    if call is not None:
        await call.say(items)  # 手机正在重连就先攒着，接回来再念
        return True
    held.extend(s for s in items if s.utterance.message is not None)
    return False


async def heard(text: str) -> None:
    """用户说完一轮：前台接话，要会话做的写成 Task 交过去；前台没接上，原话交给会话。

    没有会话在接时交过去的事攒着，等会话接上一起取走；前台得跟用户直说，它没说就补念一句 NOBODY。
    """
    async with _turn:
        mine = Utterance()
        at = 0

        async def speak(t: str, canned: bool) -> None:
            nonlocal at
            if canned:  # 预合成的短句自成一段：它被打断，不影响前台接着说
                await say([Speech(t, Utterance())])
            else:
                await say([Speech(t, mine, at)])
                at += len(t)

        attached = bridge.attached()
        outcome = await front.answer(text, bridge.brief(), speak)
        if call is None:
            return
        if not attached and outcome.handled in ("dispatched", "acked") and not NOBODY_SAID.search(outcome.reply):
            await speak(NOBODY, True)
        for d in outcome.dispatches:
            bridge.dispatch(d, outcome.meta())
        if outcome.dispatches:
            await send_tasks()
        if outcome.forward:
            bridge.user_message(text, outcome.meta())


async def send_tasks(conn: PipelineConnection | None = None) -> None:
    """任务列表发给手机（控制消息 tasks）：接通、重连时，和任务有变动时。断着就不发，接回来会再发。"""
    conn = conn or (call.conn if call is not None else None)
    if isinstance(conn, PipelineConnection):
        await conn.worker.queue_frame(OutputTransportMessageUrgentFrame(message={"tasks": bridge.phone_tasks()}))


def spoken(s: Speech) -> None:
    front.note("前台" if s.utterance.message is None else "助手", s.text)


def cut(utterances: list[Utterance]) -> None:
    for u in utterances:
        if u.message is not None:
            bridge.interrupted(u.message, u.cut_at)


def call_ended():
    global call
    call = None
    context_id = bridge.end_call()
    said = list(front.history)
    if not any(who == "用户" for who, _ in said):
        return  # 用户一句话也没说：不用摘要
    background(summarize(context_id, said))


async def summarize(context_id: str | None, said: list[tuple[str, str]]) -> None:
    """挂断后把这通电话的摘要交给会话。前台写不成，就只列这通电话开过的任务。"""
    tasks = [t for t in bridge.tasks.values() if t.context_id == context_id]
    listed = "\n".join(f"- {t.id}「{t.title}」{SPOKEN_STATE[t.state]}" for t in tasks)
    text = await front.summarize(said, f"交给助手的任务：\n{listed or '（没有）'}")
    if text is None:
        text = "前台没写成摘要。" + (f"这通电话开过的任务：\n{listed}" if tasks else "这通电话没开任务。")
    bridge.summary(context_id, text)
    logger.info(f"摘要交给会话了，{len(text)} 字")  # 不记内容


def background(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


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


class PageFiles(StaticFiles):
    """只给 web/ 顶层的文件：web/tests/ 是通话页的 Node 测试，不给手机。"""

    def lookup_path(self, path: str):
        return ("", None) if os.sep in path else super().lookup_path(path)


phone.mount("/web", PageFiles(directory=WEB), name="web")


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
    floor = Floor(on_heard=heard, on_spoken=spoken, on_cut=cut)
    pipeline = Pipeline(
        [
            transport.input(),
            # 停顿 0.2s 只是触发一次判断；说完没有由 Turns 定
            VADProcessor(vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=VAD_STOP_S))),
            Turns(judge=JUDGE, recorder=RECORDER),
            floor,
            Qwen3TTSService(model=TTS, voice=voice),
            transport.output(),
            Spoken(floor),
        ]
    )
    # 会话想一轮可能要几十秒，不能因为"没人说话"就把电话挂了。页面不说 RTVI，不要它的消息
    conn = PipelineConnection(PipelineWorker(pipeline, idle_timeout_secs=None, enable_rtvi=False), floor)

    @transport.event_handler("on_client_connected")
    async def on_connected(_transport, _client):
        global call
        if RECORDER is not None:  # 页面一直亮着"录音中"
            await conn.worker.queue_frame(OutputTransportMessageUrgentFrame(message={"recording": True}))
        await send_tasks(conn)
        if call is None:
            call = Call(conn, grace_s=GRACE_S, on_end=call_ended)
            front.history.clear()
            bridge.start_call()
            # 问候完先说挂断以后会话留的话。不在这里等：pipeline 还在启动，念的话要等 StartFrame 走到 Floor
            greet = [Speech(GREETING, Utterance()), *held]
            held.clear()
            background(call.say(greet))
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


# 会话用的接口不挂在通话端口上：通话端口要经 tailscale serve 给手机，挂在那里，手机那边的人也能替会话说话、
# 偷听会话收到的话。所以单开一个 unix socket，放在只有本人能进的目录里，tailscale serve 怎么配都暴露不到它。
SOCK = STATE / "agent.sock"
agent = FastAPI()


@agent.exception_handler(BridgeError)
async def bridge_error(_request: Request, e: BridgeError):
    return JSONResponse({"error": str(e), "exit": e.exit}, status_code=e.status)


async def text_body(request: Request) -> str:
    return (await request.body()).decode().strip()


@agent.get("/next")
async def next_(request: Request, timeout: float = 600):
    """阻塞到有消息，一次带走攒下的全部，每行一个 JSON（A2A 的 StreamResponse 形状，外加通话状态行）。"""
    got = await bridge.take(timeout, request.headers.get("x-walkie-session"), request.is_disconnected)
    return PlainTextResponse("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in got))


async def say_message(message: dict) -> dict:
    """原样念会话的一条 Message：只按句切开，一个字不改。挂断了就留到下次接通先说，返回里带 held。"""
    live = await say(sentences(message["parts"][0]["text"], Utterance(message)))
    return {} if live else {"held": True}


@agent.post("/reply")
async def reply(request: Request):
    message = bridge.agent_message(await text_body(request))
    return {"message": message, **await say_message(message)}


async def say_for_task(event: dict) -> dict:
    status = event["statusUpdate"]["status"]
    return await say_message(status["message"]) if "message" in status else {}


@agent.post("/task")
async def task_new(request: Request):
    body = await request.json()
    task, event = bridge.new_task(body.get("title", ""), body.get("say"))
    await send_tasks()
    return {"task": task.a2a(), **await say_for_task(event)}


@agent.post("/task/{task_id}")
async def task_update(task_id: str, request: Request):
    body = await request.json()
    event = bridge.update_task(task_id, body.get("state", ""), body.get("say"))
    await send_tasks()
    return {**event, **await say_for_task(event)}


@agent.post("/voice")
async def set_voice(request: Request):
    """换音色：正在通话就立刻生效，之后的电话也沿用。预合成的短句跟着重新合成。"""
    global voice
    name = await text_body(request)
    if name not in voices():
        raise Usage(f"没有声音 {name!r}，可选：{', '.join(voices())}")
    voice = name
    if call is not None and isinstance(call.conn, PipelineConnection):
        await call.conn.worker.queue_frame(TTSUpdateSettingsFrame(delta=TTSSettings(voice=name)))
    if TTS is not None:
        await asyncio.to_thread(can, TTS, name, CANNED)
    return {"voice": voice}


@agent.get("/status")
async def status():
    state = None
    if call is not None:
        state = {
            "contextId": bridge.context_id,
            "state": "reconnecting" if call.reconnecting else "connected",
            "muted": call.muted,
        }
    return {"call": state, **bridge.status(), "held": len({id(s.utterance) for s in held}),
            "front": front.state(), "voice": voice, "voices": voices()}


# 通话内容不落盘（录音模式除外）：pipecat 在 DEBUG 级会把要念的句子打进日志，所以只留 INFO 以上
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
    rec = f"  录音：{RECORDER.root}" if RECORDER else ""
    logger.info(f"通话：http://127.0.0.1:{PORT}/  会话接口：{SOCK}  前台：{front.state()}{rec}")
    # 两个 server 各自接管 SIGINT；后装的先退，退出时把信号还给前一个，所以 Ctrl-C 两个都会停
    await asyncio.gather(*(s.serve() for s in servers))


def main():
    global TTS, JUDGE, RECORDER, voice
    p = argparse.ArgumentParser(prog="walkie serve")
    p.add_argument("--record", action="store_true",
                   help=f"录音模式：每一轮的音频、各模型的打分和决定存进 {STATE / 'recordings'}（0700），给 walkie replay 调阈值")
    args = p.parse_args()
    quiet_logs()
    if not 0 <= LEAD_S <= 2:
        raise SystemExit(f"WALKIE_LEAD_S={LEAD_S}：要在 0 到 2 秒之间，0.3 到 0.5 比较合适")
    if GRACE_S < 0:
        raise SystemExit(f"WALKIE_GRACE_S={GRACE_S}：不能是负的；0 就是一断就算挂断")
    if not voices():
        raise SystemExit(f"还没有声音：先跑 walkie design-voices 生成（{VOICES}）")
    voice = os.environ.get("WALKIE_VOICE", voices()[0])
    if voice not in voices():
        raise SystemExit(f"WALKIE_VOICE={voice} 不在 {VOICES} 里，可选：{', '.join(voices())}")
    asr, TTS = load_models()
    JUDGE = Judge(asr)
    JUDGE.warm()
    can(TTS, voice, CANNED)
    if args.record:
        RECORDER = Recorder(STATE / "recordings")
    logger.info("模型已加载，短句已预合成")
    asyncio.run(serve())


if __name__ == "__main__":
    main()
