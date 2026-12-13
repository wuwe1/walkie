// 转写：最近 3 句，只在内存里，挂断后不留。通话中点"转写"弹出的 sheet。
import SwiftUI

struct TranscriptView: View {
    let phone: Phone
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            List {
                Section {
                    if phone.lines.isEmpty {
                        Text("接通后这里显示最近 3 句").foregroundStyle(.secondary)
                            .accessibilityIdentifier("line-empty")
                    }
                    ForEach(phone.lines) { l in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(l.who).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                            Text(l.text)
                        }
                        .padding(.vertical, 2)
                        .accessibilityElement(children: .combine)
                        .accessibilityIdentifier("line")
                    }
                } footer: {
                    Text(footer)
                }
            }
            .navigationTitle("转写")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
    }

    private var footer: String {
        let note = "只在这台手机的内存里，挂断后不留。"
        guard phone.phase == .live, let rtt = phone.rtt else { return note }
        return note + "延迟 \(rtt) ms。"
    }
}
