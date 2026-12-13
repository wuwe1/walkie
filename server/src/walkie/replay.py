"""离线回放 turn 判断：读录音（walkie serve --record）或回放集（server/tests/turns），换一组阈值重新跑决策，
报误切率和平均等待。

一条记录是一个 json 加同名的音频。json 的 pauses 是这一轮的每次停顿：at（说完在音频里第几秒）、silence
（静音了多久，最后一次是 null）、当时的文字、p_text、p_audio、took（判断用时）。--rescore 用模型从音频重算
pauses（要先 walkie setup），--write 把重算的写回 json。

- 交出的时刻：说完后 max(该档要等的秒数, VAD 的 0.2s + 判断用时)。
- 误切：在一轮最后一次停顿之前就交出了。用户重新开口要说满 0.2s VAD 才确认，这之前交出的也算。
- 平均等待：没误切的轮，从说完到交出。
- 录音里，交出后 --join 秒内用户又开口的，当成同一轮被切开了，接起来算（默认 1s：那时还听不到回话）。
- 回放集里 kind 是 backchannel 的应该丢掉，而且哪次停顿都不该打断正在念的。
"""

import argparse
import asyncio
import json
from dataclasses import dataclass, field, fields
from pathlib import Path

import numpy as np
import soundfile as sf

from walkie import STATE
from walkie.turns import RATE, VAD_STOP_S, Policy, Score, backchannel, plain

VAD_START_S = 0.2
AUDIO = (".wav", ".flac", ".ogg")


@dataclass
class Turn:
    name: str
    pauses: list[dict]
    kind: str = ""  # 回放集才有：pause / full / hold / backchannel


def score(p: dict) -> Score:
    return Score(p["text"], p["p_text"], p["p_audio"])


def outcome(pauses: list[dict], policy: Policy) -> tuple[int, float]:
    """在第几次停顿交出，说完后多久交出。"""
    for i, p in enumerate(pauses):
        at = max(policy.wait(score(p)), VAD_STOP_S + p["took"])
        if p["silence"] is None or at < p["silence"] + VAD_START_S:
            return i, at
    raise ValueError("最后一次停顿的 silence 应为 null")


def load(paths: list[Path]) -> list[dict]:
    files = sorted(f for p in paths for f in ([p] if p.is_file() else p.glob("*.json")))
    return [{"name": f.stem, "path": f, **json.loads(f.read_text())} for f in files]


def group(records: list[dict], join: float) -> list[Turn]:
    """录音按时间接起来：上一轮说完到这一轮开口不到 join 秒的，算同一轮。回放集一条就是一轮。"""
    out: list[Turn] = []
    last_end = None
    for r in sorted(records, key=lambda r: r.get("t0", 0)):
        pauses = [dict(p) for p in r["pauses"]]
        if not pauses:  # VAD 没报开口：什么也没发生
            if r.get("kind") == "backchannel":
                out.append(Turn(r["name"], [], "backchannel"))
            continue
        start = r["t0"] + r["speech_at"] if "t0" in r else None
        if out and start is not None and last_end is not None and start - last_end < join:
            out[-1].pauses[-1]["silence"] = start - last_end
            out[-1].pauses += pauses
            out[-1].name += "+" + r["name"]
        else:
            out.append(Turn(r["name"], pauses, r.get("kind", "")))
        last_end = r["t0"] + pauses[-1]["at"] if "t0" in r else None
    return out


@dataclass
class Report:
    turns: int = 0
    cut: list[tuple[Turn, int]] = field(default_factory=list)  # 误切的轮，在第几次停顿
    waits: list[float] = field(default_factory=list)
    tiers: dict[str, int] = field(default_factory=dict)
    backchannel: int = 0
    dropped: int = 0
    barged: list[str] = field(default_factory=list)

    @property
    def cut_rate(self) -> float:
        return len(self.cut) / self.turns if self.turns else 0.0

    @property
    def mean_wait(self) -> float:
        return float(np.mean(self.waits)) if self.waits else 0.0


def evaluate(ts: list[Turn], policy: Policy) -> Report:
    r = Report()
    for t in ts:
        if t.kind == "backchannel":
            r.backchannel += 1
            if not t.pauses:
                r.dropped += 1
                continue
            i, _ = outcome(t.pauses, policy)
            r.dropped += i == len(t.pauses) - 1 and backchannel(t.pauses[i]["text"])
            if any(plain(p["text"]) and not backchannel(p["text"]) for p in t.pauses):
                r.barged.append(t.name)
            continue
        if not plain(t.pauses[-1]["text"]) or backchannel(t.pauses[-1]["text"]):
            continue  # 录音里的附和、杂音：不算轮
        i, at = outcome(t.pauses, policy)
        r.turns += 1
        if i < len(t.pauses) - 1:
            r.cut.append((t, i))
        else:
            r.waits.append(at)
            tier = policy.tier(score(t.pauses[i]))
            r.tiers[tier] = r.tiers.get(tier, 0) + 1
    return r


def read_audio(record: dict) -> np.ndarray:
    for ext in AUDIO:
        if (f := record["path"].with_suffix(ext)).exists():
            pcm, rate = sf.read(f, dtype="int16")
            if rate != RATE:
                raise SystemExit(f"{f}：要 {RATE}Hz，是 {rate}Hz")
            return pcm
    raise SystemExit(f"{record['path']} 没有同名的音频")


async def rescore(pcm: np.ndarray, judge) -> list[dict]:
    """和通话里一样：Silero VAD 停顿 0.2s 触发一次判断，每次都从头识别。"""
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams, VADState

    vad = SileroVADAnalyzer(params=VADParams(stop_secs=VAD_STOP_S))
    vad.set_sample_rate(RATE)
    state, out, chunk = VADState.QUIET, [], RATE // 50
    for i in range(0, len(pcm) - chunk + 1, chunk):
        new = await vad.analyze_audio(pcm[i : i + chunk].tobytes())
        pos = (i + chunk) / RATE
        if new == state or new in (VADState.STARTING, VADState.STOPPING):
            continue
        state = new
        if new == VADState.SPEAKING and out:
            out[-1]["silence"] = round(pos - VAD_START_S - out[-1]["at"], 3)
        elif new == VADState.QUIET:
            s = await judge.score(pcm[: i + chunk].astype(np.float32) / 32768)
            out.append({"at": round(pos - VAD_STOP_S, 3), "silence": None, "text": s.text,
                        "p_text": round(s.p_text, 4), "p_audio": round(s.p_audio, 4), "took": round(s.took_s, 3)})
    return out


def main():
    p = argparse.ArgumentParser(prog="walkie replay", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("paths", nargs="*", type=Path, default=[STATE / "recordings"], help="记录的目录或 json（默认录音目录）")
    p.add_argument("--rescore", action="store_true", help="用模型从音频重算每次停顿的分数")
    p.add_argument("--write", action="store_true", help="把重算的分数写回 json")
    p.add_argument("--join", type=float, default=1.0, help="录音里交出后几秒内又开口算同一轮（默认 1）")
    p.add_argument("-v", "--verbose", action="store_true", help="列出误切的轮和它们的文字")
    for f in fields(Policy):
        p.add_argument(f"--{f.name.replace('_', '-')}", type=float, default=f.default)
    a = p.parse_args()
    policy = Policy(**{f.name: getattr(a, f.name) for f in fields(Policy)})

    records = load(a.paths)
    if not records:
        raise SystemExit(f"{' '.join(map(str, a.paths))} 里没有记录")
    if a.rescore:
        from mlx_audio.stt import load as load_stt

        from walkie.qwen import ASR_MODEL
        from walkie.turns import Judge

        judge = Judge(load_stt(ASR_MODEL))
        judge.warm()
        for r in records:
            r["pauses"] = asyncio.run(rescore(read_audio(r), judge))
            if a.write:
                meta = {k: v for k, v in r.items() if k not in ("name", "path")}
                r["path"].write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n")

    rep = evaluate(group(records, a.join), policy)
    print(f"{rep.turns} 轮：误切 {len(rep.cut)}（{rep.cut_rate:.1%}），没误切的平均等 {rep.mean_wait:.2f}s"
          f"（{'，'.join(f'{k} {v}' for k, v in sorted(rep.tiers.items()))}）")
    if rep.backchannel:
        print(f"附和 {rep.backchannel} 轮：丢掉 {rep.dropped}，会打断 {len(rep.barged)}")
    for t, i in rep.cut:
        q = t.pauses[i]
        line = f"  误切 {t.name}：第 {i + 1}/{len(t.pauses)} 次停顿，静音 {q['silence']:.2f}s，p_text {q['p_text']:.2f} p_audio {q['p_audio']:.2f}"
        print(line + (f"「{q['text']}」" if a.verbose else ""))


if __name__ == "__main__":
    main()
