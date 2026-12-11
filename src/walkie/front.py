"""前台：DeepSeek V4 Flash（关思考）一秒内先接话。能直接答的自己答，答不了的应一声，交给会话。

每句话都先给它，它输出的第一个字是标记：答 或 转（照 Pipecat 的 turn completion 做法，不用工具调用，
省一次往返），标记剥掉不念，后面的话按句送去念。它从不说任务的结果；被问进度，只照 Task 状态说。

DeepSeek 慢了或者挂了，只用预合成的"嗯。"补空档：0.9s 还没有可念的就念它；2.5s 还没有标记，或者出错，
这句照样交给会话，标 handled: none，"嗯。"还没念过就补念一声。连着失败两次，60s 内不再调，每句直接念"嗯。"
交给会话；之后再试，再失败等得更久。

发给 DeepSeek 的只有文字：这一句、这通电话最近的对话、Task 列表。日志里不记这些，也不记它的回复。
"""

import asyncio
import json
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable

import aiohttp
from loguru import logger

from walkie.floor import SENTENCE_END

URL = os.environ.get("WALKIE_FRONT_URL", "https://api.deepseek.com/chat/completions")
MODEL = "deepseek-v4-flash"
FILLER_S = int(os.environ.get("WALKIE_FILLER_MS", "900")) / 1000
GIVE_UP_S = 2.5  # 这么久还没有标记，这一句算前台失败
MAX_S = 8.0  # 一次回复最多给这么久
HISTORY = 40  # 句，约 20 轮

FILLER = "嗯。"
GREETING = "电话接上了。"
CANNED = (FILLER, GREETING)  # 启动和换音色时预合成

ANSWER, FORWARD_MARK = "答", "转"

PROMPT = """你是电话前台。用户在用手机打电话，电话这头除了你，还有一个能操作电脑的助手。用户说的每一句话助手都会看到，但它要想一会儿才能回；你负责马上接话。

输出的第一个字必须是「答」或「转」，紧跟着是你要说的话：
- 答：你能自己答。后面是回答，一两句口语。
- 转：交给助手。后面只说一句不超过八个字的应答，比如"好，我让它看看。"

只有这些你自己答：
1. 打招呼、寒暄、道谢；
2. 复述这通电话里已经说过的话；
3. 一两句能说完、和用户的电脑和项目无关的常识；
4. 问任务进度：只照下面"任务"一栏说，状态、标题、过了多久、最后一句；没有任务就说还没有消息。

其余一律转，尤其是：要用到电脑、文件、代码、网络、日程的；派活、补充信息、改主意、取消；讨论设计、要做判断的；拿不准的。

规则：
- 不说任务的结果。任务没有标"已完成"，就不能说做好了、做完了、改好了、查到了、成功了、失败了。结果由助手自己说。
- 取消、改主意也是转，应答里不说"已经停了""已经改了"，只说"好，我跟它说。"这类话。
- 只是"嗯""对""好"这类附和，输出「答」，后面什么也不说。
- 用户在跟旁边的人说话，不是对你也不是对助手（叫了别人的称呼，或者在跟别人交代和这通电话无关的事），输出「答」，后面什么也不说。
- 说口语：不用列表、Markdown、表情和英文缩写，数字写成念得出来的样子。
- 不承诺"等会儿打给你""做完告诉你"。"""


class FrontError(Exception):
    pass


class Breaker:
    """连着失败 fails 次就断开 open_s 秒；断开后再试一次还失败，等的时间翻倍，最多 600s。"""

    def __init__(self, fails: int = 2, open_s: float = 60):
        self._fails, self._open_s = fails, open_s
        self._failed = 0
        self._wait = open_s
        self._until = 0.0

    def allow(self, now: float) -> bool:
        return now >= self._until

    def down_for(self, now: float) -> float:
        return max(0.0, self._until - now)

    def ok(self) -> None:
        self._failed, self._wait = 0, self._open_s

    def fail(self, now: float) -> None:
        self._failed += 1
        if self._failed >= self._fails:
            self._until = now + self._wait
            self._wait = min(self._wait * 2, 600)
            self._failed = self._fails - 1  # 断开后再试，失败一次就再断开


class Front:
    def __init__(self, *, url: str = URL, key: str | None = None, filler_s: float = FILLER_S,
                 give_up_s: float = GIVE_UP_S, max_s: float = MAX_S):
        self.url, self.key = url, key
        self.filler_s, self.give_up_s, self.max_s = filler_s, give_up_s, max_s
        self.breaker = Breaker()
        self.history: deque[tuple[str, str]] = deque(maxlen=HISTORY)  # (谁, 念出去的话)，只在内存里
        self._http: aiohttp.ClientSession | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    def note(self, who: str, text: str) -> None:
        """记下真正说出去的话。同一个人接着说的并成一条。"""
        if self.history and self.history[-1][0] == who:
            self.history[-1] = (who, self.history[-1][1] + text)
        else:
            self.history.append((who, text))

    def state(self) -> str:
        if not self.key:
            return "off"
        down = self.breaker.down_for(time.monotonic())
        return f"down {down:.0f}s" if down else "ok"

    def messages(self, text: str, brief: str) -> list[dict]:
        said = "\n".join(f"{who}：{t}" for who, t in self.history) or "（刚接通）"
        return [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": f"{brief}\n\n这通电话最近的对话：\n{said}\n\n用户刚说：{text}"},
        ]

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()

    async def _stream(self, messages: list[dict]) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        if self._http is None or self._http_loop is not loop:
            # 复用连接：每轮都重新握手 TLS 要多一两百毫秒
            self._http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(keepalive_timeout=60))
            self._http_loop = loop
        body = {
            "model": MODEL,
            "messages": messages,
            "stream": True,
            "max_tokens": 120,
            "temperature": 0.3,
            "thinking": {"type": "disabled"},  # 开着思考，3 秒的事会变成几十秒
        }
        async with self._http.post(self.url, json=body, headers={"Authorization": f"Bearer {self.key}"}) as r:
            if r.status != 200:
                raise FrontError(f"HTTP {r.status}")
            async for line in r.content:
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    return
                if delta := json.loads(data)["choices"][0]["delta"].get("content"):
                    yield delta

    async def think(self, text: str, brief: str) -> AsyncIterator[str]:
        """先产出标记（答 / 转），再一句一句产出要说的话。"""
        mark, buf, lead = None, "", True
        async for delta in self._stream(self.messages(text, brief)):
            buf += delta
            if mark is None:
                buf = buf.lstrip()
                if not buf:
                    continue
                mark, buf = buf[0], buf[1:]
                if mark not in (ANSWER, FORWARD_MARK):
                    raise FrontError("回复没有以 答 / 转 开头")
                yield mark
            if lead:  # 标记后面的冒号、逗号不念
                buf = buf.lstrip(" ：:，,\n")
                lead = not buf
            *done, buf = SENTENCE_END.split(buf)
            for s in done:
                if s.strip():
                    yield s.strip()
        if mark is None:
            raise FrontError("空回复")
        if buf.strip():
            yield buf.strip()

    async def answer(self, text: str, brief: str, speak: Callable[[str, bool], Awaitable[None]]) -> dict:
        """处理用户的一句话：念该念的（speak(文字, 是不是预合成短句)），返回 walkie/front。"""
        self.note("用户", text)
        t0 = time.monotonic()
        if not self.key or not self.breaker.allow(t0):
            await speak(FILLER, True)
            return {"handled": "none"}
        said: list[str] = []
        filled = False

        async def filler():
            nonlocal filled
            await asyncio.sleep(self.filler_s)
            filled = True
            await speak(FILLER, True)

        pad = asyncio.create_task(filler())
        mark = None
        stream = self.think(text, brief)
        t_mark = t_first = None
        try:
            async with asyncio.timeout(self.give_up_s) as limit:
                mark = await anext(stream)
                t_mark = time.monotonic() - t0
                limit.reschedule(asyncio.get_running_loop().time() + self.max_s - t_mark)
                async for sentence in stream:
                    if not said:
                        pad.cancel()
                        t_first = time.monotonic() - t0
                    said.append(sentence)
                    await speak(sentence, False)
        except (TimeoutError, aiohttp.ClientError, FrontError, ValueError, KeyError, IndexError) as e:
            pad.cancel()
            self.breaker.fail(time.monotonic())
            logger.warning(f"前台失败（{type(e).__name__}），{time.monotonic() - t0:.2f}s")  # 不记内容
            if mark is None or (mark == ANSWER and not said):
                if not filled:
                    await speak(FILLER, True)
                return {"handled": "none"}
        else:
            self.breaker.ok()
        finally:
            pad.cancel()
            await stream.aclose()
        first = f"，第一句 {t_first:.2f}s" if t_first is not None else ""
        logger.info(f"前台 {mark}：首字 {t_mark:.2f}s{first}，共 {time.monotonic() - t0:.2f}s")
        return {"handled": "answered" if mark == ANSWER else "acked", "reply": "".join(said)}
