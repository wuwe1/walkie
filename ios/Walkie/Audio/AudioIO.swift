// 声音的两头，格式和通话页一样：
// - 上行：AVAudioEngine 收麦克风，开 voice processing（系统的回声消除、降噪、AGC），转成 16kHz 单声道 PCM16，
//   每 20ms（320 个采样）一块交给 onChunk；
// - 下行：24kHz 的 PCM16 进 jitter buffer，AVAudioSourceNode 每个渲染周期从里面拉。
// 音频会话是 .playAndRecord + .voiceChat；CallKit 在的时候由系统激活（SystemCall 在 didActivate 里叫 start），
// 不在的时候自己激活。引擎被系统停了（路由变了、被打断又恢复）就再起，媒体服务重置了就整个重建。
import AVFAudio
import os

final class AudioIO: @unchecked Sendable {
    static let inRate = 16000.0 // ASR 要 16kHz
    static let outRate = 24000.0 // Qwen3-TTS 出 24kHz
    static let chunk = 320 // 20ms

    private let log = Logger(subsystem: "walkie", category: "audio")
    private let onChunk: @Sendable ([Int16]) -> Void
    private let jitter = OSAllocatedUnfairLock(initialState: JitterBuffer(sampleRate: AudioIO.outRate))
    private let peaks = OSAllocatedUnfairLock(initialState: (mic: Float(0), out: Float(0)))
    // 下面这些只在主线程碰
    private var engine: AVAudioEngine?
    private var wanted = false
    private var observers: [NSObjectProtocol] = []
    private var engineObserver: NSObjectProtocol?

    /// onChunk 在音频线程上调。
    init(onChunk: @escaping @Sendable ([Int16]) -> Void) {
        self.onChunk = onChunk
        let center = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        observers = [
            center.addObserver(forName: AVAudioSession.interruptionNotification, object: session, queue: .main) { [weak self] note in
                let type = (note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt).flatMap(AVAudioSession.InterruptionType.init)
                MainActor.assumeIsolated { self?.interrupted(ended: type == .ended) }
            },
            center.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: session, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.restart(reason: "媒体服务重置了", rebuild: true) }
            },
        ]
    }

    deinit { observers.forEach(NotificationCenter.default.removeObserver) }

    // MARK: 会话

    /// 定类别和模式，不激活。CallKit 建议在 CXStartCallAction 里做这一步，激活交给系统。
    @MainActor static func configureSession() throws {
        let s = AVAudioSession.sharedInstance()
        // 不用 .defaultToSpeaker：有了它就切不回听筒。外放由 setSpeaker 定（Phone 默认外放，和网页一样）
        try s.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
        try? s.setPreferredIOBufferDuration(0.02)
    }

    @MainActor static func activateSession() throws {
        try configureSession()
        try AVAudioSession.sharedInstance().setActive(true)
    }

    /// 外放还是听筒。接着耳机、蓝牙时关外放就回到它们。
    @MainActor static func setSpeaker(_ on: Bool) throws {
        try AVAudioSession.sharedInstance().overrideOutputAudioPort(on ? .speaker : .none)
    }

    @MainActor static var speakerOn: Bool {
        AVAudioSession.sharedInstance().currentRoute.outputs.contains { $0.portType == .builtInSpeaker }
    }

    @MainActor static func deactivateSession() {
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    // MARK: 引擎

    /// 会话激活以后调。已经在跑就不动。
    @MainActor func start() throws {
        wanted = true
        if engine == nil { engine = try build() }
        try resume()
    }

    @MainActor func stop() {
        wanted = false
        teardown()
        jitter.withLock { $0.reset() }
    }

    @MainActor private func teardown() {
        guard let engine else { return }
        engineObserver.map(NotificationCenter.default.removeObserver)
        engineObserver = nil
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        self.engine = nil
    }

    /// 引擎停了就按麦克风现在的格式重装 tap 再起。开着 voice processing 时系统会随手发配置变更通知，引擎还在跑就不理。
    @MainActor private func resume() throws {
        guard let engine, !engine.isRunning else { return }
        engine.inputNode.removeTap(onBus: 0)
        try installCapture(engine.inputNode)
        engine.prepare()
        try engine.start()
        log.info("音频引擎起来了：in \(engine.inputNode.outputFormat(forBus: 0).description, privacy: .public)")
    }

    @MainActor private func restart(reason: String, rebuild: Bool = false) {
        guard wanted else { return }
        if rebuild { teardown() } else if engine?.isRunning == true { return }
        log.info("\(reason, privacy: .public)，重启音频引擎")
        do { try start() } catch { log.error("重启音频引擎失败：\(error, privacy: .public)") }
    }

    @MainActor private func interrupted(ended: Bool) {
        // 开始时系统已经停了引擎；结束了就再起（CallKit 在的时候系统还会再 didActivate 一次，已经在跑就跳过）
        if ended { restart(reason: "打断结束了") }
    }

    @MainActor private func build() throws -> AVAudioEngine {
        let engine = AVAudioEngine()
        do {
            try engine.inputNode.setVoiceProcessingEnabled(true)
        } catch {
            log.error("开不了 voice processing（没有系统回声消除）：\(error, privacy: .public)")
        }
        let downFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Self.outRate, channels: 1, interleaved: false)!
        let source = AVAudioSourceNode(format: downFormat, renderBlock: Self.renderBlock(jitter: jitter, peaks: peaks))
        engine.attach(source)
        engine.connect(source, to: engine.mainMixerNode, format: downFormat)
        engineObserver = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.restart(reason: "音频路由或格式变了") }
        }
        return engine
    }

    @MainActor private func installCapture(_ input: AVAudioInputNode) throws {
        let inFormat = input.outputFormat(forBus: 0)
        guard inFormat.sampleRate > 0, inFormat.channelCount > 0,
              let upFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Self.inRate, channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: inFormat, to: upFormat)
        else { throw AudioError.noInput }

        let chunker = Chunker(onChunk: onChunk, peaks: peaks)
        input.installTap(onBus: 0, bufferSize: 1024, format: inFormat, block: Self.tapBlock(converter: converter, chunker: chunker))

    }

    // 下面两个块在音频线程上跑。放在 nonisolated 的函数里建：在 @MainActor 方法里写的闭包会继承主线程隔离，
    // Swift 6 在音频线程上调它时会断言崩溃。

    private nonisolated static func renderBlock(jitter: OSAllocatedUnfairLock<JitterBuffer>, peaks: OSAllocatedUnfairLock<(mic: Float, out: Float)>) -> AVAudioSourceNodeRenderBlock {
        { _, _, frameCount, list in
            let buffers = UnsafeMutableAudioBufferListPointer(list)
            guard let data = buffers[0].mData?.assumingMemoryBound(to: Float.self) else { return noErr }
            let out = UnsafeMutableBufferPointer(start: data, count: Int(frameCount))
            jitter.withLockUnchecked { $0.render(into: out) }
            let level = rms(UnsafeBufferPointer(out))
            peaks.withLock { $0.out = max($0.out, level) }
            return noErr
        }
    }

    private nonisolated static func tapBlock(converter: AVAudioConverter, chunker: Chunker) -> AVAudioNodeTapBlock {
        let upFormat = converter.outputFormat
        let ratio = upFormat.sampleRate / converter.inputFormat.sampleRate
        return { buffer, _ in
            let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 64
            guard let out = AVAudioPCMBuffer(pcmFormat: upFormat, frameCapacity: capacity) else { return }
            // 输入块是同步调的，只在这一次 convert 里用
            nonisolated(unsafe) var fed = false
            nonisolated(unsafe) let input = buffer
            var error: NSError?
            converter.convert(to: out, error: &error) { _, status in
                if fed {
                    status.pointee = .noDataNow
                    return nil
                }
                fed = true
                status.pointee = .haveData
                return input
            }
            guard error == nil, let samples = out.int16ChannelData?[0] else { return }
            chunker.add(UnsafeBufferPointer(start: samples, count: Int(out.frameLength)))
        }
    }

    // MARK: 下行（网络线程上调）

    func play(_ pcm: [Int16]) {
        let frame = pcm.map { Float($0) / 32768 }
        jitter.withLock { $0.push(frame) }
    }

    /// 服务端说被打断了：扔掉还没放的。
    func interrupt() {
        jitter.withLock { $0.reset() }
    }

    /// 上次取到现在，麦克风和播放各自最大的 RMS（满幅是 1）。
    func takePeaks() -> (mic: Float, out: Float) {
        peaks.withLock { p in
            defer { p = (0, 0) }
            return p
        }
    }
}

enum AudioError: LocalizedError {
    case noInput
    var errorDescription: String? { "没有可用的麦克风输入" }
}

private func rms<C: Collection>(_ samples: C) -> Float where C.Element: BinaryFloatingPoint {
    guard !samples.isEmpty else { return 0 }
    var sum: Float = 0
    for s in samples { sum += Float(s) * Float(s) }
    return (sum / Float(samples.count)).squareRoot()
}

/// 把转好的 16kHz 采样凑成 20ms 一块。只在 tap 的线程上用。
private final class Chunker: @unchecked Sendable {
    private let onChunk: @Sendable ([Int16]) -> Void
    private let peaks: OSAllocatedUnfairLock<(mic: Float, out: Float)>
    private var pending: [Int16] = []

    init(onChunk: @escaping @Sendable ([Int16]) -> Void, peaks: OSAllocatedUnfairLock<(mic: Float, out: Float)>) {
        self.onChunk = onChunk
        self.peaks = peaks
        pending.reserveCapacity(AudioIO.chunk * 4)
    }

    func add(_ samples: UnsafeBufferPointer<Int16>) {
        pending.append(contentsOf: samples)
        var start = 0
        while pending.count - start >= AudioIO.chunk {
            let chunk = Array(pending[start..<start + AudioIO.chunk])
            start += AudioIO.chunk
            let level = rms(chunk.lazy.map { Float($0) / 32768 })
            peaks.withLock { $0.mic = max($0.mic, level) }
            onChunk(chunk)
        }
        pending.removeFirst(start)
    }
}
