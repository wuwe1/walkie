"""识别假手机录到的回复，并找出第一段有声音的位置。"""
import sys, numpy as np, soundfile as sf
from mlx_audio.stt import load
a, sr = sf.read(sys.argv[1], dtype="float32")
a = a.mean(axis=1) if a.ndim > 1 else a
win = sr // 50; e = np.array([np.abs(a[i:i+win]).max() for i in range(0, len(a) - win, win)])
voiced = np.where(e > 0.02)[0]
print(f"录音 {len(a)/sr:.1f}s，有声音的部分 {voiced[0]*0.02:.2f}s 到 {voiced[-1]*0.02:.2f}s" if len(voiced) else "录音里没有声音")
import scipy.signal as ss
a16 = ss.resample_poly(a, 16000, sr).astype(np.float32)
print("识别：", load("mlx-community/Qwen3-ASR-0.6B-8bit").generate(a16, language="Chinese").text)
