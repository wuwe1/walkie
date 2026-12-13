// 端到端：在模拟器里对着另起的测试服务端打一通真电话。没设 WALKIE_SERVER 就跳过。
// 绝不要指向正在用的服务。跑法（服务端、代理、walkie reply 由外面配合，见各步的注释）：
//
//   WALKIE_STATE=<临时目录> WALKIE_PORT=7872 server/.venv/bin/python -I -m walkie.server
//   TEST_RUNNER_WALKIE_SERVER=http://127.0.0.1:<端口> TEST_RUNNER_WALKIE_REPLY=<要念的一句> \
//     xcodebuild test -project ios/Walkie.xcodeproj -scheme WalkieE2E -destination 'platform=iOS Simulator,name=iPhone 16'
//
// 麦克风权限先用 `xcrun simctl privacy booted grant microphone <bundle id>` 给上。
import XCTest

@MainActor
final class CallE2ETests: XCTestCase {
    func testCall() throws {
        let env = ProcessInfo.processInfo.environment
        guard let server = env["WALKIE_SERVER"] else { throw XCTSkip("没设 WALKIE_SERVER") }
        let app = XCUIApplication()
        app.launchArguments = ["-serverURL", server, "-useCallKit", env["WALKIE_CALLKIT"] == "0" ? "NO" : "YES"]
        app.launch()
        let title = app.staticTexts["title"]

        // 1. 接通：服务端日志有这通电话，延迟读数有了 ms
        app.buttons["answer"].tap()
        XCTAssert(app.descendants(matching: .any).matching(NSPredicate(format: "label ENDSWITH ' ms'")).firstMatch.waitForExistence(timeout: 30), "没连上")
        XCTAssert(app.descendants(matching: .any)["lever"].exists)

        // 2. 外面跑 walkie reply：这句出现在转写里（声音同时进了 jitter buffer，App 的日志里有下行音频块）
        if let reply = env["WALKIE_REPLY"] {
            let line = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", reply)).firstMatch
            XCTAssert(line.waitForExistence(timeout: 120), "没收到 reply")
        }

        // 3. 静音、取消静音：服务端日志有"手机静音了""手机取消静音"
        let mute = app.buttons["mute"]
        mute.tap()
        XCTAssert(eventually(mute, "label CONTAINS 'MIC OFF'"), "没静音")
        sleep(1)
        mute.tap()
        XCTAssert(eventually(mute, "label CONTAINS 'MIC ON'"), "没取消静音")

        // 4. 外面把连接掐断几秒（代理）：重连中，再连上还是同一通电话（服务端日志"重连上了"）
        if env["WALKIE_DROP"] == "1" {
            XCTAssert(eventually(title, "label == '重连中'", timeout: 60), "没看到断线")
            XCTAssert(app.descendants(matching: .any).matching(NSPredicate(format: "label ENDSWITH ' ms'")).firstMatch.waitForExistence(timeout: 30), "没重连上")
        }

        // 5. 切到后台 20 秒（外面这时再 reply 一句）：声音和连接不断，回来还是通着
        if env["WALKIE_BACKGROUND"] == "1" {
            XCUIDevice.shared.press(.home)
            sleep(20)
            app.activate()
            XCTAssert(app.descendants(matching: .any).matching(NSPredicate(format: "label ENDSWITH ' ms'")).firstMatch.waitForExistence(timeout: 5), "回来时没通着")
            XCTAssertNotEqual(title.label, "重连中")
        }

        // 6. 挂断拨杆：点按、拨一半都不挂；拨到底才挂，服务端日志有"手机挂断了"
        let lever = app.descendants(matching: .any)["lever"]
        let start = lever.coordinate(withNormalizedOffset: CGVector(dx: 0.12, dy: 0.5))
        start.tap()
        start.press(forDuration: 0.1, thenDragTo: lever.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)))
        sleep(1)
        XCTAssertNotEqual(title.label, "通话结束", "点按或拨一半就挂了")
        XCTAssert(app.buttons["mute"].exists)
        start.press(forDuration: 0.1, thenDragTo: lever.coordinate(withNormalizedOffset: CGVector(dx: 1.2, dy: 0.5)))
        XCTAssert(eventually(title, "label == '通话结束'"), "拨到底没挂断")
    }

    private func eventually(_ element: XCUIElement, _ predicate: String, timeout: TimeInterval = 5) -> Bool {
        let e = XCTNSPredicateExpectation(predicate: NSPredicate(format: predicate), object: element)
        return XCTWaiter.wait(for: [e], timeout: timeout) == .completed
    }
}
