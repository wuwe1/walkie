// 通话状态从信号算出来的规矩，和任务状态的显示。
import Foundation
import Testing
@testable import Walkie

struct CallStatusTests {
    @Test func 用户开口优先_其次是walkie在说() {
        #expect(Phone.status(phase: .live, sound: .listening, muted: false, thinking: true) == .listening)
        #expect(Phone.status(phase: .live, sound: .speaking, muted: true, thinking: true) == .speaking)
    }

    @Test func 没人出声时_静音_在想_在听() {
        #expect(Phone.status(phase: .live, sound: .idle, muted: true, thinking: true) == .muted)
        #expect(Phone.status(phase: .live, sound: .idle, muted: false, thinking: true) == .thinking)
        #expect(Phone.status(phase: .live, sound: .idle, muted: false, thinking: false) == .listening)
    }

    @Test func 没通着的阶段() {
        #expect(Phone.status(phase: .dialing, sound: .listening, muted: false, thinking: false) == .connecting)
        #expect(Phone.status(phase: .reconnecting, sound: .idle, muted: false, thinking: false) == .reconnecting)
        #expect(Phone.status(phase: .ended, sound: .idle, muted: false, thinking: false) == .ended)
        #expect(Phone.status(phase: .idle, sound: .idle, muted: false, thinking: false) == .idle)
    }

    @Test func 任务状态_认识的翻成中文_不认识的原样() {
        #expect(TaskItem(id: "t-1", title: "x", state: "input-required").stateTitle == "等你回答")
        #expect(TaskItem(id: "t-1", title: "x", state: "working").isOpen)
        #expect(!TaskItem(id: "t-1", title: "x", state: "completed").isOpen)
        #expect(TaskItem(id: "t-1", title: "x", state: "rejected").stateTitle == "rejected")
    }
}

struct CallKitRegionTests {
    @Test func 地区是中国大陆就不用CallKit_别的地区照常() {
        #expect(!SystemCall.allowed(in: .chinaMainland))
        #expect(SystemCall.allowed(in: .unitedStates))
        #expect(SystemCall.allowed(in: Locale.Region("HK")))
        #expect(SystemCall.allowed(in: nil))
    }
}

struct LiveCallTests {
    private let t0 = Date(timeIntervalSinceReferenceDate: 0)
    private func state(_ s: CallStatus, _ tasks: [TaskItem] = []) -> LiveCall.State {
        .init(status: s, startedAt: t0, allTasks: tasks)
    }

    @Test func 变了才推_两次至少隔一秒() {
        #expect(!LiveCall.shouldPush(state(.listening), last: state(.listening), lastAt: t0, now: t0 + 5))
        #expect(!LiveCall.shouldPush(state(.speaking), last: state(.listening), lastAt: t0, now: t0 + 0.5))
        #expect(LiveCall.shouldPush(state(.speaking), last: state(.listening), lastAt: t0, now: t0 + 1))
        #expect(LiveCall.shouldPush(state(.listening, [TaskItem(id: "t-1", title: "x", state: "working")]),
                                    last: state(.listening), lastAt: t0, now: t0 + 2))
    }

    @Test func 任务没结束的在前_最多三个() {
        let tasks = ["completed", "working", "failed", "input-required", "working"].enumerated().map {
            TaskItem(id: "t-\($0.offset + 1)", title: "任务", state: $0.element)
        }
        #expect(state(.listening, tasks).tasks.map(\.id) == ["t-2", "t-4", "t-5"])
        #expect(TaskItem.ordered(tasks).map(\.id) == ["t-2", "t-4", "t-5", "t-3", "t-1"])
    }
}
