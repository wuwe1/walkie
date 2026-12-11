"""通话端口的冒烟测试：不加载模型（不念、不识别），只看页面、WebSocket 和给 agent 的事件。"""

import asyncio
import json
import socket
from contextlib import asynccontextmanager

import aiohttp
import uvicorn

from walkie import server

GRACE = 0.5


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def running():
    """起通话端口；事件队列和通话状态每次都从空开始。"""
    server.events = asyncio.Queue()
    server.call = None
    server.voice = "test"
    server.GRACE_S = GRACE
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(server.phone, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    try:
        async with aiohttp.ClientSession() as http:
            yield http, f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await task


async def next_event(timeout: float = 3) -> dict:
    return await asyncio.wait_for(server.events.get(), timeout)


async def recv_message(ws, timeout: float = 3) -> dict:
    """下一条 MessageFrame（跳过音频等别的帧）。"""
    from pipecat.frames.protobufs import frames_pb2 as pb

    async with asyncio.timeout(timeout):
        async for m in ws:
            f = pb.Frame.FromString(m.data)
            if f.WhichOneof("frame") == "message":
                return json.loads(f.message.data)
    raise AssertionError("连接关了，没等到消息")


def message(obj: dict) -> bytes:
    from pipecat.frames.protobufs import frames_pb2 as pb

    f = pb.Frame()
    f.message.data = json.dumps(obj)
    return f.SerializeToString()


def test_page_and_scripts_are_served_fresh():
    async def go():
        async with running() as (http, base):
            for path in ("/", "/web/call.js", "/web/lever.js", "/web/protobuf.js", "/web/audio-output-processor.js"):
                async with http.get(base + path) as r:
                    assert r.status == 200, path
                    assert r.headers["Cache-Control"] == "no-cache", path
            async with http.get(base + "/start") as r:
                assert r.status in (404, 405)  # prebuilt 的 /start 不在了

    asyncio.run(go())


def test_ping_pong_and_mute():
    async def go():
        async with running() as (http, base):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                assert await next_event() == {"t": "connected"}
                await ws.send_bytes(message({"ping": 42}))
                assert await recv_message(ws) == {"pong": 42}
                await ws.send_bytes(message({"gate": "muted"}))
                await ws.send_bytes(message({"ping": 43}))
                assert await recv_message(ws) == {"pong": 43}  # 消息按顺序处理，这时静音已经生效
                assert (await server.status())["muted"] is True

    asyncio.run(go())


def test_reconnect_within_grace_sends_no_events():
    async def go():
        async with running() as (http, base):
            url = base.replace("http", "ws") + "/ws"
            async with http.ws_connect(url):
                assert await next_event() == {"t": "connected"}
            await asyncio.sleep(GRACE / 3)
            assert (await server.status())["reconnecting"] is True
            async with http.ws_connect(url) as ws:
                await ws.send_bytes(message({"ping": 1}))
                await recv_message(ws)
                assert server.events.empty()
                assert (await server.status())["reconnecting"] is False
            assert await next_event(GRACE * 3) == {"t": "hangup"}  # 这次没再接上
            assert (await server.status())["in_call"] is False

    asyncio.run(go())


def test_heard_goes_to_the_agent_and_the_page():
    """页面靠 {"heard"} 亮"想"、放进转写栏：识别出一句，agent 和页面都要收到。"""
    from pipecat.frames.frames import TranscriptionFrame

    async def go():
        async with running() as (http, base):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                assert await next_event() == {"t": "connected"}
                await server.call.conn.worker.queue_frame(TranscriptionFrame("帮我看看 CI", "u", "t"))
                assert await recv_message(ws) == {"heard": "帮我看看 CI"}
                assert await next_event() == {"t": "heard", "text": "帮我看看 CI"}

    asyncio.run(go())


def test_speak_tells_the_page_each_sentence_before_speaking_it():
    from pipecat.frames.frames import OutputTransportMessageUrgentFrame, TTSSpeakFrame

    class Worker:
        async def queue_frames(self, frames):
            self.frames = list(frames)

    worker = Worker()
    asyncio.run(server.PipelineConnection(worker).speak(["好。", "我看看。"]))
    got = [(type(f), getattr(f, "message", None) or f.text) for f in worker.frames]
    assert got == [
        (OutputTransportMessageUrgentFrame, {"say": "好。"}),
        (TTSSpeakFrame, "好。"),
        (OutputTransportMessageUrgentFrame, {"say": "我看看。"}),
        (TTSSpeakFrame, "我看看。"),
    ]


def test_hangup_from_the_page_is_immediate():
    async def go():
        async with running() as (http, base):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                assert await next_event() == {"t": "connected"}
                await ws.send_bytes(message({"hangup": True}))
                assert await next_event(GRACE / 2) == {"t": "hangup"}
            await asyncio.sleep(GRACE * 1.5)
            assert server.events.empty()  # 关连接不会再报一次

    asyncio.run(go())


def test_what_was_said_never_reaches_the_log():
    """通话内容不落盘：按线上的日志级别收日志，听到的原话不能出现在里面。"""
    from loguru import logger
    from pipecat.frames.frames import TranscriptionFrame

    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level=server.LOG_LEVEL)

    async def go():
        async with running() as (http, base):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                assert await next_event() == {"t": "connected"}
                await server.call.conn.worker.queue_frame(TranscriptionFrame("机密的一句话", "u", "t"))
                assert await recv_message(ws) == {"heard": "机密的一句话"}

    try:
        asyncio.run(go())
    finally:
        logger.remove(sink)
    assert lines and not any("机密的一句话" in l for l in lines)
