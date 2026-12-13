// widget 扩展：只有通话的 Live Activity（锁屏、灵动岛的紧凑 / 最小 / 展开三种）。内容由 App 本地更新，见 Walkie/Call/LiveCall.swift。
import ActivityKit
import SwiftUI
import WidgetKit

@main
struct WalkieWidgets: WidgetBundle {
    var body: some Widget {
        CallLiveActivity()
    }
}

struct CallLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: CallActivityAttributes.self) { context in
            LockScreenView(state: context.state)
        } dynamicIsland: { context in
            let state = context.state
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    StatusLabel(status: state.status).font(.headline).padding(.leading, 4)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Duration(start: state.startedAt).font(.headline).padding(.trailing, 4)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    TaskRows(tasks: state.tasks).padding(.horizontal, 4)
                }
            } compactLeading: {
                StatusIcon(status: state.status)
            } compactTrailing: {
                Duration(start: state.startedAt).frame(maxWidth: 48)
            } minimal: {
                StatusIcon(status: state.status)
            }
            .keylineTint(state.status.tint)
        }
    }
}

private struct LockScreenView: View {
    let state: CallActivityAttributes.ContentState

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("walkie", systemImage: "phone.fill").font(.headline)
                Spacer()
                StatusLabel(status: state.status).font(.subheadline.weight(.semibold))
                Duration(start: state.startedAt).font(.subheadline).foregroundStyle(.secondary)
            }
            TaskRows(tasks: state.tasks)
        }
        .padding(16)
    }
}

private struct StatusIcon: View {
    let status: CallStatus

    var body: some View {
        Image(systemName: status.symbol)
            .foregroundStyle(status.tint)
            .accessibilityLabel(status.title)
    }
}

private struct StatusLabel: View {
    let status: CallStatus

    var body: some View {
        Label(status.title, systemImage: status.symbol).foregroundStyle(status.tint)
    }
}

/// 通话时长：系统按开始时刻自己走表。
private struct Duration: View {
    let start: Date?

    var body: some View {
        if let start {
            Text(timerInterval: start...Date.distantFuture, countsDown: false)
                .monospacedDigit()
                .multilineTextAlignment(.trailing)
        }
    }
}

private struct TaskRows: View {
    let tasks: [TaskItem]

    var body: some View {
        if tasks.isEmpty {
            Text("还没有任务").font(.footnote).foregroundStyle(.secondary)
        } else {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(tasks) { t in
                    HStack(spacing: 6) {
                        Image(systemName: t.symbol).foregroundStyle(t.tint).accessibilityHidden(true)
                        Text(t.title).lineLimit(1)
                        Spacer(minLength: 6)
                        Text(t.stateTitle).foregroundStyle(.secondary)
                    }
                    .font(.footnote)
                    .accessibilityElement(children: .combine)
                }
            }
        }
    }
}
