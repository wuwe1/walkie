// CallKit：把这通电话报给系统，锁屏、灵动岛、蓝牙耳机、控制中心都当它是一通电话。
// 音频会话由系统在 provider(_:didActivate:) 里激活，这时候才起音频引擎。
// 地区设成中国大陆的机器上 CallKit 用不了（真机实测：请求被拒），Phone 看 allowed 直接不试，只用后台音频。
// 别的原因用不了时 start() 抛错，Phone 改用后台音频自己激活会话，电话照样通。
import AVFAudio
import CallKit
import os

@MainActor
final class SystemCall: NSObject {
    /// 系统激活、停掉了音频会话；用户在系统界面上挂断、静音；CallKit 自己重置了（系统服务没了、不让用）。
    struct Handlers {
        var activated: () -> Void
        var deactivated: () -> Void
        var ended: () -> Void
        var muted: (Bool) -> Void
        var lost: () -> Void
    }

    private let log = Logger(subsystem: "walkie", category: "callkit")
    private let provider: CXProvider
    private let controller = CXCallController()
    private let handlers: Handlers
    private(set) var call: UUID?

    /// 这台机器上能不能用 CallKit：看的是系统设置里的地区，不是语言，也不是 App Store 的区。
    nonisolated static func allowed(in region: Locale.Region? = Locale.current.region) -> Bool {
        region != .chinaMainland
    }

    init(handlers: Handlers) {
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallGroups = 1
        config.maximumCallsPerCallGroup = 1
        config.supportedHandleTypes = [.generic]
        config.includesCallsInRecents = false // 最近通话里不留记录
        provider = CXProvider(configuration: config)
        self.handlers = handlers
        super.init()
        provider.setDelegate(self, queue: nil) // 主线程
    }

    /// 报一通往外打的电话。系统不让打就抛错。
    func start() async throws {
        let id = UUID()
        let action = CXStartCallAction(call: id, handle: CXHandle(type: .generic, value: "walkie"))
        call = id
        do {
            try await controller.request(CXTransaction(action: action))
        } catch {
            call = nil
            throw error
        }
    }

    /// 第一次连上服务端：系统界面从"正在呼叫"变成计时。
    func connected() {
        guard let call else { return }
        provider.reportOutgoingCall(with: call, connectedAt: nil)
    }

    func end() {
        guard let call else { return }
        Task {
            do {
                try await controller.request(CXTransaction(action: CXEndCallAction(call: call)))
            } catch {
                // 系统不让结束（极少见）：直接报结束，别让系统界面上留一通挂不掉的电话
                log.error("结束系统通话失败：\(error.localizedDescription, privacy: .public)")
                provider.reportCall(with: call, endedAt: nil, reason: .remoteEnded)
                self.call = nil
            }
        }
    }

    func setMuted(_ muted: Bool) {
        guard let call else { return }
        Task { try? await controller.request(CXTransaction(action: CXSetMutedCallAction(call: call, muted: muted))) }
    }
}

extension SystemCall: @preconcurrency CXProviderDelegate {
    // 按 CallKit 的约定这时所有通话都该结束；但 walkie 的电话走的是自己的连接，没了 CallKit 照样能通，所以只是降级
    func providerDidReset(_: CXProvider) {
        log.info("CallKit 重置了")
        call = nil
        handlers.lost()
    }

    func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        do {
            try AudioIO.configureSession()
        } catch {
            log.error("设音频会话失败：\(error.localizedDescription, privacy: .public)")
        }
        provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: nil)
        action.fulfill()
        let update = CXCallUpdate()
        update.localizedCallerName = "walkie"
        update.supportsHolding = false // 来了别的电话只能挂掉这通再接
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsDTMF = false
        provider.reportCall(with: action.callUUID, updated: update)
    }

    func provider(_: CXProvider, perform action: CXEndCallAction) {
        call = nil
        handlers.ended() // 可能是用户在锁屏上挂的，也可能是 App 自己 end() 的；Phone 那边重复挂断不做事
        action.fulfill()
    }

    func provider(_: CXProvider, perform action: CXSetMutedCallAction) {
        handlers.muted(action.isMuted)
        action.fulfill()
    }

    func provider(_: CXProvider, didActivate _: AVAudioSession) {
        log.info("系统激活了音频会话")
        handlers.activated()
    }

    func provider(_: CXProvider, didDeactivate _: AVAudioSession) {
        log.info("系统停了音频会话")
        handlers.deactivated()
    }
}
