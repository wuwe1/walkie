"""通话端口和会话接口的冒烟测试：不加载模型。TTS 换成假的（记下收到的文字，回一段静音）。"""

import asyncio
import json
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import uvicorn
from pipecat.frames.frames import TranscriptionFrame, TTSAudioRawFrame, VADUserStartedSpeakingFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService

from walkie import server
from walkie.bridge import Bridge

GRACE = 0.5


class FakeTTS(TTSService):
    """记下要念的每一句；每句回 seconds 秒的静音，合成要 delay 秒。"""

    said: list[str] = []
    delay = 0.0
    seconds = 0.1

    def __init__(self, *, model, voice: str, **kwargs):
        super().__init__(push_start_frame=True, push_stop_frames=True,
                         settings=TTSSettings(model="fake", voice=voice, language=None), **kwargs)

    async def run_tts(self, text: str, context_id: str):
        FakeTTS.said.append(text)
        await asyncio.sleep(FakeTTS.delay)
        audio = b"\0\0" * int(self.sample_rate * FakeTTS.seconds)
        yield TTSAudioRawFrame(audio=audio, sample_rate=self.sample_rate, num_channels=1, context_id=context_id)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def running():
    """起通话端口和会话接口；通话和桥每次都从空开始。"""
    server.bridge = Bridge()
    server.call = None
    server.voice = "test"
    server.GRACE_S = GRACE
    server.Qwen3TTSService = FakeTTS
    FakeTTS.said, FakeTTS.delay, FakeTTS.seconds = [], 0.0, 0.1
    port = free_port()
    state = tempfile.TemporaryDirectory(prefix="w")  # 不用 pytest 的 tmp_path：太长，超过 unix socket 路径的上限
    sock = str(Path(state.name) / "agent.sock")
    servers = [
        uvicorn.Server(uvicorn.Config(server.phone, host="127.0.0.1", port=port, log_level="warning")),
        uvicorn.Server(uvicorn.Config(server.agent, uds=sock, log_level="warning")),
    ]
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    while not all(s.started for s in servers):
        assert not any(t.done() for t in tasks), "服务没起来"
        await asyncio.sleep(0.01)
    try:
        async with aiohttp.ClientSession() as http, \
                aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=sock)) as local:
            yield http, f"http://127.0.0.1:{port}", local
    finally:
        for s in servers:
            s.should_exit = True
        await asyncio.gather(*tasks)
        state.cleanup()


async def take(local, timeout: float = 3) -> list[dict]:
    async with local.get(f"http://walkie/next?timeout={timeout}") as r:
        return [json.loads(line) for line in (await r.text()).splitlines()]


async def take_until(local, pred, timeout: float = 3) -> list[dict]:
    """取消息，直到取到满足 pred 的一条；返回一路上取到的全部。"""
    got: list[dict] = []
    async with asyncio.timeout(timeout):
        while not any(pred(e) for e in got):
            got += await take(local, timeout)
    return got


def user_messages(events: list[dict]) -> list[dict]:
    return [e["message"] for e in events if e.get("message", {}).get("role") == "ROLE_USER"]


async def recv_message(ws, timeout: float = 3, skip=("say",)) -> dict:
    """下一条 MessageFrame（跳过音频等别的帧，也跳过 skip 里的消息）。"""
    from pipecat.frames.protobufs import frames_pb2 as pb

    async with asyncio.timeout(timeout):
        async for m in ws:
            f = pb.Frame.FromString(m.data)
            if f.WhichOneof("frame") == "message":
                msg = json.loads(f.message.data)
                if not any(k in msg for k in skip):
                    return msg
    raise AssertionError("连接关了，没等到消息")


def message(obj: dict) -> bytes:
    from pipecat.frames.protobufs import frames_pb2 as pb

    f = pb.Frame()
    f.message.data = json.dumps(obj)
    return f.SerializeToString()


async def hear(text: str) -> None:
    await server.call.conn.worker.queue_frame(TranscriptionFrame(text, "u", "t"))


def test_page_and_scripts_are_served_fresh():
    async def go():
        async with running() as (http, base, _):
            for path in ("/", "/web/call.js", "/web/lever.js", "/web/protobuf.js", "/web/audio-output-processor.js"):
                async with http.get(base + path) as r:
                    assert r.status == 200, path
                    assert r.headers["Cache-Control"] == "no-cache", path
            async with http.get(base + "/start") as r:
                assert r.status in (404, 405)  # prebuilt 的 /start 不在了

    asyncio.run(go())


def test_ping_pong_and_mute():
    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                [connected] = await take(local)
                assert connected["call"]["state"] == "connected"
                await ws.send_bytes(message({"ping": 42}))
                assert await recv_message(ws) == {"pong": 42}
                await ws.send_bytes(message({"gate": "muted"}))
                await ws.send_bytes(message({"ping": 43}))
                assert await recv_message(ws) == {"pong": 43}  # 消息按顺序处理，这时静音已经生效
                assert (await server.status())["call"]["muted"] is True

    asyncio.run(go())


def test_reconnect_within_grace_is_invisible_to_the_session():
    async def go():
        async with running() as (http, base, local):
            url = base.replace("http", "ws") + "/ws"
            async with http.ws_connect(url):
                [connected] = await take(local)
            await asyncio.sleep(GRACE / 3)
            assert (await server.status())["call"]["state"] == "reconnecting"
            async with http.ws_connect(url) as ws:
                await ws.send_bytes(message({"ping": 1}))
                await recv_message(ws)
                assert await take(local, 0.1) == []
                assert (await server.status())["call"]["state"] == "connected"
            [ended] = await take(local, GRACE * 3)  # 这次没再接上
            assert ended == {"call": {"contextId": connected["call"]["contextId"], "state": "ended"}}
            assert (await server.status())["call"] is None

    asyncio.run(go())


def test_hangup_from_the_page_is_immediate():
    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                await take(local)
                await ws.send_bytes(message({"hangup": True}))
                [ended] = await take(local, GRACE / 2)
                assert ended["call"]["state"] == "ended"
            assert await take(local, GRACE * 1.5) == []  # 关连接不会再报一次

    asyncio.run(go())


def test_every_sentence_goes_to_the_session_and_the_page():
    """页面靠 {"heard"} 亮"想"、放进转写栏；会话收到 A2A 的 user Message。"""

    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                [connected] = await take(local)
                await hear("帮我看看 CI")
                assert await recv_message(ws) == {"heard": "帮我看看 CI"}
                [m] = user_messages(await take(local))
                assert m["parts"] == [{"text": "帮我看看 CI"}]
                assert m["contextId"] == connected["call"]["contextId"]
                assert m["metadata"] == {"walkie/front": {"handled": "none"}}


def test_reply_is_spoken_verbatim():
    """S5：reply 的文字原样交给 TTS，只按句切开。"""
    text = "看了，手机只能连三台。端口是 22 和 443！其余的都关了"

    async def go():
        async with running() as (http, base, local):
            async with local.post("http://walkie/reply", data=text.encode()) as r:
                assert r.status == 409 and (await r.json())["exit"] == 5  # 不在通话中，不排队
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                async with local.post("http://walkie/reply", data=text.encode()) as r:
                    m = (await r.json())["message"]
                assert m["role"] == "ROLE_AGENT" and m["parts"] == [{"text": text}]
                await asyncio.sleep(0.5)
                said = FakeTTS.said
                assert said == ["看了，手机只能连三台。", "端口是 22 和 443！", "其余的都关了"]
                assert "".join(said) == text

    asyncio.run(go())


def test_task_say_is_spoken_and_unspeakable_text_is_refused():
    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                async with local.post("http://walkie/task", json={"title": "改配置", "say": "好，我开始改。"}) as r:
                    task = (await r.json())["task"]
                assert task["status"]["state"] == "TASK_STATE_WORKING"
                assert task["metadata"] == {"walkie/title": "改配置"}
                async with local.post(f"http://walkie/task/{task['id']}",
                                      json={"state": "completed", "say": "改好了，见 `config.toml`"}) as r:
                    assert r.status == 400 and (await r.json())["exit"] == 2
                async with local.post(f"http://walkie/task/{task['id']}",
                                      json={"state": "completed", "say": "改好了。"}) as r:
                    event = (await r.json())["statusUpdate"]
                assert event["status"]["state"] == "TASK_STATE_COMPLETED"
                assert event["status"]["message"]["parts"] == [{"text": "改好了。"}]
                await asyncio.sleep(0.3)
                assert FakeTTS.said == ["好，我开始改。", "改好了。"]

    asyncio.run(go())


def test_an_interrupted_reply_comes_back_with_where_it_stopped():
    """用户开口打断：没念完的句子丢掉，会话收到原消息，带 walkie/interruptedAt（念到第几个字）。"""

    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                FakeTTS.delay = 0.3
                async with local.post("http://walkie/reply", data="第一句。第二句。第三句。".encode()) as r:
                    m = (await r.json())["message"]
                await asyncio.sleep(0.45)  # 第一句念完，第二句还在合成
                await server.call.conn.worker.queue_frame(VADUserStartedSpeakingFrame())
                [receipt] = [e["message"] for e in await take(local)]
                assert receipt["messageId"] == m["messageId"]
                assert receipt["metadata"] == {"walkie/interruptedAt": len("第一句。")}
                await asyncio.sleep(0.8)
                assert "第三句。" not in FakeTTS.said

    asyncio.run(go())


def test_a_new_next_supersedes_the_one_still_waiting():
    async def go():
        async with running() as (http, base, local):
            first = asyncio.create_task(take(local, 5))
            await asyncio.sleep(0.2)
            second = asyncio.create_task(take(local, 5))
            assert await asyncio.wait_for(first, 1) == []
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                [connected] = await asyncio.wait_for(second, 2)
                assert connected["call"]["state"] == "connected"

    asyncio.run(go())


def test_what_was_said_never_reaches_the_log():
    """通话内容不落盘：按线上的日志级别收日志，听到的原话和会话的话都不能出现在里面。"""
    from loguru import logger

    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level=server.LOG_LEVEL)

    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                await take(local)
                await hear("机密的一句话")
                assert await recv_message(ws) == {"heard": "机密的一句话"}
                await take_until(local, lambda e: "message" in e)
                async with local.post("http://walkie/reply", data="机密的回话。".encode()) as r:
                    assert r.status == 200
                await asyncio.sleep(0.3)

    try:
        asyncio.run(go())
    finally:
        logger.remove(sink)
    assert lines and not any(s in l for l in lines for s in ("机密的一句话", "机密的回话"))
