"""用 Qwen3-TTS 换个音色合成一句问话，前后补静音，存成 48k wav 当假手机的麦克风。"""
import numpy as np, soundfile as sf
from mlx_audio.tts.utils import load_model
tts = load_model("mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-bf16")
a = np.concatenate([np.array(r.audio) for r in tts.generate_custom_voice(text="喂，你好，帮我看一下现在服务器的状态怎么样？", speaker="Dylan", language="Chinese")])
z = np.zeros(24000, dtype=np.float32)
sf.write("spike/question.wav", np.concatenate([z, a, z, z, np.zeros(24000 * 40, dtype=np.float32)]), 24000)
print("问话时长", len(a) / 24000)
