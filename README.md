# walkie

用手机给电脑打电话，电话那头是一个 agent 会话（比如 Claude Code）。手机经 tailnet 打开通话页，本机的 Qwen3-ASR 听、Qwen3-TTS 说；agent 用 `walkie wait` 收你说的话，用 `walkie say` 回话。

```
手机 Safari（通话页）──wss──▶ tailscale serve (HTTPS) ──▶ 127.0.0.1:7860
                       Pipecat：Silero VAD → Qwen3-ASR → Bridge → Qwen3-TTS
                                                            │  ▲
                                         unix socket（0700） │  │
                                                            ▼  │
                                              agent：walkie wait / walkie say
```

`nix develop -c bin/walkie setup` 装依赖，`bin/walkie serve` 起服务，手机打开 `https://<本机>.ts.net/`。其余子命令见 `bin/walkie`。要 Apple Silicon（MLX）。

## 为什么这样做

- **声音走 WebSocket，不用 WebRTC。** 手机上的 tailscale 如果跑在别的 VPN 里，Safari 的 ICE 候选里就没有 tailnet 地址，WebRTC 连不上。音频改走打开网页的那条 HTTPS，页面打得开就通得上。
- **通话页自己写，不用 Pipecat 的 prebuilt。** prebuilt 断线不重连，播放也没有 jitter buffer。服务端发声音时比手机的播放进度最多领先 0.5s（send-ahead），余量攒在页面的 jitter buffer 里，吸收中继的抖动；TTS 比实时快 3 倍多，所以第一声不会因此变晚。
- **断线不等于挂断。** 断了以后服务端等 15s，这期间重连上还是同一通电话，agent 察觉不到；这时 `say` 的话先攒着，接回来再念。
- **agent 接口不在通话端口上。** 通话端口经 tailscale serve 给手机；agent 接口单开一个 unix socket，放在 0700 目录里，serve 怎么配都暴露不到它。也正因为接口只是几条命令，电话那头可以是任何会跑命令的东西。
- **声音本地合成，不克隆真人。** 预设音色念得僵，所以先用 VoiceDesign 按描述生成一段口语化的参考录音（`spike/design_voices.py`），实时合成时用 0.6B Base 模型照着它克隆。声音和文字都不出本机，转写也不落盘。

从说完到听到第一声约 1.35s：VAD 等停顿用掉 0.6s，克隆的声音每句开头还有约 0.5s 静音，ASR 加 TTS 首包只占约 0.3s。真打电话时，大头是 agent 想怎么回的时间。

## 给 agent 的约定

- 回话要短，一两句，先说结论。
- 要干活先 `say` 一声"嗯，我看看"，不然对方以为电话卡了。
- VAD 会把一句话切成几条 `heard`；看着没说完，就再 `wait` 一会儿。
- 还不能主动打给手机，别说"有结果我打给你"。

## 还没做的

- 锁屏后声音会停，电脑也不能主动打给手机：都要原生 App 加 CallKit。
- 手机那边谁说的话都会交给 agent，分不出是谁。
- 下一步的思路：大头在 agent 想的时间，所以前面放一个快的 LLM 当前台，一秒内接话、能答的直接答，答不了的应一声再交给 agent；前台只照任务状态说进度，从不替 agent 说结果。判断"说完了"以文字为主（中文 end-of-turn 模型）、声学模型（Smart Turn）为辅，因为后者的中文准确率低。
