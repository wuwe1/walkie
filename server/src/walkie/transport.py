"""和通话页之间的 WebSocket：帧格式是 Pipecat 的 protobuf（web/protobuf.js 是页面那一半）。"""

import asyncio
import time
from collections.abc import Awaitable, Callable

from fastapi import WebSocket
from pipecat.frames.frames import Frame, InputTransportMessageFrame
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketOutputTransport,
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)


class PhoneSerializer(ProtobufFrameSerializer):
    """页面发来的控制消息（MessageFrame 里的 JSON）就地交给 on_message，不进 pipeline。

    放在反序列化这一步处理，是因为它和收音频在同一个循环里、按到达顺序执行：
    进了 pipeline 就是异步的，比如"挂断"可能比随后的断线晚处理。
    """

    def __init__(self, on_message: Callable[[dict], Awaitable[None]]):
        super().__init__()
        self._on_message = on_message

    async def deserialize(self, data: str | bytes) -> Frame | None:
        frame = await super().deserialize(data)
        if isinstance(frame, InputTransportMessageFrame):
            await self._on_message(frame.message)
            return None
        return frame


def pace(now: float, played_until: float, chunk_s: float, lead_s: float) -> tuple[float, float]:
    """刚发出一块 chunk_s 秒长的音频，算下一块什么时候发。

    played_until 估计的是手机放完已发音频的时刻；比 now 早，说明中间空闲过或者刚被打断，从现在算起。
    返回新的 played_until，以及发下一块之前要等多久：只要领先手机不到 lead_s 秒，就不等。
    """
    played_until = max(played_until, now) + chunk_s
    return played_until, max(0.0, played_until - lead_s - now)


class SendAheadOutput(FastAPIWebsocketOutputTransport):
    """比手机的播放进度最多领先 lead_s 秒发音频，多出来的攒在页面的 jitter buffer 里，吸收网络抖动。

    父类严格按 1x 实时发（每 40ms 一块 40ms），手机那边从来没有余量，单程时延每创一次新高就断一次音；
    走 DERP 中继时 RTT p99 有 670ms。TTS 生成得比实时快 3 倍多，余量是靠这个攒出来的，第一块照样一到就发，
    所以不增加首声延迟。打断时页面会清空缓冲，代价只是打断消息前面多排了最多 lead_s 秒的音频字节。

    覆盖的是 Pipecat 1.8.1 的私有方法 _write_audio_sleep；server/tests/test_transport.py 钉着它的用法。
    """

    def __init__(self, *args, lead_s: float, **kwargs):
        super().__init__(*args, **kwargs)
        self._lead_s = lead_s

    async def _write_audio_sleep(self):
        self._next_send_time, delay = pace(time.monotonic(), self._next_send_time, self._send_interval, self._lead_s)
        await asyncio.sleep(delay)


class PhoneTransport(FastAPIWebsocketTransport):
    """FastAPIWebsocketTransport，输出换成 SendAheadOutput。"""

    def __init__(self, websocket: WebSocket, params: FastAPIWebsocketParams, *, lead_s: float):
        super().__init__(websocket, params)
        self._output = SendAheadOutput(self, self._client, self._params, lead_s=lead_s, name=self._output_name)
