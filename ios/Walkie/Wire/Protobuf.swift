// App 和服务端之间的帧：Pipecat 的 ProtobufFrameSerializer（frames.proto），和通话页的 web/protobuf.js 是同一份手写编解码。
// 只用到其中三种帧，不为几个字段引 protobuf 库。字段号照 Pipecat 1.8.1；protocol/protobuf_vectors.json 里有同一份，
// Python 测试拿它对照 pipecat，Node 测试对照页面，WalkieTests 对照这里。
import Foundation

enum Field {
    static let frameAudio = 2 // Frame.audio: AudioRawFrame
    static let frameMessage = 4 // Frame.message: MessageFrame
    static let frameInterruption = 5 // Frame.interruption: InterruptionFrame
    static let audioData = 3 // AudioRawFrame.audio
    static let audioSampleRate = 4 // AudioRawFrame.sample_rate
    static let audioChannels = 5 // AudioRawFrame.num_channels
    static let messageData = 1 // MessageFrame.data（JSON 字符串）
}

/// 服务端发来的一帧。
enum Frame: Equatable {
    case audio(pcm: [Int16], sampleRate: Int, numChannels: Int)
    case interruption
    case message(json: Data?) // MessageFrame.data 的原样字节；没有这个字段是 nil
    case other(field: Int) // 文字、转写这些，App 不用
}

enum ProtobufError: Error, Equatable {
    case truncatedVarint
    case lengthOutOfFrame
    case unknownWireType(Int)
}

enum Protobuf {
    private static let varintWire = 0
    private static let i64Wire = 1
    private static let lenWire = 2
    private static let i32Wire = 5

    // MARK: 编码

    /// 麦克风的一段 PCM16（小端）→ Frame{audio}。
    static func encodeAudio(_ pcm: [Int16], sampleRate: Int, numChannels: Int) -> Data {
        var bytes = Data(capacity: pcm.count * 2)
        for s in pcm {
            let u = UInt16(bitPattern: s.littleEndian)
            bytes.append(UInt8(u & 0xFF))
            bytes.append(UInt8(u >> 8))
        }
        var inner = lenField(Field.audioData, bytes)
        inner += intField(Field.audioSampleRate, UInt64(sampleRate))
        inner += intField(Field.audioChannels, UInt64(numChannels))
        return lenField(Field.frameAudio, inner)
    }

    /// 控制消息的 JSON 字节 → Frame{message}，服务端收到的是 InputTransportMessageFrame。
    static func encodeMessage(json: Data) -> Data {
        lenField(Field.frameMessage, lenField(Field.messageData, json))
    }

    private static func varint(_ n: UInt64) -> Data {
        var n = n
        var out = Data()
        while n >= 0x80 {
            out.append(UInt8(n & 0x7F) | 0x80)
            n >>= 7
        }
        out.append(UInt8(n))
        return out
    }

    private static func tag(_ field: Int, _ wire: Int) -> Data { varint(UInt64(field << 3 | wire)) }
    private static func lenField(_ field: Int, _ bytes: Data) -> Data { tag(field, lenWire) + varint(UInt64(bytes.count)) + bytes }
    private static func intField(_ field: Int, _ n: UInt64) -> Data { tag(field, varintWire) + varint(n) }

    // MARK: 解码

    private enum Value {
        case int(UInt64)
        case bytes(Data)
        case skipped
    }

    /// 逐个字段读出 (字段号, 值)；LEN 给字节，VARINT 给数，I32 / I64 跳过。
    private static func fields(_ b: Data) throws -> [(Int, Value)] {
        var at = b.startIndex
        func readVarint() throws -> UInt64 {
            var n: UInt64 = 0
            var shift: UInt64 = 0
            while true {
                guard at < b.endIndex, shift < 64 else { throw ProtobufError.truncatedVarint }
                let byte = b[at]
                at += 1
                n |= UInt64(byte & 0x7F) << shift
                if byte < 0x80 { return n }
                shift += 7
            }
        }
        var out: [(Int, Value)] = []
        while at < b.endIndex {
            let key = try readVarint()
            let field = Int(key >> 3)
            switch Int(key & 7) {
            case varintWire:
                out.append((field, .int(try readVarint())))
            case lenWire:
                let len = try readVarint()
                guard len <= UInt64(b.endIndex - at) else { throw ProtobufError.lengthOutOfFrame }
                let end = at + Int(len)
                out.append((field, .bytes(b[at..<end])))
                at = end
            case let wire where wire == i64Wire || wire == i32Wire:
                let size = wire == i64Wire ? 8 : 4
                guard size <= b.endIndex - at else { throw ProtobufError.lengthOutOfFrame }
                at += size
                out.append((field, .skipped))
            case let wire:
                throw ProtobufError.unknownWireType(wire)
            }
        }
        return out
    }

    /// 服务端发来的一帧。截断、长度越界的帧报错，不静默给出半帧。
    static func decode(_ data: Data) throws -> Frame {
        for (field, value) in try fields(data) {
            guard case let .bytes(inner) = value else { continue }
            switch field {
            case Field.frameAudio:
                var pcm: [Int16] = []
                var sampleRate = 0
                var numChannels = 1
                for (f, v) in try fields(inner) {
                    switch (f, v) {
                    case let (Field.audioData, .bytes(raw)):
                        // 小端 PCM16；Data 切片不一定按 2 对齐，逐字节拼
                        pcm = stride(from: raw.startIndex, to: raw.endIndex - 1, by: 2).map {
                            Int16(bitPattern: UInt16(raw[$0]) | UInt16(raw[$0 + 1]) << 8)
                        }
                    case let (Field.audioSampleRate, .int(n)): sampleRate = Int(n)
                    case let (Field.audioChannels, .int(n)): numChannels = Int(n)
                    default: break
                    }
                }
                return .audio(pcm: pcm, sampleRate: sampleRate, numChannels: numChannels)
            case Field.frameInterruption:
                return .interruption
            case Field.frameMessage:
                for case let (Field.messageData, .bytes(json)) in try fields(inner) {
                    return .message(json: Data(json))
                }
                return .message(json: nil)
            default:
                return .other(field: field)
            }
        }
        return .other(field: 0)
    }
}
