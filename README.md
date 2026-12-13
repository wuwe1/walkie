# walkie

用手机给电脑打电话，电话那头是一个 agent 会话（比如 Claude Code）。手机经 tailnet 打开通话页，本机的 Qwen3-ASR 听、Qwen3-TTS 说；前台（DeepSeek）接整通电话，要会话做事时开一个任务交给它；会话做完用 `reply` / `task` 回话。

```
手机 Safari（通话页）──wss──▶ tailscale serve (HTTPS) ──▶ 127.0.0.1:7860
              Pipecat：Silero VAD → turn 判断 → Floor → Qwen3-TTS
                                                  │  ▲
                                前台 DeepSeek（自己答 / 开任务）
                                                  │  ▲   A2A Message / Task（内存里）
                               unix socket（0700） │  │
                                                  ▼  │
         会话：walkie channel（MCP）或者 walkie next / reply / task / status
```

`nix develop -c bin/walkie setup` 装依赖，`bin/walkie serve` 起服务，手机打开 `https://<本机>.ts.net/`。其余子命令见 `bin/walkie`。要 Apple Silicon（MLX）。

也可以不用 Safari，用 `ios/` 里的原生 App 打（协议同一个，锁屏、切走不断，接 CallKit，锁屏和灵动岛上有显示状态和任务的 Live Activity；地区设在中国大陆的手机上系统不给 CallKit，就只用后台音频）：`cd ios && nix develop .. -c xcodegen` 生成工程，签名照 `ios/Local.xcconfig.example` 填。

目录：`server/` 是服务端（Python，uv 项目，venv 在 `server/.venv`），`web/` 是通话页（服务端直接从这里给），`ios/` 是 App，`protocol/` 是三边测试共用的协议样例。合并前跑 `nix develop -c bin/walkie test`：Python、Node，有 Xcode 再加 iOS 单元测试。

## 为什么这样做

- **声音走 WebSocket，不用 WebRTC。** 手机上的 tailscale 如果跑在别的 VPN 里，Safari 的 ICE 候选里就没有 tailnet 地址，WebRTC 连不上。音频改走打开网页的那条 HTTPS，页面打得开就通得上。
- **通话页自己写，不用 Pipecat 的 prebuilt。** prebuilt 断线不重连，播放也没有 jitter buffer。服务端发声音时比手机的播放进度最多领先 0.5s（send-ahead），余量攒在页面的 jitter buffer 里，吸收中继的抖动；TTS 比实时快 3 倍多，所以第一声不会因此变晚。
- **断线不等于挂断。** 断了以后服务端等 15s，这期间重连上还是同一通电话，agent 察觉不到；这时 `reply` 的话先攒着，接回来再念。
- **说完一轮才交出。** 停顿 0.2s 就判断一次：Qwen3-ASR 把这一轮从头重认，FireRed 中文 EoT 看文字、Smart Turn 看语气，以文字为主（Smart Turn 的中文常把半句判成说完）。两个都有把握就马上交，否则静音满 0.8s、文字明显没完的 2.5s、句末是"等一下""我想想"的 10s 再交；交出前又开口就并进同一轮。只有"嗯""对""好"的一轮丢掉，也不打断 walkie 说话。阈值是起点：`walkie serve --record` 把每一轮的音频和打分存在本机（0700），`walkie replay` 换阈值重跑，报误切率和平均等待。
- **前台接整通电话，会话只管做事。** 会话想一轮要几秒到几十秒，短电话里接不上，所以每句话给 DeepSeek V4 Flash（关思考，首字约 0.3s）：寒暄、常识、问进度它自己答；要会话做事或拍板，它应一声，把用户的意思写成一段自足的话，开一个 Task 交过去（补充、取消发给原来的 Task），接着聊。原话不再逐句交给会话。它从不说任务的结果，问进度只照 Task 状态说。电脑那边没有会话在接（没挂着 `next`，也不是刚取走消息还在忙）时，Task 照开、攒着，等会话接上一起取走，但前台直说"现在没人接，我先记下"，不说"我让它去查"。会话的回话在通话中就念，挂了就留到下次接通先说；挂断时前台写几行摘要交给会话。DeepSeek 慢了或者挂了，只念预合成的"嗯。"：0.9s 还没有话就念它，2.5s 没回音或者出错，这句的原话交给会话。
- **协议照 A2A 1.0 的子集。** 一通电话一个 `contextId`，两个方向都是 `Message`，要干活才开 `Task`。Claude Code 会话当不了 HTTP 服务端，所以传输倒过来：walkie 当服务端，会话用命令拉取，数据格式不变。
- **agent 接口不在通话端口上。** 通话端口经 tailscale serve 给手机；agent 接口单开一个 unix socket，放在 0700 目录里，serve 怎么配都暴露不到它。也正因为接口只是几条命令，电话那头可以是任何会跑命令的东西。
- **声音本地合成，不克隆真人。** 预设音色念得僵，所以先用 VoiceDesign 按描述生成一段口语化的参考录音（`walkie design-voices`），实时合成时用 0.6B Base 模型照着它克隆。声音不出本机；转写的文字会发给 DeepSeek（包括旁人的话，不想发就按页面上的静音），不落盘、不进日志。

从说完到听到前台的第一声 p50 1.15s、p90 1.47s（`walkie bench --n 20`）：turn 判断 p50 0.37s（VAD 停顿 0.2s，ASR 约 0.11s，EoT 0.02s），前台出第一句约 0.4s，TTS 出第一声约 0.3s（克隆的声音每句开头那段静音已经去掉）。会话的回答随后到。

## 给会话的约定

Claude Code 会话用 channel：在会话的工作目录放一个 `.mcp.json`，

```json
{"mcpServers": {"walkie": {"command": "<walkie 的目录>/bin/walkie", "args": ["channel"]}}}
```

再用 `claude --dangerously-load-development-channels server:walkie` 启动。walkie serve 没在跑，channel 会在后台拉起它（日志在 `$WALKIE_STATE/serve.log`）。任务、补充、摘要以 `<channel source="walkie" kind=…>` 推进会话，怎么回在 channel 的 instructions 里；工具 `reply`、`task_update`、`task_new`、`status`、`voice` 和下面的命令一一对应。

别的 agent 用命令：

- 后台挂着 `walkie next`（Claude Code 里用 `run_in_background`），有消息它就退出、把你叫起来；处理完再挂上。每行一个 JSON：`{"task":…}` 是前台开的任务，要做的事在 `history` 里；`{"message":…}` 带 `taskId` 的是对这个任务的补充、取消或者对你提问的回答，`walkie/front` 是 `none`、`acked` 的是前台没接上时用户的原话；`{"summary":…}` 是挂断后的摘要；`{"call":…}` 是接通、挂断。
- 说话用 `walkie reply "<口语>"`，原样念：一两句，先说结论。代码、反引号、链接会被拒（退出码 2），留在终端里。挂断了也收下（返回里带 `"held": true`），下次接通先说，所以写成单独听也懂的话。
- 前台开的任务做完 `walkie task <id> --state completed --say "<一句结论>"`；要用户拍板用 `--state input-required --say "<问题>"`。用户说不做了，停手再置 `canceled`。自己要做的长活可以 `walkie task new <≤16 字标题>`，前台好报进度。
- 带 `walkie/interruptedAt` 的是你说的话被用户打断了，值是念到第几个字。
- 退出码：2 用法错，3 状态不能这样改，4 没有这个任务（walkie 重启过），5 walkie 没在跑，6 另一个会话的 `next`（或者 channel）接管了（别再挂，免得两边来回抢）。
- 你在跑前台命令时，`next` 的通知要等这条命令返回才送到（实测：消息到了，25s 后命令返回时才看到）。超过几秒的命令放后台跑。
- 还不能主动打给手机，别说"有结果我打给你"。

## 还没做的

- 锁屏后声音会停，电脑也不能主动打给手机：都要原生 App 加 CallKit。
- 手机那边谁说的话都会交给前台和会话，分不出是谁。
