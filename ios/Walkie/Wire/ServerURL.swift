// 服务地址：用户在设置里填的就是手机 Safari 打开通话页的那个地址（https://<本机>.ts.net/），App 换成同一个服务的 /ws。
import Foundation

enum ServerURL {
    static let defaultsKey = "serverURL"

    /// 填的地址 → WebSocket 地址；认不出就是 nil。没写协议当 https，路径一律换成 /ws（页面也是 location.host + /ws）。
    static func webSocket(from input: String) -> URL? {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return nil }
        guard var c = URLComponents(string: text.contains("://") ? text : "https://\(text)") else { return nil }
        switch c.scheme?.lowercased() {
        case "https", "wss": c.scheme = "wss"
        case "http", "ws": c.scheme = "ws"
        default: return nil
        }
        guard let host = c.host, !host.isEmpty, c.user == nil, c.password == nil else { return nil }
        c.path = "/ws"
        c.query = nil
        c.fragment = nil
        return c.url
    }
}
