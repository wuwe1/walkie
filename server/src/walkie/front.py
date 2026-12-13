"""前台：DeepSeek V4 Flash（关思考）接整通电话。能答的自己答；要会话做事或拍板的，写一段自足的话交给它。

每句话都先给它，它输出的第一个字是标记：答 或 转（照 Pipecat 的 turn completion 做法，不用工具调用，
省一次往返），标记剥掉不念，后面的话按句送去念。转的，念完一句应答，另起一行写给会话的话（Dispatch）：
【标题】开一个新任务，【t-2】发给已有的任务。原话不再交给会话；它从不说任务的结果，被问进度只照 Task 状态说。
交没交给会话只看有没有写给会话的话，标记漏了也照常念。标了转、或者嘴上说了交给它，却没写，原话交给会话。
没有会话在接（bridge.Bridge.attached）时照样转，Task 攒着等会话接上；应答要直说没人接，没说的由 server 补念 NOBODY。

DeepSeek 慢了或者挂了，只用预合成的"嗯。"补空档：0.9s 还没有可念的就念它；2.5s 还没有标记，或者出错，
这句的原话交给会话，标 handled: none，"嗯。"还没念过就补念一声。连着失败两次，60s 内不再调，每句直接念"嗯。"
交给会话；之后再试，再失败等得更久。

挂断时它写几行摘要交给会话（summarize）：这是通话内容唯一有意落下来的地方，落在会话的记录里。
发给 DeepSeek 的只有文字：这一句、这通电话最近的对话、Task 列表。日志里不记这些，也不记它的回复和摘要。
"""

import asyncio
import json
import os
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

import aiohttp
from loguru import logger

from walkie.bridge import TITLE_MAX, Dispatch
from walkie.floor import SENTENCE_END

URL = os.environ.get("WALKIE_FRONT_URL", "https://api.deepseek.com/chat/completions")
MODEL = "deepseek-v4-flash"
FILLER_S = int(os.environ.get("WALKIE_FILLER_MS", "900")) / 1000
GIVE_UP_S = 2.5  # 这么久还没有标记，这一句算前台失败
MAX_S = 10.0  # 一次回复最多给这么久（转的要写完给会话的话）
SUMMARY_S = 20.0  # 挂断后写摘要最多给这么久
HISTORY = 40  # 句，约 20 轮

FILLER = "嗯。"
GREETING = "电话接上了。"
NOBODY = "电脑那边现在没人接，我先记下，接上了就办。"  # 没有会话在接，前台却没说（见 server.heard）
CANNED = (FILLER, GREETING, NOBODY)  # 启动和换音色时预合成
# 应答里说了没人接
NOBODY_SAID = re.compile(r"没人|没有人|不在|没接上|没连")

ANSWER, FORWARD_MARK = "答", "转"
# 写给会话的话：【标题】正文，或者【t-2】正文
ORDER = re.compile(r"【([^】\n]*)】([^【]*)")
# 嘴上说交给会话了
HANDOFF = re.compile(r"(让|叫|跟|和|给|告诉|转给|交给)(它|助手)")

PROMPT = f"""你是电话前台，接整通电话。用户在用手机打电话；电话这头还有一个能操作电脑的助手，在后台干活，一件事要几十秒到几分钟。助手听不到电话，只看得到你写给它的话。

输出的第一个字必须是「答」或「转」：
- 答：你自己答。后面是要说的话，一两句口语。
- 转：要助手做事或拍板。先说一句不超过十个字的话，告诉用户交给它了；然后另起一行，在【】里写这件事的标题，后面紧跟着写给助手的话。比如：
转好，我让它去查。
【查明天上海天气】用户想知道明天上海会不会下雨，查好告诉他。

  标题是你给这件事起的名字，不超过{TITLE_MAX}个字，你以后报进度时念它。写给助手的话要自足：助手没听到电话，把用户要什么、为什么、提到的名字和数字、前面说过的相关的话都写进去，用户的关键词照抄，不替用户做决定，不加用户没说的要求。
  如果是给下面"任务"一栏里列出的、还没结束的那个任务补充信息、改主意、取消，或者回答它问的问题（说的是同一件事），【】里写那个任务的编号，不开新任务。比如：
转好，我跟它说。
【t-2】用户补充：部署之前先跑一下数据库迁移。

  另一件事，哪怕是顺口加的（"另外""再帮我"），开新任务。一次可以写好几行，一行一件事。

只有这些你自己答：
1. 打招呼、寒暄、道谢；
2. 复述这通电话里已经说过的话；
3. 一两句能说完、和用户的电脑和项目无关的常识；
4. 现在几点、今天几号星期几：照下面"现在"一栏说；
5. 问任务进度：只照下面"任务"一栏说，状态、标题、过了多久、最后一句；没有任务就说还没有消息。

其余一律转，尤其是：要用到电脑、文件、代码、网络、日程的；派活、补充信息、改主意、取消；讨论设计、要做判断的；拿不准的。

规则：
- 不编：你不知道的事（天气、新闻、电脑上的文件和状态），不猜，转。
- 不说任务的结果。任务没有标"已完成"，就不能说做好了、做完了、改好了、查到了、成功了、失败了。结果由助手自己说。
- 取消、改主意也是转，应答里不说"已经停了""已经改了"，只说"好，我跟它说。"这类话。
- 只是"嗯""对""好"这类附和，输出「答」，后面什么也不说。
- 用户在跟旁边的人说话，不是对你也不是对助手（叫了别人的称呼，或者在跟别人交代和这通电话无关的事），输出「答」，后面什么也不说。
- 说口语：不用列表、Markdown、表情和英文缩写，数字写成念得出来的样子。写给助手的话不用念，照常写。
- 不承诺"等会儿打给你"。"""

SUMMARY_PROMPT = """下面是一通电话的记录（用户、前台、助手三方说的话）和这通电话里交给助手的任务。给助手写这通电话的摘要，三到六行，每行一句：用户聊了什么，交给了助手哪些事，还有什么没定下来、或者用户等着回音的。只写记录里有的，不编，不用 Markdown 标题。"""


@dataclass(frozen=True)
class Outcome:
    """前台怎么处理了用户的一句话。

    handled：answered 自己答了；dispatched 写了话交给会话（dispatches）；acked 应了一声但没写成给会话的话；
    none 前台没接上。后两种要把原话交给会话（forward）。
    """

    handled: str
    reply: str = ""  # 前台念出去的话
    dispatches: tuple[Dispatch, ...] = ()

    @property
    def forward(self) -> bool:
        return self.handled in ("acked", "none")

    def meta(self) -> dict:
        """walkie/front：给会话看前台怎么处理的。"""
        return {"handled": self.handled} if self.handled == "none" else {"handled": self.handled, "reply": self.reply}


def orders(text: str) -> list[Dispatch]:
    """从回复里【】开头的部分取出写给会话的话。"""
    return [Dispatch(to.strip(), body.strip()) for to, body in ORDER.findall(text) if to.strip() and body.strip()]


def now() -> str:
    """给前台的当前时间：不给它就会编一个。"""
    t = time.localtime()
    return time.strftime("%Y-%m-%d %H:%M ", t) + "星期" + "一二三四五六日"[t.tm_wday]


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
            {"role": "user", "content": f"现在：{now()}\n\n{brief}\n\n这通电话最近的对话：\n{said}\n\n用户刚说：{text}"},
        ]

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()

    async def _stream(self, messages: list[dict], max_tokens: int = 400) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        if self._http is None or self._http_loop is not loop:
            # 复用连接：每轮都重新握手 TLS 要多一两百毫秒
            self._http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(keepalive_timeout=60))
            self._http_loop = loop
        body = {
            "model": MODEL,
            "messages": messages,
            "stream": True,
            "max_tokens": max_tokens,  # 转的要写完给会话的话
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

    async def think(self, text: str, brief: str) -> AsyncIterator[str | Dispatch]:
        """先产出标记（答 / 转），再一句一句产出要说的话，最后是写给会话的话（Dispatch）。"""
        mark, buf, lead = None, "", True
        rest: str | None = None  # 【 以后的部分：写给会话的，不念
        async for delta in self._stream(self.messages(text, brief)):
            if rest is not None:
                rest += delta
                continue
            buf += delta
            if mark is None:
                buf = buf.lstrip()
                if not buf:
                    continue
                mark, buf = buf[0], buf[1:]
                if mark not in (ANSWER, FORWARD_MARK):  # 漏了标记：当作答，这个字照念
                    mark, buf = ANSWER, mark + buf
                yield mark
            if lead:  # 标记后面的冒号、逗号不念
                buf = buf.lstrip(" ：:，,\n")
                lead = not buf
            if (at := buf.find("【")) >= 0:
                buf, rest = buf[:at], buf[at:]
            *done, buf = SENTENCE_END.split(buf)
            if rest is not None:
                done.append(buf)
                buf = ""
            for s in done:
                if s.strip():
                    yield s.strip()
        if mark is None:
            raise FrontError("空回复")
        if buf.strip():
            yield buf.strip()
        for d in orders(rest or ""):
            yield d

    async def answer(self, text: str, brief: str, speak: Callable[[str, bool], Awaitable[None]]) -> Outcome:
        """处理用户的一句话：念该念的（speak(文字, 是不是预合成短句)），返回怎么处理的。"""
        self.note("用户", text)
        t0 = time.monotonic()
        if not self.key or not self.breaker.allow(t0):
            await speak(FILLER, True)
            return Outcome("none")
        said: list[str] = []
        dispatches: list[Dispatch] = []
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
                async for item in stream:
                    if isinstance(item, Dispatch):
                        dispatches.append(item)
                        continue
                    if not said:
                        pad.cancel()
                        t_first = time.monotonic() - t0
                    said.append(item)
                    await speak(item, False)
        except (TimeoutError, aiohttp.ClientError, FrontError, ValueError, KeyError, IndexError) as e:
            pad.cancel()
            self.breaker.fail(time.monotonic())
            logger.warning(f"前台失败（{type(e).__name__}），{time.monotonic() - t0:.2f}s")  # 不记内容
            if not said and not filled:
                await speak(FILLER, True)
            if mark is None or (mark == ANSWER and not said):
                return Outcome("none")
            dispatches = []  # 写到一半的不算：原话交给会话
        else:
            self.breaker.ok()
        finally:
            pad.cancel()
            await stream.aclose()
        first = f"，第一句 {t_first:.2f}s" if t_first is not None else ""
        logger.info(f"前台 {mark}：首字 {t_mark:.2f}s{first}，交给会话 {len(dispatches)} 件，共 {time.monotonic() - t0:.2f}s")
        reply = "".join(said)
        if dispatches:
            handled = "dispatched"
        elif mark == FORWARD_MARK or HANDOFF.search(reply):  # 说了交给它却没写：原话交过去，不能让这句落空
            handled = "acked"
        else:
            handled = "answered"
        return Outcome(handled, reply, tuple(dispatches))

    async def summarize(self, said: list[tuple[str, str]], tasks: str) -> str | None:
        """挂断后写给会话的摘要。前台不可用就返回 None。"""
        if not self.key or not self.breaker.allow(time.monotonic()):
            return None
        record = "\n".join(f"{who}：{t}" for who, t in said)
        messages = [{"role": "system", "content": SUMMARY_PROMPT},
                    {"role": "user", "content": f"通话记录：\n{record}\n\n{tasks}"}]
        try:
            async with asyncio.timeout(SUMMARY_S):
                text = "".join([d async for d in self._stream(messages, max_tokens=400)]).strip()
        except (TimeoutError, aiohttp.ClientError, FrontError, ValueError, KeyError, IndexError) as e:
            logger.warning(f"前台没写成摘要（{type(e).__name__}）")
            return None
        return text or None
