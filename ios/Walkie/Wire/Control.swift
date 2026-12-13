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

/// 服务端 → App：心跳的回音、在录音、听完的一轮、要念的一句。一条消息里可能有几个键，都认。
struct Incoming: Equatable {
    var pong: Int64?
    var recording = false
    var heard: String?
    var say: String?

    init(pong: Int64? = nil, recording: Bool = false, heard: String? = nil, say: String? = nil) {
        self.pong = pong
        self.recording = recording
        self.heard = heard
        self.say = say
    }

    /// 不是 JSON 对象就是 nil。
    init?(json: Data) {
        guard let obj = (try? JSONSerialization.jsonObject(with: json)) as? [String: Any] else { return nil }
        if let n = obj["pong"] as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() { pong = n.int64Value }
        recording = (obj["recording"] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && $0.boolValue } ?? false
        heard = obj["heard"] as? String
        say = obj["say"] as? String
    }
}
