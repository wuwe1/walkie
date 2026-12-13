// 挂断拨杆的判定，和通话页的 web/lever.js 一样。人说话时会顺手点屏幕，点按式的挂断键很容易误触，
// 所以挂断要一个点按做不出来的动作：按住拨杆向右拖过行程的 commit（92%）再松手。
// 点按、中途松手、系统拿走触摸、第二根手指都让它弹回原位。VoiceOver 的"调高"分 keySteps 步拨到底。
//
// 这里只有纯函数，不碰界面：LeverView 把触摸和无障碍动作翻译成 Lever.Event 交给 step()，再按返回的 state 画。
import CoreGraphics

enum Lever {
    static let commit: CGFloat = 0.92
    static let keySteps: CGFloat = 3

    /// x：离起点多少 pt；pointer：正拖着它的触摸；grab：按下时手指在拨杆上的位置。
    struct State: Equatable {
        var x: CGFloat = 0
        var pointer: Int?
        var grab: CGFloat = 0
    }

    static let rest = State()

    enum Event: Equatable {
        case down(id: Int, x: CGFloat) // x：手指在槽里的横坐标
        case move(id: Int, x: CGFloat)
        case up(id: Int)
        case cancel // 系统拿走了触摸、App 退到后台
        case step(direction: CGFloat) // 无障碍的调高（+1）、调低（-1）
    }

    /// 拨到这里松手就挂断。
    static func committed(_ x: CGFloat, max: CGFloat) -> Bool { max > 0 && x >= max * commit }

    private static func clamp(_ x: CGFloat, _ max: CGFloat) -> CGFloat { Swift.min(Swift.max(x, 0), Swift.max(max, 0)) }

    /// fire：这一下挂断了。max：拨杆能走的行程（pt）。
    static func step(_ state: State, _ event: Event, max: CGFloat) -> (state: State, fire: Bool) {
        switch event {
        case let .down(id, x):
            // 拖着的时候又按下一根手指：多半是捏合或握持时碰到，作废这次拖动
            if state.pointer != nil { return (rest, false) }
            return (State(x: state.x, pointer: id, grab: x - state.x), false)
        case let .move(id, x):
            guard id == state.pointer else { return (state, false) }
            var s = state
            s.x = clamp(x - state.grab, max)
            return (s, false)
        case let .up(id):
            guard id == state.pointer else { return (state, false) }
            return (rest, committed(state.x, max: max))
        case .cancel:
            return (rest, false)
        case let .step(direction):
            guard state.pointer == nil else { return (state, false) }
            let x = clamp(state.x + direction * max / keySteps, max)
            if committed(x, max: max) { return (rest, true) }
            var s = state
            s.x = x
            return (s, false)
        }
    }

    /// 拨杆上方的提示。
    static func hint(_ state: State, max: CGFloat) -> String {
        if committed(state.x, max: max) { return "松手挂断" }
        return state.x > 0 ? "继续向右拨" : "向右拨到底"
    }
}
