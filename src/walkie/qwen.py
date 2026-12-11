"""Qwen3-ASR 和 Qwen3-TTS（MLX，本机跑）包成 Pipecat 的 STT / TTS service。

Pipecat 没有现成的 Qwen3 语音服务，所以照它自带的 WhisperSTTServiceMLX、KokoroTTSService 写。
"""

import asyncio
import threading
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from loguru import logger
from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame, TTSAudioRawFrame
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.services.tts_service import TTSService
from pipecat.utils.time import time_now_iso8601

from walkie import STATE

ASR_MODEL = "mlx-community/Qwen3-ASR-0.6B-8bit"
# Base 模型 + 克隆：预设音色（CustomVoice）念得僵，改为克隆 VOICES 里的参考音频。
# 参考音频由 VoiceDesign 按描述生成（walkie design-voices），说得越像聊天，克隆出来越自然。
TTS_MODEL = "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16"
TTS_RATE = 24000  # Qwen3-TTS 的输出采样率
VOICES = STATE / "voices"  # <名字>.wav + <名字>.txt（wav 里说的话）


def voices() -> list[str]:
    return sorted(p.stem for p in VOICES.glob("*.wav") if p.with_suffix(".txt").exists())

# ASR 和 TTS 共用一块 GPU，MLX 的调用全放进同一个线程，免得两边抢着提交计算。
_mlx = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx")


def _on_mlx(fn, *args, **kwargs):
    return asyncio.get_running_loop().run_in_executor(_mlx, lambda: fn(*args, **kwargs))


QUIET = 0.02  # 振幅低于它算静音


def skip_silence(audio: np.ndarray) -> np.ndarray:
    """去掉开头的静音，留 20ms。克隆的声音每句开头有 0.1 到 0.9s 的静音，全是白等。"""
    loud = np.flatnonzero(np.abs(audio) > QUIET)
    return audio[max(0, loud[0] - TTS_RATE // 50) :] if len(loud) else audio[:0]


# 预合成的短句：(音色, 文字) → 24kHz 的 int16 PCM。念它们不用等 TTS
canned: dict[tuple[str, str], bytes] = {}


def can(model, voice: str, texts) -> None:
    """用 voice 预合成 texts，放进 canned。在 MLX 线程里跑，阻塞到合成完，一句不到一秒。"""

    def run():
        ref = dict(ref_audio=str(VOICES / f"{voice}.wav"), ref_text=(VOICES / f"{voice}.txt").read_text().strip())
        for text in texts:
            audio = skip_silence(np.concatenate([np.array(r.audio) for r in model.generate(text=text, **ref)]))
            canned[(voice, text)] = (np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes()

    _mlx.submit(run).result()


def load_models(asr_model: str = ASR_MODEL, tts_model: str = TTS_MODEL):
    """加载并预热两个模型。第一次调用要一两秒编译，放在启动时而不是第一通电话里。"""
    from mlx_audio.stt import load as load_stt
    from mlx_audio.tts.utils import load_model

    def load():
        asr = load_stt(asr_model)
        tts = load_model(tts_model)
        asr.generate(np.zeros(16000, dtype=np.float32), language="Chinese")
        first = voices()[0]
        ref = dict(ref_audio=str(VOICES / f"{first}.wav"), ref_text=(VOICES / f"{first}.txt").read_text().strip())
        for _ in tts.generate(text="你好。", **ref):
            pass
        return asr, tts

    return _mlx.submit(load).result()


class Qwen3ASRService(SegmentedSTTService):
    """VAD 切出一整句，再整句识别。

    Qwen3-ASR 官方的流式识别只在 vLLM（CUDA）上有；MLX 上整句识别 6 秒音频约 130ms，够用。
    """

    def __init__(self, *, model, language: str = "Chinese", **kwargs):
        super().__init__(settings=STTSettings(model=ASR_MODEL, language=None), **kwargs)
        self._model = model
        self._language = language

    @property
    def wants_wav_segments(self) -> bool:
        return False  # 直接要 16-bit PCM

    def can_generate_metrics(self) -> bool:
        return True

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        try:
            await self.start_processing_metrics()
            pcm = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
            if self.sample_rate != 16000:
                raise ValueError(f"Qwen3-ASR 要 16kHz 输入，收到的是 {self.sample_rate}Hz")
            result = await _on_mlx(self._model.generate, pcm, language=self._language)
            await self.stop_processing_metrics()
            text = result.text.strip()
            if text:
                logger.info(f"听到一句，{len(text)} 字")  # 不记原话：通话内容不落盘
                yield TranscriptionFrame(text, self._user_id, time_now_iso8601())
        except Exception as e:
            yield ErrorFrame(error=f"Qwen3-ASR 识别失败：{e}")


class Qwen3TTSService(TTSService):
    """流式合成：模型每产出约 0.32 秒音频就推一帧出去。音色在 settings.voice，通话中可用
    TTSUpdateSettingsFrame 换。"""

    def __init__(self, *, model, voice: str, **kwargs):
        super().__init__(
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(model=TTS_MODEL, voice=voice, language=None),
            **kwargs,
        )
        self._model = model
        self._resampler = create_stream_resampler()

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        if (pcm := canned.get((self._settings.voice, text))) is not None:
            audio = await self._resampler.resample(pcm, TTS_RATE, self.sample_rate)
            yield TTSAudioRawFrame(audio=audio, sample_rate=self.sample_rate, num_channels=1, context_id=context_id)
            return
        loop = asyncio.get_running_loop()
        chunks: asyncio.Queue = asyncio.Queue()
        stop = threading.Event()  # 被打断时让工作线程停下，不白白占着 GPU
        voice = self._settings.voice
        ref_audio, ref_text = str(VOICES / f"{voice}.wav"), (VOICES / f"{voice}.txt").read_text().strip()

        def generate():
            try:
                for r in self._model.generate(
                    text=text,
                    ref_audio=ref_audio,
                    ref_text=ref_text,
                    stream=True,
                    streaming_interval=0.32,
                ):
                    if stop.is_set():
                        break
                    loop.call_soon_threadsafe(chunks.put_nowait, np.array(r.audio))
            except Exception as e:
                loop.call_soon_threadsafe(chunks.put_nowait, e)
            finally:
                loop.call_soon_threadsafe(chunks.put_nowait, None)

        try:
            await self.start_tts_usage_metrics(text)
            _mlx.submit(generate)
            started = False
            while (chunk := await chunks.get()) is not None:
                if isinstance(chunk, Exception):
                    raise chunk
                if not started:
                    chunk = skip_silence(chunk)
                    if not len(chunk):
                        continue
                    started = True
                await self.stop_ttfb_metrics()
                pcm = (np.clip(chunk, -1, 1) * 32767).astype(np.int16).tobytes()
                audio = await self._resampler.resample(pcm, TTS_RATE, self.sample_rate)
                yield TTSAudioRawFrame(audio=audio, sample_rate=self.sample_rate, num_channels=1, context_id=context_id)
        except Exception as e:
            yield ErrorFrame(error=f"Qwen3-TTS 合成失败：{e}")
        finally:
            stop.set()
            await self.stop_ttfb_metrics()
