// 一条 WebSocket 连接（URLSessionWebSocketTask）。断了就扔，重连建新的：Phone 按对象身份认，旧连接的事件一律不理。
// 下行音频在网络队列上直接交给 AudioIO，不绕主线程；控制消息、连上、断了按到达顺序回到主线程。
import Foundation
import os

final class Link: NSObject, URLSessionWebSocketDelegate, @unchecked Sendable {
    enum Event {
        case open
        case message(Incoming)
        case closed
    }

    private let log = Logger(subsystem: "walkie", category: "link")
    private let audio: AudioIO
    private let onEvent: @MainActor (Link, Event) -> Void
    private let queue: OperationQueue
    private var session: URLSession!
    private var task: URLSessionWebSocketTask!
    private let state = OSAllocatedUnfairLock(initialState: (lastHeard: Date(), closed: false, audioFrames: 0))

    init(url: URL, audio: AudioIO, onEvent: @escaping @MainActor (Link, Event) -> Void) {
        self.audio = audio
        self.onEvent = onEvent
        queue = OperationQueue()
        queue.maxConcurrentOperationCount = 1
        super.init()
        let config = URLSessionConfiguration.ephemeral
        config.waitsForConnectivity = false
        session = URLSession(configuration: config, delegate: self, delegateQueue: queue)
        task = session.webSocketTask(with: url)
        task.maximumMessageSize = 1 << 22
    }

    func open() {
        task.resume()
        receive()
    }

    /// 最后一次收到任何东西的时刻：心跳靠它判断连接死没死。
    var lastHeard: Date { state.withLock { $0.lastHeard } }

    func send(_ data: Data) {
        task.send(.data(data)) { _ in }
    }

    /// 发完这一帧再关（挂断消息要先到服务端）；1 秒还没发完也关。
    func close(after data: Data) {
        task.send(.data(data)) { [weak self] _ in self?.close() }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in self?.close() }
    }

    func close() {
        let first = state.withLock { s in
            defer { s.closed = true }
            return !s.closed
        }
        guard first else { return }
        task.cancel(with: .goingAway, reason: nil)
        session.invalidateAndCancel()
    }

    private func emit(_ event: Event) {
        DispatchQueue.main.async { [self] in
            MainActor.assumeIsolated { onEvent(self, event) }
        }
    }

    private func receive() {
        task.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case let .success(.data(data)):
                handle(data)
                receive()
            case .success:
                receive() // 服务端不发文本帧
            case let .failure(error):
                log.info("连接断了：\(error.localizedDescription, privacy: .public)")
                finish()
            }
        }
    }

    private func handle(_ data: Data) {
        let frames = state.withLock { s in
            s.lastHeard = Date()
            return s.audioFrames
        }
        do {
            switch try Protobuf.decode(data) {
            case let .audio(pcm, _, _):
                audio.play(pcm)
                state.withLock { $0.audioFrames += 1 }
                if frames % 50 == 0 { log.info("下行音频第 \(frames + 1) 块，\(pcm.count) 个采样") }
            case .interruption:
                audio.interrupt()
            case let .message(json?):
                if let msg = Incoming(json: json) { emit(.message(msg)) }
            case .message(nil), .other:
                break
            }
        } catch {
            log.error("解不开服务端的帧：\(String(describing: error), privacy: .public)")
        }
    }

    private func finish() {
        let first = state.withLock { s in
            defer { s.closed = true }
            return !s.closed
        }
        if first { session.invalidateAndCancel() }
        emit(.closed)
    }

    // MARK: URLSessionWebSocketDelegate（在 queue 上）

    func urlSession(_: URLSession, webSocketTask _: URLSessionWebSocketTask, didOpenWithProtocol _: String?) {
        state.withLock { $0.lastHeard = Date() }
        emit(.open)
    }

    func urlSession(_: URLSession, webSocketTask _: URLSessionWebSocketTask, didCloseWith code: URLSessionWebSocketTask.CloseCode, reason _: Data?) {
        log.info("服务端关了连接：\(code.rawValue)")
        finish()
    }

    func urlSession(_: URLSession, task _: URLSessionTask, didCompleteWithError error: Error?) {
        if let error { log.info("连接失败：\(error.localizedDescription, privacy: .public)") }
        finish()
    }
}
