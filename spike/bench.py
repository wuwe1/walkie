"""最小验证：本机上 Qwen3-TTS 流式首包延迟、Qwen3-ASR 整句识别耗时。用法：python spike/bench.py [tts模型] [asr模型]"""
import sys, time
import numpy as np, soundfile as sf
from mlx_audio.tts.utils import load_model
from mlx_audio.stt import load as load_stt

TTS = sys.argv[1] if len(sys.argv) > 1 else "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-bf16"
ASR = sys.argv[2] if len(sys.argv) > 2 else "mlx-community/Qwen3-ASR-0.6B-8bit"
TEXT = ["好的，我收到了，这就去看看服务器的状态。", "部署已经完成，服务器上的三个服务都在正常运行，没有报错。"]

t = time.perf_counter(); tts = load_model(TTS); print(f"TTS 加载 {time.perf_counter()-t:.1f}s  {TTS}")
for rnd in range(3):  # 第一轮含预热
    for text in TEXT:
        t0 = time.perf_counter(); first = None; chunks = []
        for r in tts.generate_custom_voice(text=text, speaker="Vivian", language="Chinese", stream=True, streaming_interval=0.32):
            if first is None: first = time.perf_counter() - t0
            chunks.append(np.array(r.audio))
        total = time.perf_counter() - t0
        audio = np.concatenate(chunks); dur = len(audio) / tts.sample_rate
        print(f"  轮{rnd} 首包 {first*1000:.0f}ms  总 {total:.2f}s  音频 {dur:.2f}s  RTF {total/dur:.2f}  「{text[:10]}」")
sf.write("spike/out.wav", audio, tts.sample_rate)

t = time.perf_counter(); asr = load_stt(ASR); print(f"ASR 加载 {time.perf_counter()-t:.1f}s  {ASR}")
for rnd in range(3):
    t0 = time.perf_counter(); res = asr.generate("spike/out.wav", language="Chinese")
    print(f"  轮{rnd} 识别 {(time.perf_counter()-t0)*1000:.0f}ms  「{res.text}」")
