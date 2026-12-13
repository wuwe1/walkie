// 通话界面，照系统"电话"的通话中界面：上面是名字、状态和时长，中间是任务列表，下面一排圆形按键（静音、扬声器、转写）
// 和红色的挂断键，点一下就挂。转写（最近 3 句，只在内存里）放在 sheet 里。系统字体、SF Symbols、语义色，跟着系统的浅色深色。
import SwiftUI

struct CallView: View {
    let phone: Phone
    @AppStorage(ServerURL.defaultsKey) private var server = ""
    @State private var settings = false
    @State private var transcript = false
    @Environment(\.scenePhase) private var scenePhase

    static let maxTasks = 4

    var body: some View {
        VStack(spacing: 0) {
            topBar
            header
            Spacer(minLength: 20)
            if !phone.tasks.isEmpty { tasks }
            Spacer(minLength: 20)
            controls
        }
        .padding(.horizontal, 24)
        .padding(.bottom, 16)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemBackground))
        .sheet(isPresented: $settings) { SettingsView() }
        .sheet(isPresented: $transcript) {
            TranscriptView(phone: phone).presentationDetents([.medium, .large])
        }
        .onAppear { if ServerURL.webSocket(from: server) == nil { settings = true } }
        .onChange(of: scenePhase) { _, p in if p == .active { phone.foreground() } }
    }

    // MARK: 顶栏：录音中、设置

    private var topBar: some View {
        HStack {
            if phone.recording {
                Label("录音中", systemImage: "record.circle")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(.red)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
                    .background(Capsule().fill(Color.red.opacity(0.12)))
                    .accessibilityLabel("服务端在录音")
                    .accessibilityIdentifier("rec")
            }
            Spacer()
            if !phone.inCall {
                Button { settings = true } label: {
                    Image(systemName: "gearshape").font(.title3).frame(width: 44, height: 44)
                }
                .accessibilityLabel("设置")
                .accessibilityIdentifier("settings")
            }
        }
        .frame(minHeight: 44)
    }

    // MARK: 名字、状态、时长

    private var header: some View {
        VStack(spacing: 8) {
            Text("walkie").font(.largeTitle.weight(.semibold))
            TimelineView(.periodic(from: .now, by: 1)) { ctx in
                statusLine(ctx.date)
            }
            if let detail {
                Text(detail).font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.center)
            }
        }
        .padding(.top, 24)
    }

    private func statusLine(_ now: Date) -> some View {
        let s = phone.status
        let time = duration(now)
        return HStack(spacing: 6) {
            Image(systemName: s.symbol)
                .foregroundStyle(s.tint)
                .symbolEffect(.pulse, isActive: s == .thinking || s == .connecting || s == .reconnecting)
                .accessibilityHidden(true)
            Text(phone.phase == .idle && phone.failure != nil ? phone.failure!.title : s.title)
                .accessibilityIdentifier("status")
            if let time {
                Text("·").accessibilityHidden(true)
                Text(time).monospacedDigit().accessibilityIdentifier("duration")
                    .accessibilityLabel("时长 \(time)")
            }
        }
        .font(.title3)
        .foregroundStyle(.secondary)
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.updatesFrequently)
    }

    /// 状态下面的一行小字：没通时怎么打，出错的原因，降级的说明。
    private var detail: String? {
        if phone.phase == .idle {
            return phone.failure?.sub ?? "点下面的按钮，打给电脑上的 walkie"
        }
        return phone.note.isEmpty ? nil : phone.note
    }

    private func duration(_ now: Date) -> String? {
        guard let start = phone.startedAt else { return nil }
        let end = phone.phase == .ended ? phone.endedAt ?? now : now
        let s = max(0, Int(end.timeIntervalSince(start)))
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60) : String(format: "%02d:%02d", s / 60, s % 60)
    }

    // MARK: 任务：没结束的在前，最多列 maxTasks 个

    private var tasks: some View {
        let sorted = phone.tasks.filter(\.isOpen) + phone.tasks.filter { !$0.isOpen }
        let shown = Array(sorted.prefix(Self.maxTasks))
        return VStack(alignment: .leading, spacing: 0) {
            Text("任务").font(.footnote.weight(.semibold)).foregroundStyle(.secondary)
                .padding(.bottom, 4)
                .accessibilityAddTraits(.isHeader)
            ForEach(shown) { t in
                HStack(spacing: 10) {
                    Image(systemName: t.symbol).foregroundStyle(t.tint).accessibilityHidden(true)
                    Text(t.title).lineLimit(1)
                    Spacer(minLength: 8)
                    Text(t.stateTitle).foregroundStyle(.secondary)
                }
                .font(.subheadline)
                .padding(.vertical, 8)
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("task")
                if t.id != shown.last?.id { Divider() }
            }
            if sorted.count > shown.count {
                Text("还有 \(sorted.count - shown.count) 个").font(.footnote).foregroundStyle(.secondary).padding(.top, 4)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 16, style: .continuous).fill(Color(.secondarySystemBackground)))
    }

    // MARK: 按键

    @ViewBuilder
    private var controls: some View {
        if phone.inCall {
            VStack(spacing: 32) {
                HStack(alignment: .top, spacing: 0) {
                    RoundButton(title: "静音", symbol: phone.muted ? "mic.slash.fill" : "mic.slash", on: phone.muted) {
                        phone.toggleMute()
                    }
                    .accessibilityIdentifier("mute")
                    RoundButton(title: "扬声器", symbol: "speaker.wave.2.fill", on: phone.speaker) {
                        phone.toggleSpeaker()
                    }
                    .accessibilityIdentifier("speaker")
                    RoundButton(title: "转写", symbol: "text.bubble", on: false) { transcript = true }
                        .accessibilityIdentifier("transcript")
                        .accessibilityHint("显示最近 3 句")
                }
                CallButton(title: "挂断", symbol: "phone.down.fill", color: .red) { phone.hangup() }
                    .accessibilityIdentifier("hangup")
            }
            .dynamicTypeSize(...DynamicTypeSize.accessibility2)
        } else {
            CallButton(title: phone.phase == .ended ? "再打一次" : "呼叫", symbol: "phone.fill", color: .green) {
                Task { await phone.start() }
            }
            .accessibilityIdentifier("answer")
            .dynamicTypeSize(...DynamicTypeSize.accessibility2)
        }
    }
}

/// 通话中界面上的圆形按键：图标在圆里，字在下面；开着的是反色（和系统"电话"一样）。
private struct RoundButton: View {
    let title: String
    let symbol: String
    let on: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: symbol)
                    .font(.title2)
                    .frame(width: 72, height: 72)
                    .background(Circle().fill(on ? Color(.label) : Color(.tertiarySystemFill)))
                    .foregroundStyle(on ? Color(.systemBackground) : Color(.label))
                Text(title).font(.footnote).foregroundStyle(.primary).lineLimit(1).minimumScaleFactor(0.7)
            }
            .frame(maxWidth: .infinity)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(title)
        .accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// 绿色的呼叫键、红色的挂断键：点一下就生效。
private struct CallButton: View {
    let title: String
    let symbol: String
    let color: Color
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: symbol)
                    .font(.title)
                    .foregroundStyle(.white)
                    .frame(width: 76, height: 76)
                    .background(Circle().fill(color))
                Text(title).font(.footnote).foregroundStyle(.primary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(title)
    }
}
