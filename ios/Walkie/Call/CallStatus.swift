// 通话状态和任务状态怎么显示：字、SF Symbol、颜色。通话界面和 Live Activity 用同一份。
import SwiftUI

/// 一通电话现在在干什么，由 Phone.status 从真实的信号算出来。
enum CallStatus: String, Codable, Hashable, Sendable {
    case idle, connecting, listening, thinking, speaking, muted, reconnecting, ended

    var title: String {
        switch self {
        case .idle: "未接通"
        case .connecting: "连接中"
        case .listening: "在听"
        case .thinking: "在想"
        case .speaking: "在说"
        case .muted: "已静音"
        case .reconnecting: "重新连接中"
        case .ended: "通话结束"
        }
    }

    var symbol: String {
        switch self {
        case .idle: "phone"
        case .connecting, .reconnecting: "antenna.radiowaves.left.and.right"
        case .listening: "ear"
        case .thinking: "ellipsis"
        case .speaking: "waveform"
        case .muted: "mic.slash.fill"
        case .ended: "phone.down"
        }
    }

    var tint: Color {
        switch self {
        case .listening, .speaking: .green
        case .thinking: .blue
        case .muted, .reconnecting: .orange
        case .idle, .connecting, .ended: .secondary
        }
    }
}

extension TaskItem {
    /// 服务端发的是 A2A 的小写状态名；不认识的原样显示。
    var stateTitle: String {
        switch state {
        case "working": "进行中"
        case "input-required": "等你回答"
        case "completed": "完成"
        case "failed": "失败"
        case "canceled": "已取消"
        default: state
        }
    }

    var symbol: String {
        switch state {
        case "working": "circle.dotted"
        case "input-required": "questionmark.circle.fill"
        case "completed": "checkmark.circle.fill"
        case "failed": "xmark.octagon.fill"
        case "canceled": "minus.circle"
        default: "circle"
        }
    }

    var tint: Color {
        switch state {
        case "working": .blue
        case "input-required": .orange
        case "completed": .green
        case "failed": .red
        default: .secondary
        }
    }

    var isOpen: Bool { state == "working" || state == "input-required" }
}
