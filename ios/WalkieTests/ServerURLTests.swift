// 设置里填的地址 → /ws。
import Testing
@testable import Walkie

struct ServerURLTests {
    @Test(arguments: [
        ("https://box.example.ts.net/", "wss://box.example.ts.net/ws"),
        ("box.example.ts.net", "wss://box.example.ts.net/ws"),
        ("  https://box.example.ts.net/some/page?x=1#y ", "wss://box.example.ts.net/ws"),
        ("http://127.0.0.1:7872", "ws://127.0.0.1:7872/ws"),
        ("wss://box.example.ts.net:8443/ws", "wss://box.example.ts.net:8443/ws"),
    ])
    func 换成同一个服务的ws(input: String, expected: String) {
        #expect(ServerURL.webSocket(from: input)?.absoluteString == expected)
    }

    @Test(arguments: ["", "   ", "ftp://box.example.ts.net", "https://", "https://user:pw@box.example.ts.net"])
    func 认不出的地址(input: String) {
        #expect(ServerURL.webSocket(from: input) == nil)
    }
}
