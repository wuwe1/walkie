// 通话界面：一台扁平的仪器面板，和通话页一样。上面是四个指示灯（听 / 想 / 说 / 链路）、一行大字状态、电平表和读数，
// 下面是最近 3 句转写；最底下是整行的静音键和挂断拨杆（没通时是"接通"）。说话不用按任何键，屏幕上点哪里都不会挂断。
import SwiftUI

struct CallView: View {
    let phone: Phone
    @AppStorage(ServerURL.defaultsKey) private var server = ""
    @State private var settings = false
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        GeometryReader { geo in
            let m = Metrics.fitting(height: geo.size.height)
            let _ = phone.ticks // 通着的时候每 0.1 秒刷新一次：计时、闪烁、断了几秒都跟着走
            let now = Date()
            VStack(spacing: 0) {
                header(m)
                lamps(m, now)
                state(m, now)
                meter(m, now)
                readouts(m, now)
                transcript(m, now)
                footer(m)
            }
        }
        .background(Color.panel)
        .foregroundStyle(Color.ink)
        .sheet(isPresented: $settings) { SettingsView() }
        .onAppear { if ServerURL.webSocket(from: server) == nil { settings = true } }
        .onChange(of: scenePhase) { _, p in if p == .active { phone.foreground() } }
    }

    // MARK: 显示什么

    private enum Mode { case idle, dialing, quiet, listen, think, talk, muted, reconnecting, ended }

    // 大字状态那一行显示什么。用户一开口就会打断 walkie，所以"正在听"优先
    private var mode: Mode {
        switch phone.phase {
        case .idle: return .idle
        case .dialing: return .dialing
        case .reconnecting: return .reconnecting
        case .ended: return .ended
        case .live:
            if phone.sound == .listening { return .listen }
            if phone.sound == .speaking { return .talk }
            if phone.muted { return .muted }
            if phone.thinkingSince != nil { return .think }
            return .quiet
        }
    }

    private func seconds(since d: Date?, _ now: Date) -> Int { d.map { max(0, Int(now.timeIntervalSince($0))) } ?? 0 }

    private func mmss(_ s: Int) -> String { String(format: "%02d:%02d", s / 60, s % 60) }

    private func db(_ rms: Float) -> String { rms > 0.001 ? "\(Int((20 * log10(rms)).rounded())) dB" : "— dB" }

    // [代号, 大字, 副标题, 电平表左上角]
    private func copy(_ now: Date) -> (String, String, String, String) {
        let think = seconds(since: phone.thinkingSince, now)
        switch mode {
        case .idle:
            if let f = phone.failure { return ("NO MIC", f.title, f.sub, "NO LINK") }
            return ("STANDBY", "未接通", "点下面的“接通”，打给电脑上的 walkie", "NO LINK")
        case .dialing: return ("DIAL", "正在接通…", "连到电脑上的 walkie", "DIAL")
        case .quiet: return ("IDLE", "安静", "直接说就行，不用按键", "IN · 环境")
        case .listen: return ("LISTEN", "正在听", "听到了，接着说", "IN · 你")
        case .think: return ("THINK", "正在想", "听完了，等它回话 · 已等 \(think) 秒", "WAIT \(mmss(think))")
        case .talk: return ("TALK", "walkie 在说", "开口就能打断它", "OUT · walkie")
        case .muted: return ("MIC OFF", "已静音", "你的麦克风关了，walkie 听不到", "IN · 已关")
        case .reconnecting: return ("LINK LOST", "重连中", "第 \(phone.attempt) 次重连 · 这会儿说的话传不过去", "RETRY")
        case .ended:
            let s = Int((phone.endedAt ?? now).timeIntervalSince(phone.startedAt ?? now))
            return ("END", "通话结束", "时长 \(mmss(max(0, s))) · 你挂断了", "END")
        }
    }

    /// 闪烁：1 秒一个周期，亮暗各半。界面每 0.1 秒随电平表刷新一次，所以按钟点算就行。
    private func blinkOn(_ now: Date) -> Bool {
        reduceMotion || Int(now.timeIntervalSinceReferenceDate * 2) % 2 == 0
    }

    // MARK: 顶栏

    private func header(_ m: Metrics) -> some View {
        HStack(spacing: 10) {
            Text("walkie").font(.system(size: 22, weight: .bold)).tracking(-0.44)
            Text("CH 01 · 私有网络").label().lineLimit(1)
            if phone.recording {
                Text("REC · 录音中").font(.mono(11)).padding(.horizontal, 6).padding(.vertical, 2)
                    .background(Color.ink).foregroundStyle(Color.panel)
                    .accessibilityIdentifier("rec")
            }
            Spacer(minLength: 0)
            Text(phone.note).font(.mono(11)).lineLimit(1).truncationMode(.tail)
            if !phone.inCall {
                Button { settings = true } label: {
                    Image(systemName: "gearshape").font(.system(size: 18))
                }
                .accessibilityLabel("设置")
            }
        }
        .padding(.horizontal, 20)
        .frame(height: m.head)
        .rule(.bottom)
    }

    // MARK: 四个指示灯

    private func lamps(_ m: Metrics, _ now: Date) -> some View {
        let live = phone.phase == .live
        let playing = phone.inCall && phone.sound == .speaking
        let hearing = live && !phone.muted && phone.sound == .listening
        let thinking = live && phone.thinkingSince != nil && !playing
        let link: (Color?, String, Bool) = switch phone.phase {
        case .live: (.ink, "LINK", false)
        case .reconnecting: (.accent, "LOST", true)
        case .dialing: (.ink, "DIAL", true)
        default: (nil, "OFF", false)
        }
        return HStack(spacing: 0) {
            lamp(hearing ? .accent : nil, phone.muted ? "MUTED" : "LISTEN", "听", blink: false, m, now)
            lamp(thinking ? .accent : nil, "THINK", "想", blink: thinking, m, now).rule(.leading)
            lamp(playing ? .accent : nil, "TALK", "说", blink: false, m, now).rule(.leading)
            lamp(link.0, link.1, "链路", blink: link.2, m, now).rule(.leading)
        }
        .frame(height: m.lamps)
        .rule(.bottom)
    }

    private func lamp(_ on: Color?, _ code: String, _ cn: String, blink: Bool, _ m: Metrics, _ now: Date) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 8) {
                Rectangle()
                    .fill(on.map { blink && !blinkOn(now) ? Color.clear : $0 } ?? .clear)
                    .frame(width: 12, height: 12)
                    .overlay(Rectangle().strokeBorder(Color.ink, lineWidth: 1.5))
                    .opacity(blink && !blinkOn(now) ? 0 : 1)
                Text(code).label().lineLimit(1).minimumScaleFactor(0.7)
            }
            Text(cn).font(.system(size: 15, weight: .medium))
        }
        .padding(.top, m.gap)
        .padding(.leading, 14)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(cn)：\(on == nil ? "灭" : "亮")")
    }

    // MARK: 大字状态

    private func state(_ m: Metrics, _ now: Date) -> some View {
        let (code, title, sub, _) = copy(now)
        return VStack(alignment: .leading, spacing: 0) {
            Text("MODE / \(code)").font(.mono(12)).tracking(0.96).foregroundStyle(Color.mid)
            Text(title).font(.system(size: m.title, weight: .bold)).tracking(-0.38).lineLimit(1).minimumScaleFactor(0.6)
                .padding(.top, 6)
                .accessibilityIdentifier("title")
            Text(sub).font(.system(size: 15)).foregroundStyle(Color.mid).lineLimit(2)
                .frame(minHeight: 22, alignment: .topLeading)
                .padding(.top, 4)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 20)
        .padding(.top, m.gap + 6)
        .padding(.bottom, m.gap + 4)
        .rule(.bottom)
    }

    // MARK: 电平表：用户在说是黑底，walkie 在说是橙底

    private func meter(_ m: Metrics, _ now: Date) -> some View {
        let md = mode
        let (bg, fg, bar): (Color, Color, Color) = switch md {
        case .listen: (.ink, .panel, .panel)
        case .talk: (.accent, .onAccent, .onAccent)
        default: (.clear, .ink, .mid)
        }
        let (_, _, _, left) = copy(now)
        let lost = min(seconds(since: phone.lostAt, now), Phone.graceS)
        let right = switch md {
        case .listen, .quiet: db(phone.micRMS)
        case .talk: db(phone.outRMS)
        case .think: "等回话"
        case .muted: "— dB"
        case .reconnecting: "\(lost) / \(Phone.graceS) s"
        default: ""
        }
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(left)
                Spacer()
                Text(right)
            }
            .font(.mono(11)).tracking(0.66).frame(height: 16)
            if phone.phase == .reconnecting {
                retry(m, now)
            } else {
                bars(m, bar, scanning: md == .think)
            }
        }
        .foregroundStyle(fg)
        .padding(.horizontal, 20)
        .padding(.vertical, 10)
        .frame(height: m.meter, alignment: .top)
        .frame(maxWidth: .infinity)
        .background(bg)
        .rule(.bottom)
        .accessibilityHidden(true)
    }

    private func bars(_ m: Metrics, _ color: Color, scanning: Bool) -> some View {
        // 在想：扫描光标来回走（服务端在等 agent，没有声音可量）
        let span = 2 * Phone.bars - 2
        let pos = phone.ticks % span
        let at = pos < Phone.bars ? pos : span - pos
        return HStack(spacing: 4) {
            ForEach(0..<Phone.bars, id: \.self) { i in
                let d = abs(i - at)
                let level = scanning ? (d == 0 ? 0.66 : d == 1 ? 0.33 : 0) : phone.levels[i]
                Rectangle()
                    .fill(scanning && d <= 1 ? Color.accent : color)
                    .frame(height: max(2, m.bars * level))
            }
        }
        .frame(height: m.bars)
    }

    private func retry(_ m: Metrics, _ now: Date) -> some View {
        let n = seconds(since: phone.lostAt, now)
        let g = Phone.graceS
        let text = phone.startedAt == nil ? "还没接通过 · 第 \(phone.attempt) 次"
            : n < g ? "已断 \(n) 秒 · \(g) 秒内连上仍是这通电话" : "已断 \(n) 秒 · 过了 \(g) 秒，接上算新的一通"
        return VStack(alignment: .leading, spacing: m.gap) {
            HStack(spacing: 4) {
                ForEach(0..<g, id: \.self) { i in
                    Rectangle().fill(i < n ? Color.accent : .clear).frame(height: 20)
                        .overlay(Rectangle().strokeBorder(Color.ink, lineWidth: 1.5))
                }
            }
            Text(text).font(.mono(13))
        }
        .frame(height: m.bars)
    }

    // MARK: 读数

    private func readouts(_ m: Metrics, _ now: Date) -> some View {
        let inCall = phone.inCall
        let time = phone.startedAt.map { mmss(Int((phone.phase == .ended ? phone.endedAt ?? now : now).timeIntervalSince($0))) } ?? "--:--"
        let lat = phone.phase == .live ? phone.rtt.map { "\($0) ms" } ?? "—" : "—"
        let spkr = !inCall ? "—" : phone.sound == .listening ? "你" : phone.sound == .speaking ? "walkie" : "—"
        let mic = !inCall ? "—" : phone.muted ? "关" : "开"
        return VStack(spacing: 0) {
            HStack(spacing: 0) {
                readout("时长 TIME", time, m).rule(.trailing)
                readout("延迟 LAT", lat, m)
            }
            .rule(.bottom)
            HStack(spacing: 0) {
                readout("发言 SPKR", spkr, m).rule(.trailing)
                readout("麦克风 MIC", mic, m)
            }
        }
        .rule(.bottom)
    }

    private func readout(_ label: String, _ value: String, _ m: Metrics) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(label).label()
            Text(value).font(.mono(m.value)).monospacedDigit().lineLimit(1)
        }
        .padding(.horizontal, 20)
        .padding(.top, m.gap - 2)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .frame(height: m.cell, alignment: .top)
        .clipped()
        .accessibilityElement(children: .combine)
    }

    // MARK: 转写：最近 3 句，只在内存里

    private func transcript(_ m: Metrics, _ now: Date) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("转写 TRANSCRIPT").label()
            Spacer(minLength: 0)
            if phone.lines.isEmpty {
                line("—", "接通后这里显示最近 3 句；只在这一页里，不存", live: false, empty: true, now)
            }
            ForEach(phone.lines) { l in
                let last = l.id == phone.lines.last?.id
                let live = last && ((l.who == "你" && phone.sound == .listening) || (l.who == "walkie" && phone.sound == .speaking))
                line(l.who, l.text, live: live, empty: false, now)
            }
        }
        .padding(.horizontal, 20)
        .padding(.top, m.gap)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .clipped()
    }

    private func line(_ who: String, _ text: String, live: Bool, empty: Bool, _ now: Date) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(who).label().frame(width: 48, alignment: .leading)
            // 最后一句的人正在出声，句尾闪一个光标
            Text(live && blinkOn(now) ? "\(text) ▍" : text)
                .font(.system(size: 15))
                .foregroundStyle(empty ? Color.mid : Color.ink)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(empty ? "line-empty" : "line")
    }

    // MARK: 底部

    @ViewBuilder
    private func footer(_ m: Metrics) -> some View {
        VStack(spacing: 0) {
            if phone.inCall {
                muteButton(m)
                LeverView(height: m.lever, gap: m.gap) { phone.hangup() }
            } else {
                answerButton(m)
            }
        }
        .padding(.horizontal, 20)
        .padding(.top, m.gap)
        .padding(.bottom, m.gap + 8)
    }

    private func muteButton(_ m: Metrics) -> some View {
        Button { phone.toggleMute() } label: {
            HStack {
                HStack(spacing: 10) {
                    Image(systemName: phone.muted ? "mic.slash" : "mic").font(.system(size: 18)).frame(width: 22)
                    Text(phone.muted ? "取消静音" : "静音").font(.system(size: 16, weight: .medium))
                }
                Spacer()
                Text(phone.muted ? "MIC OFF" : "MIC ON").font(.mono(12)).tracking(0.96)
            }
            .padding(.horizontal, 16)
            .frame(height: m.mute)
            .frame(maxWidth: .infinity)
            .background(phone.muted ? Color.ink : .clear)
            .foregroundStyle(phone.muted ? Color.panel : Color.ink)
            .overlay(Rectangle().strokeBorder(Color.ink, lineWidth: 1.5))
            .contentShape(Rectangle())
        }
        .buttonStyle(Pressed())
        .accessibilityIdentifier("mute")
        .accessibilityAddTraits(phone.muted ? .isSelected : [])
    }

    private func answerButton(_ m: Metrics) -> some View {
        Button { Task { await phone.start() } } label: {
            HStack {
                Text(phone.phase == .ended ? "再次接通" : "接通").font(.system(size: 18, weight: .bold))
                Spacer()
                Text("CONNECT").font(.mono(12)).tracking(0.96)
            }
            .padding(.horizontal, 20)
            .frame(height: m.lever)
            .frame(maxWidth: .infinity)
            .background(Color.ink)
            .foregroundStyle(Color.panel)
            .contentShape(Rectangle())
        }
        .buttonStyle(Pressed())
        .accessibilityIdentifier("answer")
    }
}

/// 按下时淡一点，不缩放、不变色。
private struct Pressed: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label.opacity(configuration.isPressed ? 0.82 : 1)
    }
}
