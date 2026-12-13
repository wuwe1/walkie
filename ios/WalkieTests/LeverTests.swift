// 挂断拨杆，和 web/tests/lever.test.mjs 同样的几条：点按不算，拖过 92% 再松手才算，其余一律弹回。
import CoreGraphics
import Testing
@testable import Walkie

private let max: CGFloat = 266 // 390pt 宽的 iPhone 上的行程
private let x0: CGFloat = 40 // 按下时手指的位置

/// 依次喂事件，返回最后的 state 和挂断了几次。
private func run(_ events: [Lever.Event], _ state: Lever.State = Lever.rest, max: CGFloat = max) -> (state: Lever.State, fired: Int) {
    var state = state
    var fired = 0
    for e in events {
        let r = Lever.step(state, e, max: max)
        state = r.state
        if r.fire { fired += 1 }
    }
    return (state, fired)
}

private func down(_ id: Int = 1, _ x: CGFloat = x0) -> Lever.Event { .down(id: id, x: x) }
private func move(_ dx: CGFloat, _ id: Int = 1) -> Lever.Event { .move(id: id, x: x0 + dx) }
private func up(_ id: Int = 1) -> Lever.Event { .up(id: id) }
private let right = Lever.Event.step(direction: 1)

struct LeverTests {
    @Test func 点一下不挂断_连点也不挂断() {
        #expect(run([down(), up()]).fired == 0)
        let r = run((0..<10).flatMap { [down($0), up($0)] })
        #expect(r.fired == 0)
        #expect(r.state == Lever.rest)
    }

    @Test func 拖过92再松手才挂断_只挂一次() {
        let r = run([down(), move(max * 0.5), move(max * Lever.commit), up(), up()])
        #expect(r.fired == 1)
        #expect(r.state == Lever.rest)
    }

    @Test func 拖到不够92就松手_弹回_不挂断() {
        var r = Lever.step(Lever.rest, down(), max: max)
        r = Lever.step(r.state, move(max * Lever.commit - 1), max: max)
        #expect(Lever.hint(r.state, max: max) == "继续向右拨")
        r = Lever.step(r.state, up(), max: max)
        #expect(!r.fire)
        #expect(r.state == Lever.rest)
    }

    @Test func 拖过92又拖回来再松手_不挂断() {
        #expect(run([down(), move(max), move(max * 0.5), up()]).fired == 0)
    }

    @Test func 到位以后提示松手_拖出行程也只停在终点() {
        let r = run([down(), move(max * 3)])
        #expect(r.state.x == max)
        #expect(Lever.hint(r.state, max: max) == "松手挂断")
        #expect(Lever.hint(Lever.rest, max: max) == "向右拨到底")
    }

    @Test func 到位后被系统拿走_弹回_不挂断() {
        let r = run([down(), move(max), .cancel, up()])
        #expect(r.fired == 0)
        #expect(r.state == Lever.rest)
    }

    @Test func 拖着的时候又按下第二根手指_作废_之后松手也不挂断() {
        let r = run([down(1), move(max, 1), down(2), up(1), up(2)])
        #expect(r.fired == 0)
        #expect(r.state == Lever.rest)
    }

    @Test func 别的触摸在动_不理() {
        let r = run([down(1), move(max, 7), up(7)])
        #expect(r.fired == 0)
        #expect(r.state.x == 0)
    }

    @Test func 按下的位置不会让拨杆跳_拖动量才算行程() {
        let r = run([down(1, 200), .move(id: 1, x: 210)])
        #expect(r.state.x == 10)
    }

    @Test func 无障碍_调高分3步拨到底_第3步挂断_调低往回拨() {
        var r = run(Array(repeating: right, count: Int(Lever.keySteps) - 1))
        #expect(r.fired == 0)
        #expect(!Lever.committed(r.state.x, max: max))
        r = run([.step(direction: -1), right, right], r.state)
        #expect(r.fired == 1)
        #expect(r.state == Lever.rest)
    }

    @Test func 拖着的时候调高也不算() {
        #expect(run([down()] + Array(repeating: right, count: Int(Lever.keySteps)) + [up()]).fired == 0)
    }

    @Test func 行程为0时怎么拖都不挂断() {
        #expect(run([down(), move(500), up()], max: 0).fired == 0)
    }
}
