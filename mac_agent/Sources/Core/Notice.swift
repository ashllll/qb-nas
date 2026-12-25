import Foundation

/// 系统通知只使用固定文案和计数，不接收链接、文件名或服务器原始错误。
public struct AgentNotice: Equatable, Sendable {
    public let id: String
    public let title: String
    public let body: String
    public let destination: String

    public init(id: String, title: String, body: String, destination: String) {
        self.id = id
        self.title = title
        self.body = body
        self.destination = destination
    }
}

public enum NoticeBuilder {
    public static func job(_ response: JobResponse, id: String) -> AgentNotice {
        let title: String
        let hasFailure = response.hasErrors || (response.status == "error" && response.reason != "no_magnet")
        let proof = "已确认 \(response.submitted) 项提交过下载中心（含已有任务，不代表本次新增或下载完成）。"
        let body: String
        if hasFailure {
            title = response.submitted > 0 ? "网页部分处理失败" : "网页处理失败"
            body = proof + "请打开下载中心查看错误并手动重试；不会自动重新抓取。"
        } else if response.submissionUnknown {
            title = "网页处理结束，部分结果未确认"
            body = proof + "其余提交结果未知，请打开下载中心核对。"
        } else if response.submitted > 0 {
            title = "网页处理结束，已确认提交"
            body = proof + "点击打开下载中心。"
        } else if response.found == 0 || response.reason == "no_magnet" {
            title = "未找到下载链接"
            body = "该网页没有找到可用的下载链接。可在下载中心查看详情或手动重试。"
        } else {
            title = "网页处理结束，提交未确认"
            body = "发现条目不等于提交下载，请打开下载中心核对。"
        }
        return AgentNotice(id: "job-\(id)", title: title, body: body, destination: "center")
    }

    public static func ingest(_ response: IngestResponse, id: String) -> AgentNotice {
        let title: String
        let body: String
        if response.status == "rejected" {
            title = "NAS 未接收此链接"
            body = "请打开下载中心查看拒收原因；此链接不会自动重试。"
        } else if response.jobID?.isEmpty == false {
            title = response.status == "duplicate" ? "重复网页，继续跟踪" : "网页已接收"
            body = "NAS 正在解析；处理结束后通知结果。这还不是添加下载成功。"
        } else if ["queued", "downloading", "paused", "success"].contains(response.downloadStatus ?? "") {
            title = response.status == "duplicate" ? "重复链接，已确认在下载中心" : "已添加到下载中心"
            body = "已确认提交，不代表下载完成。点击打开下载中心。"
        } else {
            title = response.status == "duplicate" ? "NAS 已有记录，提交未确认" : "NAS 已接收，提交未确认"
            body = "尚无下载中心的提交确认。请打开下载中心查看；不会据此报告添加成功。"
        }
        return AgentNotice(id: "ingest-\(id)", title: title, body: body, destination: "center")
    }
}
