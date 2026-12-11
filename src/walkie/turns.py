"""Turn detection：判断用户说完没有。说完一轮才交给前台和会话，中间的停顿并进同一轮。

Silero VAD 停顿 0.2s 就触发一次判断（前面的 VADProcessor 只当触发点用）：
1. Qwen3-ASR 把这一轮从头重新识别一遍，同时 Smart Turn v3.2 按语气打分（p_audio）；
2. FireRed 中文 EoT 按文字打分（p_text）；
3. Policy.wait() 定还要等多久：从说完算，静音满这么久还没人开口，这一轮就交出去。
   等的时候用户又开口了，就并进同一轮，下次停顿再判断。整轮只有一个附和词（嗯、对、好）的，丢掉不交。

以文字为主：Smart Turn 的中文准确率只有 85.79%（官方），常把句中截断判成说完。

用户开口不立刻打断正在念的话：说了 0.4s 以上或者认出 2 个字以上，而且不只是附和，才打断（BargeIn）。
"""

import asyncio
import json
import os
import re
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from importlib.resources import files
from pathlib import Path

import numpy as np
import onnxruntime as ort
from loguru import logger
from pipecat.audio.turn.smart_turn._whisper_features import compute_whisper_log_mel_features
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.time import time_now_iso8601

from walkie import models
from walkie.floor import BargeIn
from walkie.qwen import transcribe

RATE = 16000
VAD_STOP_S = 0.2  # 停顿多久触发一次判断
PRE_S = 1.0  # VAD 确认开口要 0.2s，这一轮的音频往前多留一点
BARGE_S = 0.4  # 说满这么久（或者认出 2 个字），才算真要说话
CHECK_S = 1.0  # 还没打断时，说话中每隔这么久再认一次

# 只有一个附和词（可以叠着说）的一轮丢掉不交，也不打断
BACKCHANNEL = re.compile(r"(嗯|对|好|是|哦)\1*")
# 句末是这些就多等：用户要想一想
HOLD = re.compile(r"(等一下|等等|稍等|等一会儿?|我想想|我想一想|我想一下|让我想想|让我想一下|先别说话?)$")


def plain(text: str) -> str:
    """去掉标点和空白：FireRed 是用没有标点的文字训练的。"""
    return re.sub(r"[\W_]+", "", text)


def backchannel(text: str) -> bool:
    return BACKCHANNEL.fullmatch(plain(text)) is not None


@dataclass
class Score:
    """一次停顿的判断：这一轮到这里的文字和两个分数，以及花了多久（秒）。"""

    text: str
    p_text: float
    p_audio: float
    asr_s: float = 0.0
    audio_s: float = 0.0
    eot_s: float = 0.0
    took_s: float = 0.0  # 从开始判断到出分（ASR 和 Smart Turn 并行，FireRed 在后）


@dataclass(frozen=True)
class Policy:
    """三档阈值：起点，按真实通话再调（walkie replay）。"""

    now_text: float = 0.85  # p_text 和 p_audio 都够高：判完就交
    now_audio: float = 0.5
    low_text: float = 0.3  # p_text 低于它：多半没说完
    short_s: float = 0.8
    long_s: float = 2.5
    hold_s: float = 10.0  # 句末是"等一下""我想想"

    def tier(self, s: Score) -> str:
        words = plain(s.text)
        if not words:
            return "short"  # 咳嗽、杂音：没认出字，交的时候丢掉
        if HOLD.search(words):
            return "hold"
        if s.p_text >= self.now_text and s.p_audio >= self.now_audio:
            return "now"
        if s.p_text < self.low_text:
            return "long"
        return "short"

    def wait(self, s: Score) -> float:
        """从说完算，静音满几秒交出（0：判完就交）。"""
        return {"now": 0.0, "short": self.short_s, "long": self.long_s, "hold": self.hold_s}[self.tier(s)]


class Judge:
    """三个模型。ASR 在 MLX 线程里跑（和 TTS 共用），两个 ONNX 模型在自己的线程里跑。"""

    def __init__(self, asr, *, threads: int = 4):
        self._asr = asr
        self._cpu = ThreadPoolExecutor(max_workers=1, thread_name_prefix="turns")
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        smart = files("pipecat.audio.turn.smart_turn.data") / "smart-turn-v3.2-cpu.onnx"
        self._smart = ort.InferenceSession(str(smart), sess_options=so, providers=["CPUExecutionProvider"])
        self._eot = ort.InferenceSession(str(models.path("firered-eot/chinese_best_model_q8.onnx")),
                                         sess_options=so, providers=["CPUExecutionProvider"])
        from tokenizers import Tokenizer

        self._tok = Tokenizer.from_file(str(models.path("firered-eot/tokenizer.json")))
        self._tok.enable_truncation(128, direction="left")  # 太长就留结尾：看的是说完没有
        self._tok.enable_padding(length=128)  # 照模型卡：补到 128（量化过的模型，不补分数会变）

    def warm(self) -> None:
        """两个 ONNX 模型先各跑一次：第一次要多花几十毫秒。"""
        self.p_audio(np.zeros(RATE, np.float32))
        self.p_text("你好")

    def p_audio(self, pcm: np.ndarray) -> float:
        """Smart Turn v3.2：看最后 8 秒，不够的在前面补零。"""
        n = 8 * RATE
        pcm = pcm[-n:] if len(pcm) > n else np.pad(pcm, (n - len(pcm), 0))
        features = compute_whisper_log_mel_features(pcm, do_normalize=True)[None]
        return float(self._smart.run(None, {"input_features": features})[0][0].item())

    def p_text(self, words: str) -> float:
        """FireRed 中文 EoT：照它的模型卡，不加 [CLS] / [SEP]。"""
        e = self._tok.encode(words, add_special_tokens=False)
        logits = self._eot.run(None, {"input_ids": np.array([e.ids], np.int64),
                                       "attention_mask": np.array([e.attention_mask], np.int64)})[0][0]
        x = np.exp(logits - logits.max())
        return float(x[-1] / x.sum())

    async def _timed(self, fn, *args) -> tuple:
        t = time.monotonic()
        out = await asyncio.get_running_loop().run_in_executor(self._cpu, fn, *args)
        return out, time.monotonic() - t

    async def transcribe(self, pcm: np.ndarray) -> str:
        return await transcribe(self._asr, pcm)

    async def score(self, pcm: np.ndarray) -> Score:
        """pcm：这一轮从头到现在，16kHz float32。"""
        t0 = time.monotonic()

        async def asr():
            return await self.transcribe(pcm), time.monotonic() - t0

        (text, asr_s), (p_audio, audio_s) = await asyncio.gather(asr(), self._timed(self.p_audio, pcm))
        words = plain(text)
        p_text, eot_s = await self._timed(self.p_text, words) if words else (0.0, 0.0)
        return Score(text, p_text, p_audio, asr_s, audio_s, eot_s, time.monotonic() - t0)


@dataclass(eq=False)
class Turn:
    t0: float  # 这一轮的音频从什么时候开始（epoch 秒，录音用）
    audio: bytearray
    speech_at: float  # 音频里第几秒开口
    voiced: float = 0.0  # 说了多久（秒），不算停顿
    checked: float = 0.0  # 说到第几秒时认过一次
    checking: bool = False
    barged: bool = False
    gen: int = 0  # 每开口一次加一：判断结果回来时已经过时的，不用
    score: Score = field(default_factory=lambda: Score("", 0.0, 0.0))  # 最近一次有效的判断
    pauses: list[dict] = field(default_factory=list)  # 每次停顿：位置、静音多久、分数、要等多久
    paused_at: float = 0.0  # 说完的时刻（monotonic）
    timer: asyncio.Task | None = None

    def seconds(self) -> float:
        return len(self.audio) / 2 / RATE


class Turns(FrameProcessor):
    """放在 VADProcessor 和 Floor 之间。用户的声音到这里为止；往下只有：

    - UserStartedSpeakingFrame：一轮开始（Floor 先把要念的新话排着）；
    - BargeIn：真要说话了，打断正在念的；
    - TranscriptionFrame：这一轮说完了，整轮的文字；
    - UserStoppedSpeakingFrame：这一轮结束（交出或者丢掉）。
    """

    def __init__(self, *, judge: Judge, policy: Policy = Policy(), recorder: "Recorder | None" = None):
        super().__init__()
        self._judge = judge
        self._policy = policy
        self._recorder = recorder
        self._pre = bytearray()
        self._turn: Turn | None = None
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self._hear(frame)
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            await self._started(frame.start_secs)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._stopped(frame.stop_secs)
        else:
            await self.push_frame(frame, direction)

    def _hear(self, frame: InputAudioRawFrame) -> None:
        if frame.sample_rate != RATE:
            raise ValueError(f"turn 判断要 {RATE}Hz 输入，收到的是 {frame.sample_rate}Hz")
        t = self._turn
        if t is None:
            self._pre += frame.audio
            del self._pre[: max(0, len(self._pre) - int(PRE_S * RATE) * 2)]
            return
        t.audio += frame.audio
        if t.paused_at:  # 停顿里（VAD 已经报了停）
            return
        t.voiced += len(frame.audio) / 2 / RATE
        due = t.checked + (CHECK_S if t.checked else BARGE_S)
        if not t.barged and not t.checking and t.voiced >= due:
            t.checking, t.checked = True, t.voiced
            self._spawn(self._check(t))

    async def _started(self, start_secs: float) -> None:
        t = self._turn
        if t is None:
            # 这一轮从开口前 PRE_S 秒算起；speech_at 是 VAD 确认开口那一刻往前 start_secs
            pre = bytes(self._pre)
            self._pre.clear()
            t = self._turn = Turn(t0=time.time() - len(pre) / 2 / RATE, audio=bytearray(pre),
                                  speech_at=max(0.0, len(pre) / 2 / RATE - start_secs), voiced=start_secs)
            await self.push_frame(UserStartedSpeakingFrame())
            return
        # 又开口了：并进同一轮
        t.gen += 1
        if t.timer is not None:
            t.timer.cancel()
            t.timer = None
        if t.pauses:
            t.pauses[-1]["silence"] = round(t.seconds() - start_secs - t.pauses[-1]["at"], 3)
        t.paused_at = 0.0
        t.voiced += start_secs

    def _stopped(self, stop_secs: float) -> None:
        t = self._turn
        if t is None:
            return
        t.paused_at = time.monotonic() - stop_secs
        pause = {"at": round(t.seconds() - stop_secs, 3), "silence": None}
        t.pauses.append(pause)
        self._spawn(self._judge_pause(t, t.gen, pause))

    def _pcm(self, t: Turn) -> np.ndarray:
        return np.frombuffer(bytes(t.audio), dtype=np.int16).astype(np.float32) / 32768

    async def _check(self, t: Turn) -> None:
        """说着话的时候认一次：不只是附和，就打断正在念的。"""
        try:
            text = await self._judge.transcribe(self._pcm(t))
        finally:
            t.checking = False
        await self._maybe_barge(t, text)

    async def _maybe_barge(self, t: Turn, text: str) -> None:
        words = plain(text)
        if t.barged or self._turn is not t or not words or backchannel(words):
            return
        if t.voiced >= BARGE_S or len(words) >= 2:
            t.barged = True
            await self.push_frame(BargeIn())

    async def _judge_pause(self, t: Turn, gen: int, pause: dict) -> None:
        try:
            score = await self._judge.score(self._pcm(t))
        except Exception as e:  # 判断不了也要交出这一轮，不然 Floor 一直排着要念的话
            logger.error(f"turn 判断失败：{type(e).__name__}")
            score = Score("", 0.0, 0.0)
        wait = self._policy.wait(score)
        pause.update(text=score.text, p_text=round(score.p_text, 4), p_audio=round(score.p_audio, 4),
                     took=round(score.took_s, 3), wait=wait)
        await self._maybe_barge(t, score.text)
        if self._turn is not t or t.gen != gen:
            return  # 判断的时候又开口了：下次停顿再判断
        t.score = score
        delay = max(0.0, t.paused_at + wait - time.monotonic())
        t.timer = self._spawn(self._commit_later(t, delay))

    async def _commit_later(self, t: Turn, delay: float) -> None:
        await asyncio.sleep(delay)
        self._turn = None
        s = t.score
        waited = time.monotonic() - t.paused_at
        keep = plain(s.text) != "" and not backchannel(s.text)
        if keep:
            if not t.barged:  # 交出一轮就是要说话了：还在念的停下
                await self.push_frame(BargeIn())
            await self.push_frame(TranscriptionFrame(s.text, "", time_now_iso8601()))
        await self.push_frame(UserStoppedSpeakingFrame())
        # 不记原话：只记分数、用时和决定
        logger.info(
            f"一轮{'交出' if keep else '丢掉'}：说完 {waited:.2f}s（{self._policy.tier(s)}），停顿 {len(t.pauses)} 次，"
            f"asr {s.asr_s:.2f}s smart {s.audio_s:.3f}s eot {s.eot_s:.3f}s，p_text {s.p_text:.2f} p_audio {s.p_audio:.2f}"
        )
        if self._recorder is not None:
            meta = {"t0": round(t.t0, 3), "rate": RATE, "speech_at": round(t.speech_at, 3), "pauses": t.pauses,
                    "decision": {"action": "commit" if keep else "drop", "waited": round(waited, 3)},
                    "policy": asdict(self._policy)}
            self._spawn(asyncio.to_thread(self._recorder.save, bytes(t.audio), meta))

    async def cleanup(self):
        await super().cleanup()
        for task in list(self._tasks):
            task.cancel()


class Recorder:
    """录音模式（walkie serve --record）：每一轮存一个 wav 和一个 json，放在本机 0700 的目录里。

    json 里有这一轮每次停顿的位置、静音多久、文字、两个分数和要等多久，以及最后的决定；walkie replay 读它们。
    """

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        root.chmod(0o700)

    def save(self, audio: bytes, meta: dict) -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(meta["t0"])) + f".{int(meta['t0'] * 1000) % 1000:03d}"
        wav = self.root / f"{stamp}.wav"
        with os.fdopen(os.open(wav, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f, wave.open(f, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(audio)
        with os.fdopen(os.open(wav.with_suffix(".json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        return wav
