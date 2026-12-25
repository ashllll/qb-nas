import Foundation

/// 写一份给“自检 / 自动化验收”看的状态文件：只有状态和短摘要，没有剪贴板全文、没有 key。
/// 无模块级可变全局状态，去重签名由 actor AgentCore 持有，彻底消除并发竞态。
public enum StatusReport {
    public static func signature(for snapshot: AgentSnapshot) -> String {
        "\(snapshot.online)|\(snapshot.paused)|\(snapshot.queueCount)|\(snapshot.trackedJobCount)|\(snapshot.keyConfigured)|\(snapshot.keyRejected)|\(snapshot.keySourceDescription)|\(snapshot.lastError ?? "")|\(snapshot.results.count)|\(snapshot.lastSentAt ?? 0)|\(snapshot.lastCaptureAt ?? 0)|\(snapshot.baseURL)|\(snapshot.version)"
    }

    /// 若签名较 previousSignature 有变化则落盘并返回最新签名，否则返回原签名。
    @discardableResult
    public static func write(
        snapshot: AgentSnapshot,
        settings: Settings,
        previousSignature: String
    ) -> String {
        let sig = signature(for: snapshot)
        if sig == previousSignature { return previousSignature }
        let dir = settings.supportDir
        try? FileManager.default.createDirectory(
            at: dir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
        let results: [[String: Any]] = snapshot.results.map {
            ["at": $0.at, "kind": $0.kind, "status": $0.status, "detail": $0.detail]
        }
        let payload: [String: Any] = [
            "updated_at": Date().formatted(.iso8601),
            "pid": ProcessInfo.processInfo.processIdentifier,
            "version": snapshot.version,
            "paused": snapshot.paused,
            "online": snapshot.online,
            "key_configured": snapshot.keyConfigured,
            "key_rejected": snapshot.keyRejected,
            "key_source": snapshot.keySourceDescription,
            "queue_count": snapshot.queueCount,
            "tracked_job_count": snapshot.trackedJobCount,
            "base_url": snapshot.baseURL,
            "last_health_at": snapshot.lastHealthAt ?? 0,
            "last_sent_at": snapshot.lastSentAt ?? 0,
            "last_capture_label": snapshot.lastCaptureLabel ?? "",
            "last_error": snapshot.lastError ?? "",
            "results": results,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else {
            return previousSignature
        }
        let file = dir.appendingPathComponent("status.json")
        try? data.write(to: file, options: [.atomic])
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        return sig
    }
}
