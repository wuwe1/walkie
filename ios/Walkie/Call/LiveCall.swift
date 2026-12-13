// 通话的 Live Activity：锁屏和灵动岛上显示状态、时长、任务。接通前开，挂断时结束；中间由 Phone 每 0.1 秒交来
// 当前的内容，变了才更新，两次更新至少隔 minGapS（在听 / 在说一句话里来回切，不能每次都推）。
import ActivityKit
import Foundation
import os

@MainActor
final class LiveCall {
    typealias State = CallActivityAttributes.ContentState
    nonisolated static let minGapS = 1.0

    private let log = Logger(subsystem: "walkie", category: "activity")
    private var activity: Activity<CallActivityAttributes>?
    private var pushed: State?
    private var pushedAt = Date.distantPast

    init() {
        // 上次 App 被杀时没来得及结束的
        for a in Activity<CallActivityAttributes>.activities {
            Task { await a.end(nil, dismissalPolicy: .immediate) }
        }
    }

    /// 要在前台调（用户刚点了呼叫）：系统只让前台的 App 开新的 Live Activity。
    func start(_ state: State, now: Date = Date()) {
        guard activity == nil else { return }
        guard ActivityAuthorizationInfo().areActivitiesEnabled else {
            log.info("Live Activity 被关了，不开")
            return
        }
        do {
            activity = try Activity.request(attributes: CallActivityAttributes(), content: .init(state: state, staleDate: nil))
            pushed = state
            pushedAt = now
        } catch {
            log.error("开不了 Live Activity：\(error.localizedDescription, privacy: .public)")
        }
    }

    func update(_ state: State, now: Date = Date()) {
        guard let activity, Self.shouldPush(state, last: pushed, lastAt: pushedAt, now: now) else { return }
        pushed = state
        pushedAt = now
        Task { await activity.update(.init(state: state, staleDate: nil)) }
    }

    func end(_ state: State) {
        guard let activity else { return }
        self.activity = nil
        pushed = nil
        Task { await activity.end(.init(state: state, staleDate: nil), dismissalPolicy: .immediate) }
    }

    /// 变了才推，两次至少隔 minGapS。Phone 每 0.1 秒都会交来最新的，所以被压下的变化稍后一定会推出去。
    nonisolated static func shouldPush(_ state: State, last: State?, lastAt: Date, now: Date) -> Bool {
        state != last && now.timeIntervalSince(lastAt) >= minGapS
    }
}
