"""要另外下载的模型：放在 $WALKIE_STATE/models/，按 sha256 校验。`walkie setup` 调这里的 fetch()。

Qwen3 的 ASR / TTS 由 mlx-audio 从 Hugging Face 缓存里取，Smart Turn 随 pipecat 一起装，都不在这里。
"""

import hashlib
import sys
import urllib.request
from pathlib import Path

from walkie import STATE

MODELS = STATE / "models"

# FireRedChat turn-detector 的中文模型（Apache-2.0）。钉在一个 commit 上，文件对不上 sha256 就不用
FIRERED = "https://huggingface.co/FireRedTeam/FireRedChat-turn-detector/resolve/1a53b2145cdac39f247a8d55922630635aadfaef"
FILES = {
    "firered-eot/chinese_best_model_q8.onnx": (
        f"{FIRERED}/chinese_best_model_q8.onnx",
        "e0738b2d2f8cf17ee75fc8ac8a36f2b0a9dcb29f288387df4ab7554f0c3f6317",
    ),
    "firered-eot/tokenizer.json": (
        f"{FIRERED}/tokenizer/tokenizer.json",
        "bf1b59b7b11c95f194f51708d918eea378e09d05f84c0e1656dc5180e8117088",
    ),
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def path(name: str) -> Path:
    """已经下载好的模型文件；没有就让人先跑 setup。"""
    p = MODELS / name
    if not p.exists():
        raise SystemExit(f"没有 {p}：先跑 walkie setup")
    return p


def fetch(models: Path = MODELS) -> None:
    for name, (url, want) in FILES.items():
        dest = models / name
        if dest.exists() and sha256(dest) == want:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        print(f"下载 {name}", file=sys.stderr)
        with urllib.request.urlopen(url, timeout=60) as r, part.open("wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        if (got := sha256(part)) != want:
            part.unlink()
            raise SystemExit(f"{name} 的 sha256 是 {got}，应为 {want}：不用这个文件")
        part.replace(dest)


if __name__ == "__main__":
    fetch()
