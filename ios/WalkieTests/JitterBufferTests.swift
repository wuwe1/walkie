// jitter buffer 和通话页的一样（web/tests/player.test.mjs 钉的那几条）：真欠载要加大缓冲并重新攒；
// 一轮末尾的静音不加大缓冲，但下一轮照样先攒够再放。
import Testing
@testable import Walkie

private let rate = 24000.0
private let quantum = 128

private func ms(_ n: Double) -> Int { Int((n * rate / 1000).rounded()) }

private func push(_ b: inout JitterBuffer, _ samples: Int, _ value: Float) {
    b.push([Float](repeating: value, count: samples))
}

private func pull(_ b: inout JitterBuffer, _ count: Int = quantum) -> [Float] {
    var out = [Float](repeating: 9, count: count) // 渲染前缓冲里是什么都有可能
    out.withUnsafeMutableBufferPointer { b.render(into: $0) }
    return out
}

private func loud(_ out: [Float]) -> Bool { out.contains { abs($0) > 1e-4 } }

struct JitterBufferTests {
    @Test func 攒够80ms再加10ms才开始放() {
        var b = JitterBuffer(sampleRate: rate)
        push(&b, ms(60), 0.5)
        #expect(!loud(pull(&b)))
        push(&b, ms(40), 0.5)
        #expect(b.started)
        var quanta = 0
        while !loud(pull(&b)) { quanta += 1 }
        #expect(quanta == Int((Double(ms(10)) / Double(quantum)).rounded(.up))) // 先等 partial buffer（10ms）
    }

    @Test func 播到一半没数据_加大缓冲_重新攒() {
        var b = JitterBuffer(sampleRate: rate)
        let partial = b.partialBufferSamples
        push(&b, ms(100), 0.5)
        while b.currentSamples > 0 { _ = pull(&b) }
        #expect(!b.started)
        #expect(b.partialBufferSamples == partial + ms(5))
    }

    @Test func 一轮末尾是静音_不加大缓冲_但下一轮也要重新攒() {
        var b = JitterBuffer(sampleRate: rate)
        let partial = b.partialBufferSamples
        push(&b, ms(100), 0)
        while b.currentSamples > 0 { _ = pull(&b) }
        #expect(!b.started)
        #expect(b.partialBufferSamples == partial)
    }

    @Test func 加大缓冲最多到80ms() {
        var b = JitterBuffer(sampleRate: rate)
        for _ in 0..<40 {
            push(&b, ms(100), 0.5)
            while b.currentSamples > 0 { _ = pull(&b) }
        }
        #expect(b.partialBufferSamples == ms(80))
    }

    @Test func 打断_reset清空缓冲() {
        var b = JitterBuffer(sampleRate: rate)
        push(&b, ms(200), 0.5)
        b.reset()
        #expect(b.currentSamples == 0)
        #expect(!loud(pull(&b)))
    }

    @Test func 没得放时输出是静音_不是缓冲里原来的东西() {
        var b = JitterBuffer(sampleRate: rate)
        #expect(pull(&b).allSatisfy { $0 == 0 })
    }

    @Test func 渲染周期和帧长不对齐也一个采样不丢() {
        var b = JitterBuffer(sampleRate: rate)
        let input = (0..<9600).map { Float($0 + 1) / 100_000 } // 10 帧 40ms，值各不相同
        for f in stride(from: 0, to: input.count, by: 960) { b.push(Array(input[f..<f + 960])) }
        var got: [Float] = []
        while b.currentSamples > 0 {
            let q = pull(&b, 333)
            if got.isEmpty && q.allSatisfy({ $0 == 0 }) { continue } // 还在攒 partial
            got += q
        }
        // 第一个周期淡入、最后一个周期淡出，中间的必须原样、按顺序
        #expect(Array(got[333..<9000]) == Array(input[333..<9000]))
    }
}
