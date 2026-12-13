// walkie 的 iOS 客户端：替代通话页，协议和页面一样（同一个 /ws，Pipecat protobuf 帧加 JSON 控制消息），服务端不用改。
import SwiftUI

@main
struct WalkieApp: App {
    @State private var phone = Phone()

    var body: some Scene {
        WindowGroup {
            CallView(phone: phone)
        }
    }
}
