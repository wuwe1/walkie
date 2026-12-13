"""Turn detection：停顿并进同一轮，三档等待，附和丢掉也不打断，录音只在录音模式下落盘。模型换成假的。"""

import asyncio
import json
import stat
import tempfile
from pathlib import Path

import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    InputAudioRawFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from walkie.floor import BargeIn
from walkie.turns import RATE, Policy, Recorder, Score, Turns, backchannel, plain

FAST = Policy(short_s=0.3, long_s=0.6, hold_s=0.9)


def s(text: str, p_text: float = 0.5, p_audio: float = 0.5) -> Score:
    return Score(text, p_text, p_audio)


def test_three_tiers_and_the_hold_phrases():
    p = Policy()
    assert p.wait(s("帮我看一下服务器的日志", 0.9, 0.6)) == 0
    assert p.wait(s("帮我看一下服务器的日志", 0.9, 0.4)) == 0.8  # 语气不像说完
    assert p.wait(s("帮我把那个", 0.1, 0.9)) == 2.5  # 文字为主
    assert p.wait(s("好的那就这样", 0.6, 0.9)) == 0.8
    assert p.wait(s("等一下，我想想。", 0.99, 0.99)) == 10
    assert p.wait(s("你先别说", 0.4)) == 10
    assert p.wait(s("等一下帮我看看日志", 0.9, 0.9)) == 0  # 只看句末
    assert p.wait(s("。", 0.0, 0.0)) == 0.8  # 没认出字


def test_only_a_single_backchannel_word_counts():
    assert plain("嗯，对。") == "嗯对"
    assert all(backchannel(t) for t in ("嗯", "嗯嗯。", "对对对", "好", "哦"))
    assert not any(backchannel(t) for t in ("嗯对", "好的", "对，就这样", "", "停"))


class FakeJudge:
    """按顺序给出每次停顿的分数；说话中认字一律给 interim。"""

    def __init__(self, scores: list[Score], interim: str = ""):
        self.scores, self.interim = list(scores), interim
        self.heard: list[float] = []  # 每次判断拿到的音频有几秒

    async def score(self, pcm: np.ndarray) -> Score:
        self.heard.append(len(pcm) / RATE)
        return self.scores.pop(0)

    async def transcribe(self, pcm: np.ndarray) -> str:
        return self.interim


def audio(seconds: float) -> list:
    """seconds 秒的声音，按实时送。"""
    chunk = int(0.1 * RATE)
    out = []
    for _ in range(round(seconds / 0.1)):
        out += [InputAudioRawFrame(audio=b"\1\0" * chunk, sample_rate=RATE, num_channels=1), SleepFrame(0.1)]
    return out


def speak(seconds: float) -> list:
    """说 seconds 秒再停，VAD 帧的时机和 VADProcessor 一样：说满 0.2s 才报开口，静音满 0.2s 才报停。"""
    return [*audio(0.2), VADUserStartedSpeakingFrame(start_secs=0.2), *audio(seconds - 0.2), *audio(0.2),
            VADUserStoppedSpeakingFrame(stop_secs=0.2)]


def run(turns: Turns, frames: list) -> list:
    down, _ = asyncio.run(run_test(turns, frames_to_send=frames))
    return [f for f in down if not isinstance(f, InputAudioRawFrame)]


def kinds(frames: list) -> list:
    return [type(f) for f in frames]


def test_a_pause_mid_sentence_is_merged_into_one_turn():
    judge = FakeJudge([s("帮我看一下那个", 0.1), s("帮我看一下那个服务器的日志", 0.95, 0.9)])
    got = run(Turns(judge=judge, policy=FAST), [
        *audio(0.5), *speak(0.6), SleepFrame(0.1), *speak(0.8), SleepFrame(0.2)])
    assert kinds(got) == [UserStartedSpeakingFrame, BargeIn, TranscriptionFrame, UserStoppedSpeakingFrame]
    assert got[2].text == "帮我看一下那个服务器的日志"
    # 每次都从头重新识别：第二次的音频包含第一次的，还有开口前留的一点
    assert judge.heard[1] > judge.heard[0] + 0.8 and judge.heard[0] > 0.8


def test_each_tier_waits_its_own_silence():
    for score, at_least in ((s("帮我看一下日志", 0.95, 0.9), 0), (s("好的那就这样", 0.6), FAST.short_s),
                            (s("帮我把那个", 0.1), FAST.long_s), (s("等一下我想想", 0.4), FAST.hold_s)):
        if at_least:
            turns = Turns(judge=FakeJudge([score]), policy=FAST)
            early = run(turns, [*speak(0.3), SleepFrame(at_least - 0.25)])  # 已经静音了 0.2s
            assert TranscriptionFrame not in kinds(early), score.text
        turns = Turns(judge=FakeJudge([score]), policy=FAST)
        assert TranscriptionFrame in kinds(run(turns, [*speak(0.3), SleepFrame(at_least - 0.2 + 0.1)])), score.text


def test_a_backchannel_turn_is_dropped_and_does_not_barge_in():
    judge = FakeJudge([s("嗯嗯。", 0.5)], interim="嗯嗯")
    got = run(Turns(judge=judge, policy=FAST), [*speak(1.6), SleepFrame(0.5)])
    assert kinds(got) == [UserStartedSpeakingFrame, UserStoppedSpeakingFrame]


def test_speaking_for_a_while_barges_in_before_the_turn_ends():
    judge = FakeJudge([s("等等，我还没说完呢", 0.95, 0.9)], interim="等等我")
    got = run(Turns(judge=judge, policy=FAST), [
        VADUserStartedSpeakingFrame(start_secs=0.2), *audio(0.3), SleepFrame(0.1)])
    assert kinds(got) == [UserStartedSpeakingFrame, BargeIn]


def test_the_log_has_scores_not_words():
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
    try:
        run(Turns(judge=FakeJudge([s("机密的一句话", 0.95, 0.9)]), policy=FAST), [*speak(0.5), SleepFrame(0.2)])
    finally:
        logger.remove(sink)
    assert any("p_text 0.95" in line for line in lines)
    assert not any("机密" in line for line in lines)


def test_recording_mode_keeps_each_turn_private():
    with tempfile.TemporaryDirectory() as d:
        rec = Recorder(Path(d) / "recordings")
        judge = FakeJudge([s("帮我看一下那个", 0.1), s("帮我看一下那个日志", 0.95, 0.9)])
        run(Turns(judge=judge, policy=FAST, recorder=rec), [
            *audio(0.5), *speak(0.6), *audio(0.1), *speak(0.5), SleepFrame(0.3)])
        [meta] = [json.loads(p.read_text()) for p in rec.root.glob("*.json")]
        [wav] = list(rec.root.glob("*.wav"))
        assert stat.S_IMODE(rec.root.stat().st_mode) == 0o700
        assert stat.S_IMODE(wav.stat().st_mode) == 0o600
        first, last = meta["pauses"]
        assert first["text"] == "帮我看一下那个" and first["wait"] == FAST.long_s
        assert abs(first["silence"] - 0.3) < 0.01  # 静音 0.2s 报停，又过了 0.1s 才开口
        assert abs(first["at"] - 1.1) < 0.01  # 开口前留的 0.5s，加上说的 0.6s
        assert last["silence"] is None and last["p_text"] == 0.95
        assert abs(last["at"] - (1.1 + 0.3 + 0.5)) < 0.01 and abs(meta["speech_at"] - 0.5) < 0.01
        assert meta["decision"]["action"] == "commit"
