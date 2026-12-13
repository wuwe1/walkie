// 挂断拨杆的样子和触摸，判定在 Lever.swift。触摸用 UIKit 的 touchesBegan/Moved/Ended/Cancelled 直接翻译成 Lever.Event：
// 系统拿走触摸（来电、下拉通知栏）是 cancel，第二根手指是第二个 down，和页面的 pointer 事件一一对应。
// VoiceOver 下整条拨杆是一个可调元素，"调高"三次拨到底就挂断。
import SwiftUI
import UIKit

struct LeverView: View {
    let height: CGFloat
    let gap: CGFloat
    let onHangup: () -> Void

    @State private var lever = Lever.rest
    @State private var width: CGFloat = 0
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private static let inset: CGFloat = 4 // 拨杆离槽边的距离
    private static let knob: CGFloat = 72
    private static let border: CGFloat = 1.5

    private var max: CGFloat { Swift.max(0, width - 2 * Self.border - Self.knob - 2 * Self.inset) }
    private var armed: Bool { Lever.committed(lever.x, max: max) }
    private var hint: String { Lever.hint(lever, max: max) }

    var body: some View {
        VStack(spacing: 6) {
            HStack {
                Text("挂断拨杆 · 点按无效")
                Spacer()
                Text(hint).foregroundStyle(Color.ink)
            }
            .label()
            .padding(.top, gap)
            track
        }
    }

    private var track: some View {
        let fill = lever.x > 0 ? lever.x + Self.inset + Self.knob / 2 : 0
        let motion: Animation? = lever.pointer == nil && !reduceMotion ? .timingCurve(0.2, 0.8, 0.2, 1, duration: 0.24) : nil
        return ZStack(alignment: .leading) {
            face.foregroundStyle(Color.ink)
            // 拨过去的部分是橙的：同一行字叠一层橙底的，按拨杆的位置裁出来
            face.foregroundStyle(Color.onAccent).background(Color.accent)
                .mask(alignment: .leading) { Rectangle().frame(width: fill) }
            knob.offset(x: Self.inset + lever.x)
            TouchArea { event in handle(event) }
                .accessibilityHidden(true)
        }
        .animation(motion, value: lever)
        .frame(height: height - 2 * Self.border)
        .padding(Self.border)
        .overlay(Rectangle().strokeBorder(Color.ink, lineWidth: Self.border))
        .clipped()
        .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { width = $0 }
        .onChange(of: scenePhase) { _, p in if p != .active { handle(.cancel) } }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("挂断拨杆：按住向右拖到底再松手才挂断")
        .accessibilityValue(hint)
        .accessibilityAdjustableAction { dir in
            switch dir {
            case .increment: handle(.step(direction: 1))
            case .decrement: handle(.step(direction: -1))
            @unknown default: break
            }
        }
        .accessibilityIdentifier("lever")
    }

    private var face: some View {
        HStack(spacing: 8) {
            Spacer()
            Text("挂断 END").font(.mono(14)).tracking(0.84)
            Rectangle().fill(armed ? AnyShapeStyle(.foreground) : AnyShapeStyle(.clear))
                .frame(width: 10, height: 10)
                .overlay(Rectangle().strokeBorder(.foreground, lineWidth: 1.5))
        }
        .padding(.trailing, 16)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var knob: some View {
        Grip()
            .stroke(Color.panel, lineWidth: 1.75)
            .frame(width: 28, height: 20)
            .frame(width: Self.knob)
            .frame(maxHeight: .infinity)
            .background(Color.ink)
            .padding(.vertical, Self.inset)
    }

    private func handle(_ event: Lever.Event) {
        // 只有按在拨杆头上才开始拖
        if case let .down(_, x) = event, lever.pointer == nil, !onKnob(x) { return }
        let r = Lever.step(lever, event, max: max)
        lever = r.state
        if r.fire { onHangup() }
    }

    private func onKnob(_ x: CGFloat) -> Bool {
        let d = x - Self.inset - lever.x
        return d >= 0 && d <= Self.knob
    }
}

/// 拨杆头上的图案：三道竖线加一个向右的箭头。
private struct Grip: Shape {
    func path(in r: CGRect) -> Path {
        let sx = r.width / 28, sy = r.height / 20
        var p = Path()
        for x in [4.0, 9, 14] {
            p.move(to: CGPoint(x: x * sx, y: 4 * sy))
            p.addLine(to: CGPoint(x: x * sx, y: 16 * sy))
        }
        p.move(to: CGPoint(x: 19 * sx, y: 6 * sy))
        p.addLine(to: CGPoint(x: 23 * sx, y: 10 * sy))
        p.addLine(to: CGPoint(x: 19 * sx, y: 14 * sy))
        return p
    }
}

/// 盖在整条槽里的透明 UIView，把触摸原样交出去。它自己不动，x 用它自己的坐标。
private struct TouchArea: UIViewRepresentable {
    let onEvent: (Lever.Event) -> Void

    func makeUIView(context _: Context) -> Tracker {
        let v = Tracker()
        v.isMultipleTouchEnabled = true
        v.backgroundColor = .clear
        v.isAccessibilityElement = false
        return v
    }

    func updateUIView(_ v: Tracker, context _: Context) {
        v.onEvent = onEvent
    }

    final class Tracker: UIView {
        var onEvent: ((Lever.Event) -> Void)?

        private func emit(_ touches: Set<UITouch>, _ make: (Int, CGFloat) -> Lever.Event) {
            for t in touches { onEvent?(make(ObjectIdentifier(t).hashValue, t.location(in: self).x)) }
        }

        override func touchesBegan(_ touches: Set<UITouch>, with _: UIEvent?) { emit(touches) { .down(id: $0, x: $1) } }
        override func touchesMoved(_ touches: Set<UITouch>, with _: UIEvent?) { emit(touches) { .move(id: $0, x: $1) } }
        override func touchesEnded(_ touches: Set<UITouch>, with _: UIEvent?) { emit(touches) { id, _ in .up(id: id) } }
        override func touchesCancelled(_: Set<UITouch>, with _: UIEvent?) { onEvent?(.cancel) }
    }
}
