import Foundation

/// 写一份给「自检 / 自动化验收」看的状态文件：只有状态和短摘要，没有剪贴板全文、没有 key。
/// 无模块级可变全局状态，去重签名由 actor AgentCore 持有，彻底消除并发竞态。
public enum StatusReport {
    private struct Payload: Encodable {
        let updated_at: String
        let pid: Int32
        let version: String
        let paused: Bool
        let online: Bool
        let key_configured: Bool
        let key_rejected: Bool
        let access_denied: Bool
        let key_source: String
        let queue_count: Int
        let tracked_job_count: Int
        let base_url: String
        let last_health_at: Double
        let last_sent_at: Double
        let last_capture_label: String
        let last_error: String
        let results: [ResultRecord]
    }

    public static func signature(for snapshot: AgentSnapshot) -> String {
        let safeBaseURL = Redact.urlSummary(snapshot.baseURL)
        return "\(snapshot.online)|\(snapshot.paused)|\(snapshot.queueCount)|\(snapshot.trackedJobCount)|\(snapshot.keyConfigured)|\(snapshot.keyRejected)|\(snapshot.accessDenied)|\(snapshot.keySourceDescription)|\(snapshot.lastError ?? "")|\(snapshot.results.count)|\(snapshot.lastSentAt ?? 0)|\(snapshot.lastCaptureAt ?? 0)|\(safeBaseURL)|\(snapshot.version)"
    }

    @discardableResult
    public static func write(
        snapshot: AgentSnapshot,
        settings: Settings,
        previousSignature: String
    ) -> String {
        let rawBaseURL = snapshot.baseURL.isEmpty ? settings.baseURLString : snapshot.baseURL
        let safeBaseURL = Redact.urlSummary(rawBaseURL)
        var effectiveSnapshot = snapshot
        effectiveSnapshot.baseURL = safeBaseURL
        let sig = signature(for: effectiveSnapshot)
        if sig == previousSignature { return previousSignature }
        let dir = settings.supportDir
        Settings.ensurePrivateDirectory(dir)
        let payload = Payload(
            updated_at: Date().formatted(.iso8601),
            pid: ProcessInfo.processInfo.processIdentifier,
            version: snapshot.version,
            paused: snapshot.paused,
            online: snapshot.online,
            key_configured: snapshot.keyConfigured,
            key_rejected: snapshot.keyRejected,
            access_denied: snapshot.accessDenied,
            key_source: snapshot.keySourceDescription,
            queue_count: snapshot.queueCount,
            tracked_job_count: snapshot.trackedJobCount,
            base_url: safeBaseURL,
            last_health_at: snapshot.lastHealthAt ?? 0,
            last_sent_at: snapshot.lastSentAt ?? 0,
            last_capture_label: snapshot.lastCaptureLabel ?? "",
            last_error: snapshot.lastError ?? "",
            results: snapshot.results
        )
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        guard let data = try? encoder.encode(payload) else { return previousSignature }
        let file = dir.appendingPathComponent("status.json")
        try? data.write(to: file, options: [.atomic])
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        return sig
    }
}
