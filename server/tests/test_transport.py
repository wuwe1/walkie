"""send-ahead：领先手机的播放进度最多 lead_s 秒，之后按实时节奏发。"""

import inspect

import pytest
from pipecat.transports.websocket.fastapi import FastAPIWebsocketOutputTransport, FastAPIWebsocketParams

from walkie.transport import PhoneTransport, SendAheadOutput, pace

CHUNK = 0.04  # Pipecat 每块 40ms


def send(n: int, lead_s: float, start: float = 100.0, played_until: float = 0.0):
    """模拟连发 n 块（发送本身不花时间），返回每块发出时手机那边已经攒下的秒数。"""
    now, ahead = start, []
    for _ in range(n):
        played_until, delay = pace(now, played_until, CHUNK, lead_s)
        ahead.append(played_until - now)
        now += delay
    return ahead, now, played_until


@pytest.mark.parametrize("lead_s", [0.3, 0.5])
def test_bursts_up_to_the_lead_then_keeps_real_time(lead_s):
    ahead, now, _ = send(100, lead_s)
    assert max(ahead) == pytest.approx(lead_s + CHUNK)
    burst = round(lead_s / CHUNK)
    assert ahead[:burst] == pytest.approx([CHUNK * (k + 1) for k in range(burst)])  # 一开始不等，连着发
    assert now - 100.0 == pytest.approx(100 * CHUNK - lead_s)  # 之后是 1x：总耗时只比音频短 lead_s


def test_zero_lead_is_pipecats_real_time():
    ahead, now, _ = send(10, 0.0)
    assert ahead == pytest.approx([CHUNK] * 10)
    assert now - 100.0 == pytest.approx(10 * CHUNK)


def test_after_idle_or_interruption_counts_from_now():
    _, now, played_until = send(30, 0.5)
    later = now + 5  # 空闲了 5 秒，手机早放完了
    played_until, delay = pace(later, played_until, CHUNK, 0.5)
    assert played_until == pytest.approx(later + CHUNK)
    assert delay == 0
    played_until, delay = pace(later, 0, CHUNK, 0.5)  # 打断时 Pipecat 把它置 0
    assert (played_until, delay) == (pytest.approx(later + CHUNK), 0)


def test_pipecat_still_paces_through_write_audio_sleep():
    """覆盖的是私有方法：升级 Pipecat 后它的名字或用法变了，这里先红。"""
    cls = FastAPIWebsocketOutputTransport
    assert "await self._write_audio_sleep()" in inspect.getsource(cls.write_audio_frame)
    assert "self._send_interval = (self.audio_chunk_size / self.sample_rate) / 2" in inspect.getsource(cls.setup)
    assert "self._next_send_time = 0" in inspect.getsource(cls.process_frame)


def test_phone_transport_sends_ahead():
    out = PhoneTransport(object(), FastAPIWebsocketParams(), lead_s=0.3).output()
    assert isinstance(out, SendAheadOutput) and out._lead_s == 0.3
