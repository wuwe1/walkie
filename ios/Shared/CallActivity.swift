// Live Activity 的数据：App 在通话中本地更新（后台音频让 App 一直活着），不走推送。App 和 widget 扩展共用。
import ActivityKit
import Foundation

struct CallActivityAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable, Sendable {
        var status: CallStatus
        var startedAt: Date? // 第一次接通的时刻；时长由系统按它走，不用每秒更新
        var tasks: [TaskItem] // 已经排好序、截好长度

        static let maxTasks = 3 // 灵动岛展开后放得下的行数；ActivityKit 的数据也有 4KB 的上限
    }
}

extension CallActivityAttributes.ContentState {
    init(status: CallStatus, startedAt: Date?, allTasks: [TaskItem]) {
        self.init(status: status, startedAt: startedAt, tasks: Array(TaskItem.ordered(allTasks).prefix(Self.maxTasks)))
    }
}
