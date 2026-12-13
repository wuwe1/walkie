"""通话端口和会话接口的冒烟测试：不加载模型。TTS 换成假的（记下收到的文字，回一段静音），前台指向假的 DeepSeek。"""

import asyncio
import json
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
import uvicorn
from pipecat.frames.frames import TranscriptionFrame, TTSAudioRawFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService

from fake_deepseek import deepseek
from walkie import ROOT, server
from walkie.bridge import Bridge
from walkie.floor import BargeIn
from walkie.front import FILLER, GREETING, NOBODY, Front
from walkie.turns import Recorder

GRACE = 0.5
# 客户端（通话页、App）和服务端之间的控制消息，三边的测试对照同一份
CONTROL = json.loads((ROOT / "protocol" / "control.json").read_text())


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
async def running(front: Front | None = None, recorder: Recorder | None = None):
    """起通话端口和会话接口；通话、桥、前台每次都从空开始。"""
    server.RECORDER = recorder
    server.bridge = Bridge()
    server.front = front or Front(key=None)
    server._turn = asyncio.Lock()
    server.call = None
    server.held = []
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


async def recv_message(ws, timeout: float = 3, skip=("say", "tasks")) -> dict:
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


def message(obj: dict | str) -> bytes:
    """页面发的 MessageFrame；给字符串就原样发这段 JSON。"""
    from pipecat.frames.protobufs import frames_pb2 as pb

    f = pb.Frame()
    f.message.data = obj if isinstance(obj, str) else json.dumps(obj)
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
            async with http.get(base + "/web/tests/page.test.mjs") as r:
                assert r.status == 404  # web/tests/ 是测试，不给手机
            async with http.get(base + "/start") as r:
                assert r.status in (404, 405)  # prebuilt 的 /start 不在了

    asyncio.run(go())


def test_the_page_comes_from_the_repo_and_its_absence_stops_the_server(tmp_path):
    assert server.WEB == ROOT / "web"
    with pytest.raises(RuntimeError, match="找不到通话页"):
        server.page_dir(tmp_path)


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


def test_control_messages_follow_the_protocol():
    """protocol/control.json：客户端发的每一条都认，服务端发的和约定的一样。"""
    up = CONTROL["upstream"]
    down = {k: json.loads(d["json"]) for d in CONTROL["downstream"] for k in d["reads"]}

    async def go():
        with tempfile.TemporaryDirectory() as d:
            async with running(recorder=Recorder(Path(d) / "recordings")) as (http, base, local):
                async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                    await take(local)
                    assert await recv_message(ws) == down["recording"]
                    await ws.send_bytes(message(up["ping"]))
                    assert await recv_message(ws) == down["pong"]  # 约定里 ping、pong 是同一个时间戳
                    for gate, muted in (("muted", True), ("open", False)):
                        await ws.send_bytes(message(up[gate]))
                        await ws.send_bytes(message(up["ping"]))
                        await recv_message(ws)  # 消息按顺序处理，这时 gate 已经生效
                        assert server.call.muted is muted
                    await hear(down["heard"]["heard"])
                    assert await recv_message(ws) == down["heard"]
                    async with local.post("http://walkie/reply", data=down["say"]["say"].encode()) as r:
                        assert r.status == 200
                    while (await recv_message(ws, skip=("recording", "heard", "pong", "tasks"))) != down["say"]:
                        pass  # 先是问候、垫话
                    await ws.send_bytes(message(up["hangup"]))
                    await take_until(local, lambda e: e.get("call", {}).get("state") == "ended", GRACE / 2)

    asyncio.run(go())


def test_the_phone_gets_the_task_list_on_connect_and_whenever_it_changes():
    """控制消息 tasks：接通时发一次，前台开任务、会话开任务和改状态时都整个再发。形状照 protocol/control.json。"""
    clean = [json.loads(d["json"]) for d in CONTROL["downstream"]
             if "tasks" in d["reads"] and json.loads(d["json"]) == d["reads"]]
    empty, two = clean
    replies = ["转好，我让它去查。\n【查明天上海天气】用户想知道明天上海会不会下雨。"]

    async def tasks(ws):
        return await recv_message(ws, skip=("say", "heard"))

    async def go():
        async with deepseek(replies) as url, running(Front(url=url, key="k")) as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                assert await tasks(ws) == empty
                await take(local)
                await hear("明天上海下雨吗")
                assert await tasks(ws) == {"tasks": [{"id": "t-1", "title": "查明天上海天气", "state": "working"}]}
                async with local.post("http://walkie/task", json={"title": "跑测试"}) as r:
                    assert r.status == 200
                assert [t["state"] for t in (await tasks(ws))["tasks"]] == ["working", "working"]
                async with local.post("http://walkie/task/t-1", json={"state": "completed"}) as r:
                    assert r.status == 200
                await tasks(ws)
                async with local.post("http://walkie/task/t-2", json={"state": "input-required", "say": "跑哪个？"}):
                    pass
                assert await tasks(ws) == two
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:  # 重连：再发一次
                assert await tasks(ws) == two

    asyncio.run(go())


def test_a_new_call_is_greeted_with_the_canned_phrase():
    async def go():
        async with running() as (http, base, _):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                assert await recv_message(ws, skip=("tasks",)) == {"say": GREETING}

    asyncio.run(go())


def test_recording_mode_is_shown_on_the_page_on_every_connection():
    async def go():
        with tempfile.TemporaryDirectory() as d:
            async with running(recorder=Recorder(Path(d) / "recordings")) as (http, base, _):
                for _ in range(2):  # 重连也再说一遍
                    async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                        assert await recv_message(ws) == {"recording": True}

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


def test_without_the_front_every_sentence_goes_to_the_session():
    """前台没开（没有 key）：念预合成的"嗯。"，这句标 handled: none 交给会话；页面也收到 heard。"""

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
                assert FILLER in FakeTTS.said

    asyncio.run(go())


def test_the_front_hands_the_session_tasks_not_the_raw_turns():
    """前台答了的不交给会话；转的，会话收到的是前台写的 Task，不是原话。前台念的话都念了。"""
    replies = ["答你好，我在。", "转好，我让它看看。\n【看 CI】用户想知道 CI 为什么挂了，看完告诉他。", "答"]

    async def go():
        async with deepseek(replies) as url, running(Front(url=url, key="k")) as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                [connected] = await take(local)
                for text in ("喂", "帮我看看 CI", "嗯"):
                    await hear(text)
                [event] = await take_until(local, lambda e: "task" in e)
                task = event["task"]
                assert task["contextId"] == connected["call"]["contextId"]
                assert task["metadata"] == {"walkie/title": "看 CI"}
                [request] = task["history"]
                assert request["parts"] == [{"text": "用户想知道 CI 为什么挂了，看完告诉他。"}]
                assert request["metadata"] == {"walkie/front": {"handled": "dispatched", "reply": "好，我让它看看。"}}
                assert await take(local, 0.3) == []  # 原话一句也没交过去
                await asyncio.sleep(0.3)
                assert [s for s in FakeTTS.said if s != GREETING] == ["你好，我在。", "好，我让它看看。"]

    asyncio.run(go())


def test_with_nobody_attached_the_user_is_told_and_the_task_waits_for_the_session():
    """#17：没有会话来取过。前台说"我让它去查"，server 补一句没人接；前台自己说了就不补。Task 照开，会话接上时一起取走。"""
    replies = ["转好，我让它去查。\n【查天气】用户想知道明天上海会不会下雨。",
               "转电脑那边现在没人接，我先记下，接上了就办。\n【看 CI】用户想知道 CI 为什么挂了。"]

    async def go():
        async with deepseek(replies) as url, running(Front(url=url, key="k")) as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                while server.call is None:  # 不用 take 等接通：那就算会话来过了
                    await asyncio.sleep(0.01)
                assert (await server.status())["agent"]["attached"] is False
                await hear("明天上海下雨吗")
                await hear("再帮我看看 CI")
                async with asyncio.timeout(3):  # 两轮都念完
                    while len([s for s in FakeTTS.said if s != GREETING]) < 3:
                        await asyncio.sleep(0.05)
                await asyncio.sleep(0.2)
                assert [s for s in FakeTTS.said if s != GREETING] == [
                    "好，我让它去查。", NOBODY, "电脑那边现在没人接，我先记下，接上了就办。"]
                got = await take(local)  # 会话接上：攒下的一起取走
                assert [e["call"]["state"] for e in got if "call" in e] == ["connected"]
                assert [e["task"]["metadata"]["walkie/title"] for e in got if "task" in e] == ["查天气", "看 CI"]
                assert (await server.status())["agent"]["attached"] is True

    asyncio.run(go())


def test_with_a_session_attached_nothing_extra_is_said():
    async def go():
        async with deepseek(["转好，我让它去查。\n【查天气】用户想知道明天上海会不会下雨。"]) as url, \
                running(Front(url=url, key="k")) as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                waiting = asyncio.create_task(take(local, 3))
                await asyncio.sleep(0.1)
                await hear("明天上海下雨吗")
                assert [e["task"]["metadata"]["walkie/title"] for e in await waiting if "task" in e] == ["查天气"]
                await asyncio.sleep(0.3)
                assert NOBODY not in FakeTTS.said

    asyncio.run(go())


def test_reply_is_spoken_verbatim():
    """S5：reply 的文字原样交给 TTS，只按句切开。"""
    text = "看了，手机只能连三台。端口是 22 和 443！其余的都关了"

    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                async with local.post("http://walkie/reply", data=text.encode()) as r:
                    body = await r.json()
                m = body["message"]
                assert m["role"] == "ROLE_AGENT" and m["parts"] == [{"text": text}] and "held" not in body
                await asyncio.sleep(0.5)
                said = [s for s in FakeTTS.said if s != GREETING]
                assert said == ["看了，手机只能连三台。", "端口是 22 和 443！", "其余的都关了"]
                assert "".join(said) == text

    asyncio.run(go())


def test_what_the_session_says_after_hangup_is_said_first_on_the_next_call():
    async def go():
        async with running() as (http, base, local):
            async with local.post("http://walkie/task", json={"title": "跑测试"}) as r:
                task = (await r.json())["task"]
            async with local.post("http://walkie/reply", data="测试在跑。".encode()) as r:
                assert r.status == 200 and (await r.json())["held"] is True
            async with local.post(f"http://walkie/task/{task['id']}",
                                  json={"state": "completed", "say": "测试都过了。"}) as r:
                assert (await r.json())["held"] is True
            assert (await server.status())["held"] == 2
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                said = [(await recv_message(ws, skip=("tasks",)))["say"] for _ in range(3)]
                assert said == [GREETING, "测试在跑。", "测试都过了。"]
            assert (await server.status())["held"] == 0

    asyncio.run(go())


def test_hangup_pushes_a_summary_to_the_session():
    replies = ["转好，我让它去查。\n【查天气】用户想知道明天上海会不会下雨。", "用户问了明天上海的天气，已交给助手去查。"]
    requests: list = []

    async def go():
        async with deepseek(replies, requests=requests) as url, running(Front(url=url, key="k")) as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                [connected] = await take(local)
                await hear("明天上海下雨吗")
                await take_until(local, lambda e: "task" in e)
                await ws.send_bytes(message({"hangup": True}))
                got = await take_until(local, lambda e: "summary" in e)
            assert got[-1] == {"summary": {"contextId": connected["call"]["contextId"],
                                           "text": "用户问了明天上海的天气，已交给助手去查。"}}
            record = requests[-1]["body"]["messages"][-1]["content"]
            assert "用户：明天上海下雨吗" in record and "「查天气」进行中" in record

    asyncio.run(go())


def test_without_the_front_the_summary_lists_the_tasks_and_a_silent_call_gets_none():
    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:  # 一句话也没说
                await take(local)
                await ws.send_bytes(message({"hangup": True}))
                await take(local)
            assert await take(local, 0.3) == []
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                await take(local)
                await hear("帮我跑一下测试")
                await take_until(local, lambda e: "message" in e)
                async with local.post("http://walkie/task", json={"title": "跑测试"}) as r:
                    assert r.status == 200
                await ws.send_bytes(message({"hangup": True}))
                got = await take_until(local, lambda e: "summary" in e)
            assert got[-1]["summary"]["text"] == "前台没写成摘要。这通电话开过的任务：\n- t-1「跑测试」进行中"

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
                assert [s for s in FakeTTS.said if s != GREETING] == ["好，我开始改。", "改好了。"]

    asyncio.run(go())


def test_an_interrupted_reply_comes_back_with_where_it_stopped():
    """用户真要说话了（BargeIn）：没念完的句子丢掉，会话收到原消息，带 walkie/interruptedAt（念到第几个字）。"""

    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                await asyncio.sleep(0.3)  # 问候念完
                FakeTTS.delay = 0.3
                async with local.post("http://walkie/reply", data="第一句。第二句。第三句。".encode()) as r:
                    m = (await r.json())["message"]
                await asyncio.sleep(0.45)  # 第一句念完，第二句还在合成
                await server.call.conn.worker.queue_frame(BargeIn())
                [receipt] = [e["message"] for e in await take(local)]
                assert receipt["messageId"] == m["messageId"]
                assert receipt["metadata"] == {"walkie/interruptedAt": len("第一句。")}
                await asyncio.sleep(0.8)
                assert "第三句。" not in FakeTTS.said

    asyncio.run(go())


def test_a_new_next_supersedes_the_one_still_waiting():
    async def go():
        async with running() as (http, base, local):
            first = asyncio.create_task(local.get("http://walkie/next?timeout=5"))
            await asyncio.sleep(0.2)
            second = asyncio.create_task(take(local, 5))
            async with await asyncio.wait_for(first, 1) as r:
                assert r.status == 409 and (await r.json())["exit"] == 6
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                [connected] = await asyncio.wait_for(second, 2)
                assert connected["call"]["state"] == "connected"

    asyncio.run(go())


def test_what_was_said_never_reaches_the_log():
    """通话内容不落盘：按线上的日志级别收日志，听到的原话、前台的回复和会话的话都不能出现在里面。"""
    from loguru import logger

    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level=server.LOG_LEVEL)

    secrets = ("机密的一句话", "机密的回答", "机密的标题", "机密的请求", "机密的回话", "机密的摘要", "机密的留言")
    replies = ["转机密的回答。\n【机密的标题】机密的请求。", "机密的摘要。"]

    async def go():
        async with deepseek(replies) as url, running(Front(url=url, key="k")) as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws") as ws:
                await take(local)
                await hear("机密的一句话")
                assert await recv_message(ws) == {"heard": "机密的一句话"}
                await take_until(local, lambda e: "task" in e)
                async with local.post("http://walkie/reply", data="机密的回话。".encode()) as r:
                    assert r.status == 200
                await asyncio.sleep(0.3)
                await ws.send_bytes(message({"hangup": True}))
                await take_until(local, lambda e: "summary" in e)
            async with local.post("http://walkie/reply", data="机密的留言。".encode()) as r:
                assert r.status == 200

    try:
        asyncio.run(go())
    finally:
        logger.remove(sink)
    assert lines and not any(s in l for l in lines for s in secrets)


def test_speaking_never_needs_nltk(monkeypatch):
    """setup 不再下载 nltk 的 punkt_tab：念的话都是 TTSSpeakFrame，不经过 Pipecat 按英文切句。

    只有 PipelineWorker 启动时会在后台预热一次分句器，失败了它自己吞掉。
    """
    import traceback

    import pipecat.utils.string

    callers = []

    def tokenizer():
        callers.append(traceback.extract_stack()[-2].name)
        return lambda text: [text]

    monkeypatch.setattr(pipecat.utils.string, "_sent_tokenizer", tokenizer)

    async def go():
        async with running() as (http, base, local):
            async with http.ws_connect(base.replace("http", "ws") + "/ws"):
                await take(local)
                async with local.post("http://walkie/reply", data="Hello there. 端口是 22。".encode()) as r:
                    assert r.status == 200
                await asyncio.sleep(0.5)
                assert "Hello there. 端口是 22。" in FakeTTS.said

    asyncio.run(go())
    assert set(callers) <= {"warm_deferred_imports"}
