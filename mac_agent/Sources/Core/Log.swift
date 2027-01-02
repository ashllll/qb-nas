import Foundation
@preconcurrency import OSLog

/// 专用滚动日志存储 actor（256KB × 2）：崩溃重启后「自检与日志」窗口仍可读取崩溃前记录；
/// 使用线程安全值类型 Date.ISO8601FormatStyle，所有文件读写与轮转串行隔离，零数据竞态。
public actor AgentLogStore {
    private let fileURL: URL?
    private let maxBytes: Int
    private let echoToStderr: Bool
    private var stopped = false

    public init(dir: URL?, maxBytes: Int = 256 * 1024, echoToStderr: Bool = false) {
        self.maxBytes = maxBytes
        self.echoToStderr = echoToStderr
        if let dir {
            Settings.ensurePrivateDirectory(dir)
            self.fileURL = dir.appendingPathComponent("agent.log")
        } else {
            self.fileURL = nil
        }
    }

    public func append(level: String, message: String) {
        guard !stopped else { return }
        let stamp = Date().formatted(Date.ISO8601FormatStyle())
        let line = "\(stamp) \(level) \(message)\n"
        if echoToStderr {
            try? FileHandle.standardError.write(contentsOf: Data(line.utf8))
        }
        guard let fileURL,
              FileManager.default.fileExists(atPath: fileURL.deletingLastPathComponent().path) else { return }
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

    /// 停止一切后续写盘（供退出/卸载删除 supportDir 前排空使用，防止异步日志重新建出目录）。
    public func shutdown() {
        stopped = true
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

private final class LogWriteGate: @unchecked Sendable {
    private let lock = NSLock()
    private var stopped = false
    private var tailTask: Task<Void, Never>?

    func enqueue(_ store: AgentLogStore, level: String, message: String) {
        lock.lock()
        defer { lock.unlock() }
        guard !stopped else { return }
        let previous = tailTask
        tailTask = Task {
            _ = await previous?.value
            await store.append(level: level, message: message)
        }
    }

    private func beginShutdown() -> Task<Void, Never>? {
        lock.withLock {
            stopped = true
            let pending = tailTask
            tailTask = nil
            return pending
        }
    }

    func shutdown(_ store: AgentLogStore) async {
        let pending = beginShutdown()
        _ = await pending?.value
        await store.shutdown()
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
    private let writeGate = LogWriteGate()

    public init(dir: URL?, echoToStderr: Bool = false) {
        if let dir {
            Settings.ensurePrivateDirectory(dir)
            self.url = dir.appendingPathComponent("agent.log")
        } else {
            self.url = nil
        }
        self.store = AgentLogStore(dir: dir, maxBytes: 256 * 1024, echoToStderr: echoToStderr)
    }

    public func info(_ message: String) {
        osLogger.info("\(message, privacy: .public)")
        writeGate.enqueue(store, level: "INFO", message: message)
    }

    public func warn(_ message: String) {
        osLogger.warning("\(message, privacy: .public)")
        writeGate.enqueue(store, level: "WARN", message: message)
    }

    public func error(_ message: String) {
        osLogger.error("\(message, privacy: .public)")
        writeGate.enqueue(store, level: "ERROR", message: message)
    }

    public func shutdown() async {
        await writeGate.shutdown(store)
    }

    public func tailAsync(_ lines: Int) async -> String {
        await store.tail(lines)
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
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "（无效地址）" }
        let resolved: URL?
        if let direct = URL(string: trimmed),
           let scheme = direct.scheme?.lowercased(),
           (scheme == "http" || scheme == "https"),
           let host = direct.host, !host.isEmpty {
            resolved = direct
        } else {
            resolved = Settings.normalizedBaseURL(from: trimmed)
        }
        guard let url = resolved,
              let scheme = url.scheme?.lowercased(),
              let host = url.host, !host.isEmpty else {
            return "（无效地址）"
        }
        let formattedHost: String
        if host.contains(":") && !host.hasPrefix("[") {
            formattedHost = "[\(Settings.encodeIPv6ZonePercent(host))]"
        } else {
            formattedHost = host
        }
        if let port = url.port {
            return "\(scheme)://\(formattedHost):\(port)"
        }
        return "\(scheme)://\(formattedHost)"
    }
}
