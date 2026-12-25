import Foundation
import OSLog

/// 专用滚动日志存储 actor（256KB × 2）：崩溃重启后「自检与日志」窗口仍可读取崩溃前记录；
/// 使用线程安全值类型 Date.ISO8601FormatStyle，所有文件读写与轮转串行隔离，零数据竞态。
public actor AgentLogStore {
    private let fileURL: URL?
    private let maxBytes: Int
    private let echoToStderr: Bool

    public init(dir: URL?, maxBytes: Int = 256 * 1024, echoToStderr: Bool = false) {
        self.maxBytes = maxBytes
        self.echoToStderr = echoToStderr
        if let dir {
            try? FileManager.default.createDirectory(
                at: dir,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            self.fileURL = dir.appendingPathComponent("agent.log")
        } else {
            self.fileURL = nil
        }
    }

    public func append(level: String, message: String) {
        let stamp = Date().formatted(Date.ISO8601FormatStyle())
        let line = "\(stamp) \(level) \(message)\n"
        if echoToStderr {
            FileHandle.standardError.write(Data(line.utf8))
        }
        guard let fileURL else { return }
        rotateIfNeeded(fileURL)
        let data = Data(line.utf8)
        if let handle = try? FileHandle(forWritingTo: fileURL) {
            defer { try? handle.close() }
            _ = try? handle.seekToEnd()
            try? handle.write(contentsOf: data)
        } else {
            try? data.write(to: fileURL, options: [.atomic])
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o600],
                ofItemAtPath: fileURL.path
            )
        }
    }

    public func tail(_ lines: Int) -> String {
        guard lines > 0,
              let fileURL,
              let text = try? String(contentsOf: fileURL, encoding: .utf8) else { return "" }
        let all = text.split(separator: "\n", omittingEmptySubsequences: true)
        return all.suffix(lines).joined(separator: "\n")
    }

    private func rotateIfNeeded(_ url: URL) {
        guard let size = try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? NSNumber,
              size.intValue > maxBytes else { return }
        let backup = url.appendingPathExtension("1")
        try? FileManager.default.removeItem(at: backup)
        try? FileManager.default.moveItem(at: url, to: backup)
    }
}

/// 双轨日志（P1-17）：
/// 1) Apple 原生 os.Logger（OSLog）——系统统一日志、天然线程安全、隐私分级；
/// 2) AgentLogStore actor 滚动文本日志（256KB × 2）——供「自检与日志」窗口跨崩溃查看。
/// 只写时间、级别和脱敏摘要（哈希前缀 / 域名 / 结果），绝不写剪贴板全文或密钥。
public final class AgentLog: Sendable {
    public let url: URL?
    public let store: AgentLogStore
    private let osLogger = Logger(subsystem: "com.qbnas.macagent", category: "agent")

    public init(dir: URL?, echoToStderr: Bool = false) {
        if let dir {
            try? FileManager.default.createDirectory(
                at: dir,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            self.url = dir.appendingPathComponent("agent.log")
        } else {
            self.url = nil
        }
        self.store = AgentLogStore(dir: dir, maxBytes: 256 * 1024, echoToStderr: echoToStderr)
    }

    public func info(_ message: String) {
        osLogger.info("\(message, privacy: .public)")
        Task { await store.append(level: "INFO", message: message) }
    }

    public func warn(_ message: String) {
        osLogger.warning("\(message, privacy: .public)")
        Task { await store.append(level: "WARN", message: message) }
    }

    public func error(_ message: String) {
        osLogger.error("\(message, privacy: .public)")
        Task { await store.append(level: "ERROR", message: message) }
    }

    public func tailAsync(_ lines: Int) async -> String {
        await store.tail(lines)
    }

    /// 同步读取尾部日志（兼容现有非异步调用方）。
    public func tail(_ lines: Int) -> String {
        guard lines > 0,
              let url,
              let text = try? String(contentsOf: url, encoding: .utf8) else { return "" }
        let all = text.split(separator: "\n", omittingEmptySubsequences: true)
        return all.suffix(lines).joined(separator: "\n")
    }
}

/// 只用于日志/菜单的短摘要，避免任何地方把链接全文、凭据或路径写出去。
public enum Redact {
    public static func hashPrefix(_ hex: String) -> String {
        String(hex.prefix(8)) + "…"
    }

    public static func host(_ urlString: String) -> String {
        guard let url = URL(string: urlString) else { return "（无效网址）" }
        return url.host ?? "（无域名）"
    }

    /// 仅保留 scheme://host[:port]，绝不泄露用户名、密码、路径或查询串。
    public static func urlSummary(_ raw: String) -> String {
        guard let url = URL(string: raw),
              let scheme = url.scheme?.lowercased(),
              let host = url.host, !host.isEmpty else {
            return "（无效地址）"
        }
        if let port = url.port {
            return "\(scheme)://\(host):\(port)"
        }
        return "\(scheme)://\(host)"
    }
}
