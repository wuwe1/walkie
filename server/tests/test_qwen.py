"""TTS 的小件：开头的静音去掉，有声音的部分一点不动。"""

import numpy as np

from walkie.qwen import TTS_RATE, skip_silence


def test_leading_silence_is_dropped_keeping_20ms():
    audio = np.concatenate([np.zeros(TTS_RATE), np.full(100, 0.5), np.zeros(10)])
    out = skip_silence(audio)
    assert len(out) == TTS_RATE // 50 + 110 and out[TTS_RATE // 50] == 0.5


def test_all_silence_is_nothing():
    assert len(skip_silence(np.zeros(1000))) == 0
