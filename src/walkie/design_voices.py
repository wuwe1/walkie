"""用 Qwen3-TTS VoiceDesign（1.7B）按描述生成候选声音，存成 Base 模型克隆用的参考音频 + 文字。

预设音色（CustomVoice）念得僵：参考音频本身说得越像聊天，克隆出来越自然，所以台词也写成口语。
用法：walkie design-voices [只生成这些名字...]；不给名字就全部重新生成，已有的同名音色会被覆盖。
"""

import sys

import numpy as np
import soundfile as sf
from mlx_audio.tts.utils import load_model

from walkie import STATE

OUT = STATE / "voices"

# 台词：口语、带语气词、有停顿，十秒上下，克隆时作为 ref_text
LINE = "嗯，我刚看了一下，服务器那边都还挺正常的。你要是还想查点别的，直接跟我说就行，不着急。"

CANDIDATES = {
    "qingleng": "温柔清冷的年轻女声，说话轻声慢语，略带一点害羞，语气自然放松，像在跟熟人小声聊天，不是播音腔。",
    "pengyou": "二十多岁的女生，说话自然随意，语速适中，带一点笑意，像在跟好朋友打电话，口语化，不做作。",
    "wennuan": "三十岁左右的男声，声音低沉温和，状态放松，说话自然有停顿，像朋友在身边说话，不是电台腔。",
    "qingshuang": "二十多岁的年轻男声，声音干净清爽，说话随意自然，偶尔带点语气词，像同事之间日常聊天。",
    "coworker": "二十多岁的女生，声音干净利落，语速适中，说话有条理但很亲切，像靠谱的同事在跟你同步进度，不是播音腔。",
    "lazy": "二十五岁左右的女生，声音柔和带点气声，说话慢悠悠的，语气慵懒放松，像周末午后窝在沙发上聊天。",
}


def main(only: list[str]):
    if unknown := set(only) - CANDIDATES.keys():
        raise SystemExit(f"没有这些候选：{', '.join(sorted(unknown))}；可选：{', '.join(CANDIDATES)}")
    OUT.mkdir(parents=True, exist_ok=True)
    model = load_model("mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-bf16")
    for name, desc in CANDIDATES.items():
        if only and name not in only:
            continue
        audio = np.concatenate(
            [np.array(r.audio) for r in model.generate_voice_design(text=LINE, language="Chinese", instruct=desc)]
        )
        sf.write(OUT / f"{name}.wav", audio, model.sample_rate)
        (OUT / f"{name}.txt").write_text(LINE + "\n")
        (OUT / f"{name}.desc").write_text(desc + "\n")
        print(f"{name}: {len(audio) / model.sample_rate:.1f}s  {desc}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
