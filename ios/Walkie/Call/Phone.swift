// 一通电话的状态和规矩，和通话页的 call.js 一样：
// - 指示都来自真实的信号：听 / 说是麦克风、播放的音量（RMS 门限），想是服务端发来 heard 到 walkie 出声，链路是连接和心跳。
//   转写是服务端发来的 heard（听到的）和 say（要念的），只留最近 3 句，只在内存里。任务列表是服务端发来的 tasks，整个替换。
// - 断了就重连，不限次数，退避 min(0.5s·1.6^n, 5s) 加抖动；网络回来、回到前台时立刻重拨。
//   服务端断线后等 15s（宽限期），这期间连上还是同一通电话。
// - 心跳：每 2s 发一个 ping，6s 什么都没收到就当连接死了，换一条重连。
// - 静音：麦克风的帧根本不发出去，同时告诉服务端一声。
// - 挂断：先告诉服务端再关连接，不然服务端要等宽限期过了才算挂断。
// - 扬声器：默认外放（和网页一样），可以切回听筒；接了耳机、蓝牙时跟着系统的路由。
// - Live Activity：锁屏、灵动岛上显示状态、时长、任务，由这里本地更新（LiveCall），挂断就结束。
// 和网页不同的是声音：CallKit 报一通系统电话，锁屏、切走都不断；CallKit 用不了（地区是中国大陆就不试）就只靠后台音频。
import AVFAudio
import Network
import Observation
import os

@MainActor @Observable
final class Phone {
    enum Phase { case idle, dialing, live, reconnecting, ended }
    enum Sound { case idle, listening, speaking }
    struct Line: Identifiable, Equatable {
        let id: Int
        let who: String
        let text: String
    }

    static let pingS = 2.0
    static let deadS = 6.0
    static let dialS = 8.0 // 这么久还没连上就换一条：网络死着的时候，连接可能一直挂着
    static let graceS = 15 // 服务端默认的宽限期（WALKIE_GRACE_S）；App 不知道服务端实际设的是多少
    static let voiceRMS: Float = 0.02 // 指示用的音量门限（满幅是 1），和页面一样是估的起点
    static let playRMS: Float = 0.01
    static let lingerS = 0.4 // 字和字之间的停顿不让指示闪
    static let tickS = 0.1 // 每 0.1 秒看一次谁在出声
    static let logLines = 3
    static let useCallKitKey = "useCallKit"

    // 界面看的
    private(set) var phase = Phase.idle
    private(set) var failure: (title: String, sub: String)?
    private(set) var sound = Sound.idle
    private(set) var muted = false
    private(set) var attempt = 0
    private(set) var startedAt: Date? // 第一次接通的时刻，重连不清零
    private(set) var endedAt: Date?
    private(set) var lostAt: Date? // 这次断线从什么时候开始
    private(set) var rtt: Int? // 最近一次心跳的往返（ms）
    private(set) var thinkingSince: Date? // 服务端听完一句的时刻；walkie 出声就清零
    private(set) var lines: [Line] = []
    private(set) var recording = false // 服务端在录音模式（walkie serve --record），这一通里一直亮着
    private(set) var tasks: [TaskItem] = [] // 服务端最近一次发来的任务列表
    private(set) var speaker = true // 外放
    private(set) var note = "" // 状态下面的小字：降级、出错

    @ObservationIgnored private let log = Logger(subsystem: "walkie", category: "call")
    @ObservationIgnored private let uplink = Uplink()
    @ObservationIgnored private let live = LiveCall()
    @ObservationIgnored private lazy var audio = AudioIO(onChunk: { [uplink] pcm in uplink.send(pcm) })
    @ObservationIgnored private var system: SystemCall?
    @ObservationIgnored private var link: Link?
    @ObservationIgnored private var wanted = false // 用户想通着；断线时按它决定要不要重连
    @ObservationIgnored private var audioOn = false
    @ObservationIgnored private var retry: Task<Void, Never>?
    @ObservationIgnored private var dialing: Task<Void, Never>?
    @ObservationIgnored private var heartbeat: Timer?
    @ObservationIgnored private var ticker: Timer?
    @ObservationIgnored private var heardAt = Date.distantPast
    @ObservationIgnored private var saidAt = Date.distantPast
    @ObservationIgnored private var lineID = 0
    @ObservationIgnored private let path = NWPathMonitor()
    @ObservationIgnored private var routeObserver: NSObjectProtocol?

    init() {
        path.pathUpdateHandler = { [weak self] p in
            guard p.status == .satisfied else { return }
            Task { @MainActor in self?.redialNow() }
        }
        path.start(queue: .main)
        // 插拔耳机、连上蓝牙：扬声器键跟着真实的路由
        routeObserver = NotificationCenter.default.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] note in
            let reason = (note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt).flatMap(AVAudioSession.RouteChangeReason.init)
            guard reason == .newDeviceAvailable || reason == .oldDeviceUnavailable else { return }
            MainActor.assumeIsolated { if self?.audioOn == true { self?.speaker = AudioIO.speakerOn } }
        }
    }

    var inCall: Bool { phase == .dialing || phase == .live || phase == .reconnecting }

    /// 锁屏、灵动岛上的 Live Activity 显示的。
    private var activityState: LiveCall.State { .init(status: status, startedAt: startedAt, allTasks: tasks) }

    /// 界面上显示的状态。
    var status: CallStatus { Self.status(phase: phase, sound: sound, muted: muted, thinking: thinkingSince != nil) }

    /// 用户一开口就会打断 walkie，所以"在听"优先；没人出声、也不在等回话，就是在听。
    nonisolated static func status(phase: Phase, sound: Sound, muted: Bool, thinking: Bool) -> CallStatus {
        switch phase {
        case .idle: .idle
        case .dialing: .connecting
        case .reconnecting: .reconnecting
        case .ended: .ended
        case .live:
            if sound == .listening { .listening }
            else if sound == .speaking { .speaking }
            else if muted { .muted }
            else if thinking { .thinking }
            else { .listening }
        }
    }

    // MARK: 按键

    func start() async {
        guard !wanted else { return }
        let stored = UserDefaults.standard.string(forKey: ServerURL.defaultsKey) ?? ""
        guard let url = ServerURL.webSocket(from: stored) else {
            failure = ("没有服务地址", "点右上角的设置，填电脑上 walkie 的地址")
            phase = .idle
            return
        }
        wanted = true
        muted = false
        uplink.set(muted: false)
        startedAt = nil
        endedAt = nil
        lostAt = nil
        rtt = nil
        thinkingSince = nil
        lines = []
        tasks = []
        speaker = true
        recording = false
        failure = nil
        note = ""
        attempt = 0
        phase = .dialing
        live.start(activityState)
        startTicker()

        // 只有真被拒了才说是权限问题；设音频会话出错按原样报（issue #5）
        if !(await AVAudioApplication.requestRecordPermission()) {
            fail("没有麦克风权限", "在 设置 › walkie 里打开麦克风")
            return
        }
        guard wanted else { return } // 等权限的时候已经挂了
        connect(url)
        await startAudio()
    }

    func hangup() {
        guard wanted else { return }
        wanted = false
        retry?.cancel()
        let last = link
        detach()
        last?.close(after: Outgoing.hangup.frame)
        stopAudio()
        endedAt = Date()
        phase = startedAt != nil ? .ended : .idle
        live.end(activityState)
    }

    func toggleMute() {
        setMuted(!muted)
        system?.setMuted(muted) // 系统通话界面上的静音键跟着变
    }

    func toggleSpeaker() {
        speaker.toggle()
        if audioOn { applySpeaker() }
    }

    private func applySpeaker() {
        do { try AudioIO.setSpeaker(speaker) } catch { log.error("切扬声器失败：\(error.localizedDescription, privacy: .public)") }
    }

    private func setMuted(_ m: Bool) {
        guard m != muted else { return }
        muted = m
        uplink.set(muted: m)
        link.map { send(.gate(muted: m), on: $0) }
    }

    /// 回到前台：不等退避，马上重拨。
    func foreground() {
        redialNow()
    }

    private func fail(_ title: String, _ sub: String) {
        wanted = false
        retry?.cancel()
        detach()?.close()
        stopAudio()
        failure = (title, sub)
        live.end(activityState)
        phase = .idle
    }

    // MARK: 声音

    private var useCallKit: Bool {
        guard SystemCall.allowed() else { return false } // 中国大陆：不试，也不报"不可用"
        let d = UserDefaults.standard
        return d.object(forKey: Self.useCallKitKey) == nil || d.bool(forKey: Self.useCallKitKey) // 没设过就用
    }

    private func startAudio() async {
        guard useCallKit else { return startOwnAudio() }
        let system = system ?? SystemCall(handlers: .init(
            activated: { [weak self] in self?.systemActivated() },
            deactivated: { [weak self] in self?.audio.stop(); self?.audioOn = false },
            ended: { [weak self] in self?.hangup() },
            muted: { [weak self] m in self?.setMuted(m) },
            lost: { [weak self] in self?.systemLost() }
        ))
        self.system = system
        do {
            try await system.start()
            log.info("CallKit 接受了这通电话")
        } catch {
            log.error("CallKit 用不了：\(error.localizedDescription, privacy: .public)")
            note = "系统通话不可用，只用后台音频"
            return startOwnAudio()
        }
        // 系统应该很快 didActivate；3 秒还没有就自己激活，免得没声音
        try? await Task.sleep(for: .seconds(3))
        if wanted && !audioOn {
            log.error("CallKit 3 秒没激活音频会话，自己激活")
            note = "系统没给声音，自己接管"
            startOwnAudio()
        }
    }

    private func systemActivated() {
        guard wanted else { return }
        do {
            try audio.start()
            audioOn = true
            applySpeaker()
        } catch {
            fail("开不了声音", error.localizedDescription)
        }
    }

    private func systemLost() {
        guard wanted else { return }
        log.error("CallKit 重置了，改用后台音频")
        note = "系统通话断了，只用后台音频"
        audioOn = false
        startOwnAudio()
    }

    private func startOwnAudio() {
        guard wanted else { return }
        do {
            try AudioIO.activateSession()
            try audio.start()
            audioOn = true
            applySpeaker()
        } catch {
            fail("开不了声音", error.localizedDescription)
        }
    }

    private func stopAudio() {
        ticker?.invalidate()
        ticker = nil
        audio.stop()
        if let system, system.call != nil {
            system.end() // 系统随后 didDeactivate
        } else {
            AudioIO.deactivateSession()
        }
        audioOn = false
        sound = .idle
    }

    private func startTicker() {
        ticker?.invalidate()
        ticker = Timer.scheduledTimer(withTimeInterval: Self.tickS, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
    }

    // 每 0.1 秒：取这段时间里麦克风和播放的峰值，判断谁在出声
    private func tick() {
        let now = Date()
        let peaks = audio.takePeaks()
        if !muted, peaks.mic > Self.voiceRMS { heardAt = now }
        if peaks.out > Self.playRMS { saidAt = now }
        let next: Sound = now.timeIntervalSince(heardAt) < Self.lingerS ? .listening
            : now.timeIntervalSince(saidAt) < Self.lingerS ? .speaking : .idle
        if next != sound { sound = next } // 没变就不写：界面只在真变了时刷新
        if sound == .speaking, thinkingSince != nil { thinkingSince = nil } // walkie 出声了，不再是"在想"
        live.update(activityState, now: now)
    }

    // MARK: 连接

    private func send(_ msg: Outgoing, on link: Link) {
        link.send(msg.frame)
    }

    private func connect(_ url: URL? = nil) {
        retry?.cancel()
        retry = nil
        guard let url = url ?? ServerURL.webSocket(from: UserDefaults.standard.string(forKey: ServerURL.defaultsKey) ?? "") else { return }
        let link = Link(url: url, audio: audio) { [weak self] link, event in self?.on(link, event) }
        self.link = link
        link.open()
        dialing = Task { [weak self] in
            try? await Task.sleep(for: .seconds(Self.dialS))
            guard !Task.isCancelled, let self, self.link === link, self.phase != .live else { return }
            log.info("\(Self.dialS)s 没连上，换一条")
            drop()
        }
    }

    private func on(_ link: Link, _ event: Link.Event) {
        guard link === self.link else { return } // 旧连接的事件
        switch event {
        case .open:
            dialing?.cancel()
            attempt = 0
            lostAt = nil
            send(.gate(muted: muted), on: link)
            send(.ping(Self.nowMs), on: link) // 马上量一次延迟，不等第一个心跳
            uplink.set(link: link)
            if startedAt == nil {
                startedAt = Date() // 计时从第一次接通算起，重连不清零
                system?.connected()
            }
            phase = .live
            log.info("连上了")
            heartbeat?.invalidate()
            heartbeat = Timer.scheduledTimer(withTimeInterval: Self.pingS, repeats: true) { [weak self, weak link] _ in
                MainActor.assumeIsolated {
                    guard let self, let link, link === self.link else { return }
                    if Date().timeIntervalSince(link.lastHeard) > Self.deadS {
                        self.log.info("\(Self.deadS)s 没收到任何东西，当连接死了")
                        self.drop()
                    } else {
                        self.send(.ping(Self.nowMs), on: link)
                    }
                }
            }
        case let .message(msg):
            if let pong = msg.pong { rtt = max(0, Int(Self.nowMs - pong)) }
            if msg.recording { recording = true }
            if let heard = msg.heard {
                thinkingSince = Date()
                addLine("你", heard)
            }
            if let say = msg.say { addLine("walkie", say) }
            if let tasks = msg.tasks { self.tasks = tasks }
        case .closed:
            drop()
        }
    }

    private func addLine(_ who: String, _ text: String) {
        lineID += 1
        lines = Array((lines + [Line(id: lineID, who: who, text: text)]).suffix(Self.logLines))
    }

    /// 和当前连接断开关系，返回它（由调用方关）。
    @discardableResult
    private func detach() -> Link? {
        let last = link
        link = nil
        uplink.set(link: nil)
        rtt = nil
        heartbeat?.invalidate()
        heartbeat = nil
        dialing?.cancel()
        return last
    }

    /// 扔掉当前连接（关了、死了），想通着就排一次重连。
    private func drop() {
        detach()?.close()
        guard wanted else { return }
        if lostAt == nil { lostAt = Date() }
        attempt += 1
        let delay = min(0.5 * pow(1.6, Double(attempt - 1)), 5) * Double.random(in: 0.8...1.2)
        phase = .reconnecting
        log.info("断了，\(delay, format: .fixed(precision: 1))s 后第 \(self.attempt) 次重连")
        retry = Task { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            self?.connect()
        }
    }

    private func redialNow() {
        guard wanted, link == nil else { return }
        connect()
    }

    private static var nowMs: Int64 { Int64(Date().timeIntervalSince1970 * 1000) }
}

/// 音频线程发麦克风帧要看的两样：当前连接、静音没有。
private final class Uplink: Sendable {
    private let state = OSAllocatedUnfairLock<(link: Link?, muted: Bool)>(initialState: (nil, false))

    func set(link: Link?) { state.withLock { $0.link = link } }
    func set(muted: Bool) { state.withLock { $0.muted = muted } }

    func send(_ pcm: [Int16]) {
        guard let link = state.withLock({ $0.muted ? nil : $0.link }) else { return }
        link.send(Protobuf.encodeAudio(pcm, sampleRate: Int(AudioIO.inRate), numChannels: 1))
    }
}
