"""谁在说话：用户真要说话了（BargeIn）就打断正在念的；用户这一轮还没说完，新来的话先排着。

念的东西一句一句排进 TTS，每句后面跟一个 Said 标记。标记跟着这句的音频走：TTS 和输出 transport 都按顺序
处理非系统帧，所以 Said 到达 transport.output 后面的 Spoken 时，这句的音频已经发给手机了（send-ahead 下
最多领先 0.5s）。被打断时，发出去了但还没等到 Said 的句子就算没念完。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pipecat.frames.frames import (
    DataFrame,
    Frame,
    OutputTransportMessageUrgentFrame,
    StartFrame,
    SystemFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


@dataclass(eq=False)
class Utterance:
    """一段话：会话的一条 Message（message 是它），或者前台的一次回复（message 是 None）。"""

    message: dict | None = None
    cut_at: int | None = None  # 被打断时念到了第几个字；打断了的，后面的句子不再念


@dataclass(eq=False)
class Speech:
    """要念的一句。offset：这句在整段话里从第几个字开始。"""

    text: str
    utterance: Utterance
    offset: int = 0


# 句末切开：Qwen3-TTS 先把整句 prefill 再出声，切短了第一句才出得快
SENTENCE_END = re.compile(r"(?<=[。！？!?；;\n])")


def sentences(text: str, utterance: Utterance) -> list[Speech]:
    """按句切开，一个字不改：各句拼起来就是原文（只有空白的片段并进前一句）。"""
    out: list[Speech] = []
    at = 0
    for piece in SENTENCE_END.split(text):
        if not piece:
            continue
        if out and not piece.strip():
            out[-1].text += piece
        else:
            out.append(Speech(piece, utterance, at))
        at += len(piece)
    return out


class Said(DataFrame):
    """跟在一句的音频后面：到了 Spoken，就说明这句发出去了。"""

    def __init__(self, speech: Speech):
        super().__init__()
        self.speech = speech


class BargeIn(SystemFrame):
    """用户真要说话了（不只是附和）：打断正在念的。"""


class Floor(FrameProcessor):
    """放在 turn 判断（turns.Turns）和 TTS 之间。说完的一轮交给 on_heard，也告诉页面；要念的话从 speak() 进来。

    用户这一轮里：正在念的接着念（可能只是附和），新的先排着；BargeIn 来了才打断。这一轮结束再念排着的。
    """

    def __init__(
        self,
        *,
        on_heard: Callable[[str], Awaitable[None]],
        on_spoken: Callable[[Speech], None],
        on_cut: Callable[[list[Utterance]], None],
    ):
        super().__init__()
        self._on_heard = on_heard
        self._on_spoken = on_spoken
        self._on_cut = on_cut
        self._started = asyncio.Event()
        self._in_turn = False  # 用户这一轮还没结束
        self._barged = False
        self._held: list[Speech] = []  # 用户正说着，先排着
        self._out: list[Speech] = []  # 交给 TTS 了，还没等到 Said
        self._tasks: set[asyncio.Task] = set()

    async def speak(self, items: list[Speech]) -> None:
        if not self._started.is_set():  # 刚接通，StartFrame 还没走到这里
            try:
                await asyncio.wait_for(self._started.wait(), 5)
            except TimeoutError:
                return  # 这条连接没起来，等重连后的那条
        items = [s for s in items if s.utterance.cut_at is None]
        if self._in_turn and (self._barged or not self._out):
            self._held += items
        else:
            await self._dispatch(items)

    async def _dispatch(self, items: list[Speech]) -> None:
        for s in items:
            self._out.append(s)
            # 先告诉页面要念什么（转写栏），再交给 TTS。消息只经过这条连接，不落盘
            await self.push_frame(OutputTransportMessageUrgentFrame(message={"say": s.text}))
            await self.push_frame(TTSSpeakFrame(s.text))
            await self.push_frame(Said(s))

    def spoken(self, s: Speech) -> None:
        if s in self._out:
            self._out.remove(s)
            self._on_spoken(s)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            # 页面据此亮"想"（听完了、还没出声）并放进转写栏。只经过这条连接，不落盘
            await self.push_frame(OutputTransportMessageUrgentFrame(message={"heard": frame.text}))
            task = asyncio.create_task(self._on_heard(frame.text))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return  # 原帧不往下传：TranscriptionFrame 也是 TextFrame，传下去 TTS 会把用户的话念一遍
        if isinstance(frame, BargeIn):
            self._barged = True
            self._cut()
            await self.broadcast_interruption()  # 也清掉手机上 send-ahead 攒着的
            return
        if isinstance(frame, UserStartedSpeakingFrame):
            self._in_turn, self._barged = True, False
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self._started.set()
        elif isinstance(frame, UserStoppedSpeakingFrame):
            self._in_turn = False
            held, self._held = self._held, []
            await self._dispatch([s for s in held if s.utterance.cut_at is None])

    def _cut(self) -> None:
        cut, self._out = self._out, []
        hit: list[Utterance] = []
        for s in cut:
            u = s.utterance
            if u.cut_at is None:
                u.cut_at = s.offset
                hit.append(u)
        if hit:
            self._on_cut(hit)


class Spoken(FrameProcessor):
    """放在 transport.output 后面：Said 到了，告诉 Floor 这句发出去了。"""

    def __init__(self, floor: Floor):
        super().__init__()
        self._floor = floor

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, Said):
            self._floor.spoken(frame.speech)
            return
        await self.push_frame(frame, direction)
