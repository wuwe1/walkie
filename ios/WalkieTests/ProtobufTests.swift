// 编解码和 protocol/protobuf_vectors.json、控制消息和 protocol/control.json 对得上：
// 同一份约定，服务端由 server/tests 对照（字节对照 Pipecat），通话页由 web/tests 对照。
import Foundation
import Testing
@testable import Walkie

final class Token {}

/// 测试 bundle 里的约定文件（project.yml 从 protocol/ 拷进来）。
private func fixture<T: Decodable>(_ name: String) -> T {
    let url = Bundle(for: Token.self).url(forResource: name, withExtension: "json")!
    return try! JSONDecoder().decode(T.self, from: Data(contentsOf: url))
}

struct Vectors: Decodable {
    struct Audio: Decodable {
        let hex: String
        let pcm: [Int16]
        let sample_rate: Int
        let num_channels: Int
    }

    struct Hex: Decodable { let hex: String }
    struct Upstream: Decodable {
        let audio: Audio
        let message: Hex
    }

    struct Downstream: Decodable {
        let audio: Audio
        let interruption: Hex
        let message: Hex
    }

    let fields: [String: Int]
    let upstream: Upstream
    let downstream: Downstream

    static let shared: Vectors = fixture("protobuf_vectors")
}

struct Control: Decodable {
    struct Reads: Decodable {
        let pong: Int64?
        let recording: Bool?
        let heard: String?
        let say: String?
        let tasks: [TaskItem]?
    }

    struct Down: Decodable {
        let json: String
        let reads: Reads
    }

    let upstream: [String: String]
    let downstream: [Down]

    static let shared: Control = fixture("control")
}

private func bytes(_ hex: String) -> Data {
    var out = Data()
    var i = hex.startIndex
    while i < hex.endIndex {
        let j = hex.index(i, offsetBy: 2)
        out.append(UInt8(hex[i..<j], radix: 16)!)
        i = j
    }
    return out
}

private func hex(_ d: Data) -> String { d.map { String(format: "%02x", $0) }.joined() }

struct ProtobufTests {
    let v = Vectors.shared

    @Test func 字段号和Pipecat的一致() {
        #expect(v.fields == [
            "frameAudio": Field.frameAudio,
            "frameMessage": Field.frameMessage,
            "frameInterruption": Field.frameInterruption,
            "audioData": Field.audioData,
            "audioSampleRate": Field.audioSampleRate,
            "audioChannels": Field.audioChannels,
            "messageData": Field.messageData,
        ])
    }

    @Test func 上行_编出来的字节和约定一致() {
        let a = v.upstream.audio
        #expect(hex(Protobuf.encodeAudio(a.pcm, sampleRate: a.sample_rate, numChannels: a.num_channels)) == a.hex)
        #expect(hex(Outgoing.gate(muted: true).frame) == v.upstream.message.hex)
    }

    @Test func 上行_控制消息和约定一字不差() throws {
        let up = Control.shared.upstream
        let text = { (o: Outgoing) in String(decoding: o.json, as: UTF8.self) }
        let ms = try JSONDecoder().decode([String: Int64].self, from: Data(up["ping"]!.utf8))["ping"]!
        #expect(text(.ping(ms)) == up["ping"])
        #expect(text(.gate(muted: true)) == up["muted"])
        #expect(text(.gate(muted: false)) == up["open"])
        #expect(text(.hangup) == up["hangup"])
    }

    @Test func 下行_音频_跳过id和name() throws {
        let a = v.downstream.audio
        #expect(try Protobuf.decode(bytes(a.hex)) == .audio(pcm: a.pcm, sampleRate: a.sample_rate, numChannels: a.num_channels))
    }

    @Test func 下行_音频字节不按2对齐也能解() throws {
        let raw = bytes(v.downstream.audio.hex)
        let shifted = (Data([0]) + raw).dropFirst() // 切片的起点不是 0
        #expect(try Protobuf.decode(shifted) == .audio(pcm: v.downstream.audio.pcm, sampleRate: 24000, numChannels: 1))
    }

    @Test func 下行_打断和消息() throws {
        #expect(try Protobuf.decode(bytes(v.downstream.interruption.hex)) == .interruption)
        #expect(try Protobuf.decode(bytes("2a00")) == .interruption)
        guard case let .message(json?) = try Protobuf.decode(bytes(v.downstream.message.hex)) else {
            Issue.record("不是消息帧")
            return
        }
        #expect(Incoming(json: json) == Incoming(pong: 1_765_432_100_000))
    }

    @Test func 下行_认不出的帧不报错() throws {
        #expect(try Protobuf.decode(bytes("0a00")) == .other(field: 1)) // Frame.text
    }

    @Test func 截断的帧报错_不静默给出半帧() {
        let raw = bytes(v.downstream.audio.hex)
        #expect(throws: ProtobufError.self) { try Protobuf.decode(raw.prefix(raw.count - 3)) }
        #expect(throws: ProtobufError.self) { try Protobuf.decode(Data([0x12, 0xFF])) }
    }

    @Test func 下行_控制消息认出的和约定一致() {
        for d in Control.shared.downstream {
            let r = d.reads
            let want = Incoming(pong: r.pong, recording: r.recording ?? false, heard: r.heard, say: r.say, tasks: r.tasks)
            #expect(Incoming(json: Data(d.json.utf8)) == want, "\(d.json)")
        }
        #expect(Incoming(json: Data("[]".utf8)) == nil)
    }
}
