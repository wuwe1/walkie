// 控制消息：MessageFrame 里的一个 JSON 对象，和通话页发的、收的一样（约定在 protocol/control.json）。
import Foundation

/// App → 服务端。
enum Outgoing {
    case ping(Int64) // 毫秒时间戳，服务端原样回 pong
    case gate(muted: Bool)
    case hangup // 不然服务端当成断线，要等宽限期过了才告诉 agent 挂断了

    var json: Data {
        let obj: [String: Any] = switch self {
        case let .ping(ms): ["ping": ms]
        case let .gate(muted): ["gate": muted ? "muted" : "open"]
        case .hangup: ["hangup": true]
        }
        // 和页面的 JSON.stringify 一样紧凑；只有一个键，不用管顺序
        return try! JSONSerialization.data(withJSONObject: obj, options: [.withoutEscapingSlashes])
    }

    var frame: Data { Protobuf.encodeMessage(json: json) }
}

/// 任务列表里的一项。state 是 A2A 的小写状态名（working、input-required、completed、failed、canceled），不认识的原样留着。
struct TaskItem: Equatable, Hashable, Codable, Identifiable {
    var id: String
    var title: String
    var state: String
}

/// 服务端 → App：心跳的回音、在录音、听完的一轮、要念的一句、当前的任务列表。一条消息里可能有几个键，都认。
struct Incoming: Equatable {
    var pong: Int64?
    var recording = false
    var heard: String?
    var say: String?
    var tasks: [TaskItem]? // 每次整个发；类型不对的项跳过

    init(pong: Int64? = nil, recording: Bool = false, heard: String? = nil, say: String? = nil, tasks: [TaskItem]? = nil) {
        self.pong = pong
        self.recording = recording
        self.heard = heard
        self.say = say
        self.tasks = tasks
    }

    /// 不是 JSON 对象就是 nil。
    init?(json: Data) {
        guard let obj = (try? JSONSerialization.jsonObject(with: json)) as? [String: Any] else { return nil }
        if let n = obj["pong"] as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() { pong = n.int64Value }
        recording = (obj["recording"] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && $0.boolValue } ?? false
        heard = obj["heard"] as? String
        say = obj["say"] as? String
        tasks = (obj["tasks"] as? [Any]).map { list in
            list.compactMap { item in
                guard let t = item as? [String: Any], let id = t["id"] as? String, let title = t["title"] as? String,
                      let state = t["state"] as? String else { return nil }
                return TaskItem(id: id, title: title, state: state)
            }
        }
    }
}
