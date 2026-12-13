// 播放用的 jitter buffer，照通话页的 web/audio-output-processor.js（vendored 自 kyutai-labs/unmute，MIT）一行行移过来，
// 包括页面那两处本地修改：先攒够 80ms 再多等 partial（起步 10ms）才开始放；真欠载（播到一半没数据）把 partial
// 加 5ms、最多 80ms，再重新攒；一轮末尾的静音不加大 partial，但下一轮照样先攒够再放。缓冲超过上限就丢最旧的。
// 服务端最多比播放进度领先 0.5s 发（send-ahead），余量就攒在这里。
//
// 纯值类型，不碰音频线程和锁：AudioIO 在锁里调它。

struct JitterBuffer {
    let sampleRate: Double
    private(set) var started = false
    private(set) var partialBufferSamples: Int
    private(set) var currentSamples = 0

    private let initialBufferSamples: Int
    private let partialBufferIncrement: Int
    private let maxPartialWithIncrements: Int
    private let maxBufferSamplesIncrement: Int
    private let maxMaxBufferWithIncrements: Int
    private var maxBufferSamples: Int
    private var frames: [[Float]] = []
    private var offsetInFirstBuffer = 0
    private var firstOut = false
    private var remainingPartialBufferSamples = 0

    init(sampleRate: Double) {
        self.sampleRate = sampleRate
        func ms(_ n: Double) -> Int { Int((n * sampleRate / 1000).rounded()) }
        initialBufferSamples = ms(80)
        partialBufferSamples = ms(10)
        maxBufferSamples = ms(30_000)
        partialBufferIncrement = ms(5)
        maxPartialWithIncrements = ms(80)
        maxBufferSamplesIncrement = ms(5)
        maxMaxBufferWithIncrements = ms(80)
    }

    /// 打断：清空缓冲，参数回到起点。
    mutating func reset() {
        self = JitterBuffer(sampleRate: sampleRate)
    }

    mutating func push(_ frame: [Float]) {
        guard !frame.isEmpty else { return }
        frames.append(frame)
        currentSamples += frame.count
        if currentSamples >= initialBufferSamples && !started { start() }
        if currentSamples >= maxBufferSamples + partialBufferSamples + initialBufferSamples {
            let target = initialBufferSamples + partialBufferSamples
            while currentSamples > target {
                let n = min(frames[0].count - offsetInFirstBuffer, currentSamples - target)
                offsetInFirstBuffer += n
                currentSamples -= n
                if offsetInFirstBuffer == frames[0].count {
                    frames.removeFirst()
                    offsetInFirstBuffer = 0
                }
            }
            // 上游就是这样：丢过一次以后上限收到 80ms
            maxBufferSamples = min(maxMaxBufferWithIncrements, maxBufferSamples + maxBufferSamplesIncrement)
        }
    }

    private mutating func start() {
        started = true
        remainingPartialBufferSamples = partialBufferSamples
        firstOut = true
    }

    private var canPlay: Bool { started && !frames.isEmpty && remainingPartialBufferSamples <= 0 }

    /// 填满 output（一个渲染周期）；没得放就填 0。
    mutating func render(into output: UnsafeMutableBufferPointer<Float>) {
        output.update(repeating: 0)
        guard canPlay else {
            remainingPartialBufferSamples -= output.count
            return
        }
        var outIdx = 0
        while outIdx < output.count, !frames.isEmpty {
            let n = min(frames[0].count - offsetInFirstBuffer, output.count - outIdx)
            frames[0].withUnsafeBufferPointer { src in
                for i in 0..<n { output[outIdx + i] = src[offsetInFirstBuffer + i] }
            }
            offsetInFirstBuffer += n
            currentSamples -= n
            outIdx += n
            if offsetInFirstBuffer == frames[0].count {
                offsetInFirstBuffer = 0
                frames.removeFirst()
            }
        }
        let anyAudio = output.contains { $0 > 1e-4 || $0 < -1e-4 }
        if firstOut {
            firstOut = false
            for i in 0..<outIdx { output[i] *= Float(i) / Float(outIdx) }
        }
        if outIdx < output.count {
            // 一轮末尾会补一段 0：只有真有声音时欠载才说明网络落后了，才加大 partial；但每次欠载都重新攒
            if anyAudio {
                partialBufferSamples = min(partialBufferSamples + partialBufferIncrement, maxPartialWithIncrements)
            }
            started = false
            for i in 0..<outIdx { output[i] *= Float(outIdx - i) / Float(outIdx) }
        }
    }
}
