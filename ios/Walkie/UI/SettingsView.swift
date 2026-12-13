// 设置：服务地址（存在本机的 UserDefaults 里，代码里不写任何主机名）和要不要用系统通话（CallKit）。
import SwiftUI

struct SettingsView: View {
    @AppStorage(ServerURL.defaultsKey) private var server = ""
    @AppStorage(Phone.useCallKitKey) private var useCallKit = true
    @State private var draft = ""
    @Environment(\.dismiss) private var dismiss
    private let callKitAllowed = SystemCall.allowed()

    var body: some View {
        let ws = ServerURL.webSocket(from: draft)
        NavigationStack {
            Form {
                Section {
                    TextField("https://<本机>.ts.net", text: $draft)
                        .keyboardType(.URL)
                        .textContentType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .accessibilityLabel("服务地址")
                        .accessibilityIdentifier("server")
                } header: {
                    Text("服务地址")
                } footer: {
                    Text(ws.map { "连 \($0.absoluteString)" } ?? "手机 Safari 打开通话页的那个地址")
                }
                Section {
                    // 中国大陆用不了 CallKit：开关关着、灰掉，说明原因；别的地区照常能选
                    Toggle("系统通话（CallKit）", isOn: callKitAllowed ? $useCallKit : .constant(false))
                        .disabled(!callKitAllowed)
                } footer: {
                    Text(callKitAllowed
                        ? "锁屏、灵动岛上显示成一通电话，蓝牙耳机能接。系统不让用时会自动只用后台音频，锁屏也不断。"
                        : "这台手机的地区是中国大陆，系统不提供通话接口，只用后台音频，锁屏也不断。")
                }
            }
            .navigationTitle("设置")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") {
                        server = draft.trimmingCharacters(in: .whitespacesAndNewlines)
                        dismiss()
                    }
                    .disabled(ws == nil)
                }
            }
        }
        .onAppear { draft = server }
    }
}
