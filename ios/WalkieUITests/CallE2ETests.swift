// 端到端：在模拟器里对着另起的测试服务端打一通真电话。没设 WALKIE_SERVER 就跳过。
// 绝不要指向正在用的服务。跑法（服务端、代理、walkie reply / task 由外面配合，见各步的注释）：
//
//   WALKIE_STATE=<临时目录> WALKIE_PORT=7872 server/.venv/bin/python -I -m walkie.server
//   TEST_RUNNER_WALKIE_SERVER=http://127.0.0.1:<端口> TEST_RUNNER_WALKIE_REPLY=<要念的一句> \
//     xcodebuild test -project ios/Walkie.xcodeproj -scheme WalkieE2E -destination 'platform=iOS Simulator,name=iPhone 17 Pro'
//
// 麦克风权限先用 `xcrun simctl privacy booted grant microphone <bundle id>` 给上。
// TEST_RUNNER_WALKIE_SHOTS=<目录>：各步截图存进去（文件名带 TEST_RUNNER_WALKIE_LOOK，比如 light / dark）。
import XCTest

@MainActor
final class CallE2ETests: XCTestCase {
    private var env: [String: String] { ProcessInfo.processInfo.environment }

    func testCall() throws {
        guard let server = env["WALKIE_SERVER"] else { throw XCTSkip("没设 WALKIE_SERVER") }
        let app = XCUIApplication()
        app.launchArguments = ["-serverURL", server, "-useCallKit", env["WALKIE_CALLKIT"] == "0" ? "NO" : "YES"]
        app.launch()
        let status = app.staticTexts["status"]

        // 0. 设置是标准的 Form
        app.buttons["settings"].tap()
        XCTAssert(app.textFields["server"].waitForExistence(timeout: 5))
        shot("settings")
        app.buttons["完成"].tap()

        // 1. 接通：状态行出现时长
        app.buttons["answer"].tap()
        XCTAssert(app.staticTexts["duration"].waitForExistence(timeout: 30), "没连上")
        XCTAssert(app.buttons["hangup"].exists)

        // 2. 外面开任务、改状态（walkie task）：任务列表跟着变
        if let title = env["WALKIE_TASK"] {
            let task = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", title)).firstMatch
            XCTAssert(task.waitForExistence(timeout: 60), "任务列表没出现 \(title)")
            if let state = env["WALKIE_TASK_STATE"] {
                XCTAssert(eventually(task, "label CONTAINS '\(state)'", timeout: 60), "任务状态没变成 \(state)")
            }
        }

        // 3. 外面跑 walkie reply：这句出现在转写里（声音同时进了 jitter buffer，App 的日志里有下行音频块）
        if let reply = env["WALKIE_REPLY"] {
            app.buttons["transcript"].tap()
            let line = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", reply)).firstMatch
            XCTAssert(line.waitForExistence(timeout: 120), "没收到 reply")
            shot("transcript")
            app.buttons["完成"].tap()
        }
        shot("call")

        // 4. 静音、取消静音：服务端日志有"手机静音了""手机取消静音"
        let mute = app.buttons["mute"]
        mute.tap()
        XCTAssert(eventually(mute, "selected == true"), "没静音")
        XCTAssert(eventually(status, "label == '已静音'"))
        sleep(1)
        mute.tap()
        XCTAssert(eventually(mute, "selected == false"), "没取消静音")

        // 5. 外面把连接掐断几秒（代理）：重连中，再连上还是同一通电话（服务端日志"重连上了"）
        if env["WALKIE_DROP"] == "1" {
            XCTAssert(eventually(status, "label == '重新连接中'", timeout: 60), "没看到断线")
            XCTAssert(eventually(status, "label != '重新连接中'", timeout: 30), "没重连上")
        }

        // 6. 切到后台（灵动岛、锁屏上是 Live Activity），外面这时可以再 reply 一句：声音和连接不断，回来还是通着
        if env["WALKIE_BACKGROUND"] == "1" {
            XCUIDevice.shared.press(.home)
            sleep(3)
            shot("island")
            // 按住灵动岛：展开的样子
            let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
            springboard.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.035)).press(forDuration: 1.2)
            sleep(1)
            shot("island-expanded")
            XCUIDevice.shared.press(.home)
            sleep(1)
            lock()
            sleep(3)
            shot("lockscreen")
            // 第一次会问"允许 walkie 的实时活动？"：允许了，后面的更新才显示
            let allow = springboard.buttons["允许"]
            if allow.exists { allow.tap() }
            sleep(10)
            shot("lockscreen-later") // 外面这时改了任务状态：锁屏上跟着变
            XCUIDevice.shared.press(.home) // 点亮屏幕
            app.activate()
            XCTAssert(app.buttons["hangup"].waitForExistence(timeout: 10), "回来时没通着")
            XCTAssertNotEqual(status.label, "重新连接中")
        }

        // 7. 点一下挂断键就挂：服务端日志有"手机挂断了"
        app.buttons["hangup"].tap()
        XCTAssert(eventually(status, "label == '通话结束'"), "没挂断")
        XCTAssert(app.buttons["answer"].exists)
        shot("ended")
    }

    /// 锁屏：模拟器上用 XCUIDevice 的私有方法（只在 E2E 里用来截锁屏上的 Live Activity）。
    private func lock() {
        let sel = NSSelectorFromString("pressLockButton")
        if XCUIDevice.shared.responds(to: sel) { XCUIDevice.shared.perform(sel) }
    }

    private func shot(_ name: String) {
        let png = XCUIScreen.main.screenshot().pngRepresentation
        let a = XCTAttachment(data: png, uniformTypeIdentifier: "public.png")
        a.name = name
        a.lifetime = .keepAlways
        add(a)
        guard let dir = env["WALKIE_SHOTS"] else { return }
        let look = env["WALKIE_LOOK"].map { "-\($0)" } ?? ""
        try? png.write(to: URL(fileURLWithPath: dir).appendingPathComponent("\(name)\(look).png"))
    }

    private func eventually(_ element: XCUIElement, _ predicate: String, timeout: TimeInterval = 5) -> Bool {
        let e = XCTNSPredicateExpectation(predicate: NSPredicate(format: predicate), object: element)
        return XCTWaiter.wait(for: [e], timeout: timeout) == .completed
    }
}
