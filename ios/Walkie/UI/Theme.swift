// 仪器面板的颜色和字，和通话页 index.html 的 token 同一套值：扁平的面板、细线、一个信号橙；没有渐变、没有阴影。
// 浅色一组、深色一组，跟着系统。
import SwiftUI

extension Color {
    fileprivate static func pair(_ light: UInt32, _ dark: UInt32) -> Color {
        Color(UIColor { $0.userInterfaceStyle == .dark ? UIColor(rgb: dark) : UIColor(rgb: light) })
    }

    static let panel = pair(0xE8E6E0, 0x121212) // 面板
    static let ink = pair(0x111111, 0xE8E6E0) // 字和细线
    static let mid = pair(0x57544E, 0x9C978E) // 次要的字
    static let accent = pair(0xFF4F00, 0xFF4F00) // 信号橙：只用于灯、电平表、拨杆，不用于小字
    static let onAccent = pair(0x111111, 0x121212) // 橙底上的字
}

private extension UIColor {
    convenience init(rgb: UInt32) {
        self.init(red: CGFloat(rgb >> 16 & 0xFF) / 255, green: CGFloat(rgb >> 8 & 0xFF) / 255, blue: CGFloat(rgb & 0xFF) / 255, alpha: 1)
    }
}

/// 尺寸：照 390×844 的设计稿；矮的屏幕收紧。
struct Metrics {
    let head, lamps, title, meter, bars, cell, value, mute, lever, gap: CGFloat

    static let regular = Metrics(head: 56, lamps: 68, title: 38, meter: 128, bars: 84, cell: 64, value: 24, mute: 56, lever: 64, gap: 12)
    static let compact = Metrics(head: 48, lamps: 56, title: 30, meter: 88, bars: 48, cell: 52, value: 20, mute: 48, lever: 56, gap: 8)

    static func fitting(height: CGFloat) -> Metrics { height < 760 ? .compact : .regular }
}

extension Font {
    static func mono(_ size: CGFloat, _ weight: Font.Weight = .medium) -> Font { .system(size: size, weight: weight, design: .monospaced) }
}

extension View {
    /// 小号的等宽标签（页面里的 .k）。
    func label() -> some View {
        font(.mono(11)).tracking(0.66).foregroundStyle(Color.mid)
    }

    /// 1pt 的细线。
    func rule(_ edge: Edge) -> some View {
        overlay(alignment: edge.alignment) {
            Rectangle().fill(Color.ink).frame(width: edge.isHorizontal ? nil : 1, height: edge.isHorizontal ? 1 : nil)
        }
    }
}

private extension Edge {
    var isHorizontal: Bool { self == .top || self == .bottom }
    var alignment: Alignment {
        switch self {
        case .top: .top
        case .bottom: .bottom
        case .leading: .leading
        case .trailing: .trailing
        }
    }
}
