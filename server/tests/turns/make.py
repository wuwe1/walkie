"""生成 turn 判断的离线回放集：按 cases.toml 用 Qwen3-TTS 的预设音色一段一段合成，段间垫上静音当停顿。

每段合成完用 Qwen3-ASR 认一遍，对不上原文就重来（很短的段 TTS 常念出别的话）。
每条存一个 flac 和一个 json（这条是什么、原文、停顿）；各次停顿的分数再由 walkie replay 算出来写进 json：
  cd server && PYTHONPATH=src .venv/bin/python tests/turns/make.py
  ../bin/walkie replay --rescore --write tests/turns

局限：每段单独合成，段尾是念完一句的语气，不像真人句中停顿那样拖音；所以语气模型在这里偏向"说完了"。
"""

import difflib
import itertools
import json
import tomllib
from pathlib import Path

import numpy as np
import soundfile as sf

from walkie.bench import QUESTION_MODEL, to_pcm
from walkie.qwen import ASR_MODEL
from walkie.turns import RATE, plain

HERE = Path(__file__).parent
PAUSES = [0.4, 0.6, 0.8, 1.0, 1.2, 1.5]  # 句中停顿依次取这些秒数
SPEAKERS = ["vivian", "serena", "uncle_fu", "eric", "dylan"]  # 说中文的预设音色
LEAD_S, TAIL_S = 0.5, 1.0
PAD_S = 0.1  # 每段两头留的
TRIES = 8


def trim(pcm: np.ndarray) -> np.ndarray:
    """只留 Silero 认作说话的那段（每 32ms 置信度 ≥ 0.5），两头各留 PAD_S：TTS 常在前后带气声、杂音，会把停顿拉长。"""
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    vad = SileroVADAnalyzer()
    vad.set_sample_rate(RATE)
    n, pad = 512, int(PAD_S * RATE)
    on = [i for i in range(0, len(pcm) - n + 1, n) if vad.voice_confidence(pcm[i : i + n].tobytes()) >= 0.5]
    return pcm[max(0, on[0] - pad) : on[-1] + n + pad] if on else pcm[:0]


def parse(script: str, pauses) -> list[str | float]:
    """"a|b|2.5|c" → ["a", 下一个默认停顿, "b", 2.5, "c"]。"""
    out: list[str | float] = []
    for piece in script.split("|"):
        try:
            out.append(float(piece))
        except ValueError:
            if out and isinstance(out[-1], str):
                out.append(next(pauses))
            out.append(piece)
    return out


def synth(tts, asr, text: str, speaker: str) -> np.ndarray:
    """合成一段，认出来和原文对得上才要；都对不上就要最像的那次。"""
    best, best_ratio = None, -1.0
    for _ in range(TRIES):
        gen = tts.generate_custom_voice(text=text, speaker=speaker, language="Chinese")
        pcm = trim(to_pcm(np.concatenate([np.array(r.audio) for r in gen]), tts.sample_rate))
        heard = plain(asr.generate(pcm.astype(np.float32) / 32768, language="Chinese").text)
        ratio = difflib.SequenceMatcher(None, heard, plain(text)).ratio()
        if ratio > best_ratio:
            best, best_ratio = pcm, ratio
        if ratio == 1.0 or (len(plain(text)) > 3 and ratio >= 0.8):
            return pcm
    print(f"  {text!r} 合成 {TRIES} 次都对不上，用最像的（{best_ratio:.2f}）")
    return best


def main():
    from mlx_audio.stt import load as load_stt
    from mlx_audio.tts.utils import load_model

    tts = load_model(QUESTION_MODEL)
    asr = load_stt(ASR_MODEL)
    cases = tomllib.loads((HERE / "cases.toml").read_text())
    pauses, speakers = itertools.cycle(PAUSES), itertools.cycle(SPEAKERS)
    for kind in ("pause", "full", "hold", "backchannel"):
        for n, script in enumerate(cases[kind], 1):
            speaker = next(speakers)
            parts = [np.zeros(int(LEAD_S * RATE), np.int16)]
            gaps = []
            for p in parse(script, pauses):
                if isinstance(p, float):
                    parts.append(np.zeros(int((p - 2 * PAD_S) * RATE), np.int16))  # 两头留的也算停顿
                    gaps.append(p)
                else:
                    parts.append(synth(tts, asr, p, speaker))
            parts.append(np.zeros(int(TAIL_S * RATE), np.int16))
            name = f"{kind}-{n:02d}"
            sf.write(HERE / f"{name}.flac", np.concatenate(parts), RATE)
            meta = {"kind": kind, "script": script, "speaker": speaker, "gaps": gaps}
            (HERE / f"{name}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
            print(name, script)


if __name__ == "__main__":
    main()
