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
