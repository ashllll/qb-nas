import Foundation

/// 强类型健康检查响应（P1-19）：ok 默认 false，显式读取 ok ?? healthy ?? false，拒绝非 JSON/HTML 200 劫持页。
public struct HealthInfo: Equatable, Sendable, Decodable {
    public var ok: Bool
    public var version: String?
    public var qbitOK: Bool?
    public var crawlerOK: Bool?

    private struct ComponentStatus: Decodable { let ok: Bool? }
    private enum CodingKeys: String, CodingKey { case ok, healthy, version, qbit, crawler }

    public init(ok: Bool, version: String?, qbitOK: Bool?, crawlerOK: Bool?) {
        self.ok = ok
        self.version = version
        self.qbitOK = qbitOK
        self.crawlerOK = crawlerOK
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = try c.decodeIfPresent(Bool.self, forKey: .ok)
            ?? c.decodeIfPresent(Bool.self, forKey: .healthy)
            ?? false
        self.version = try c.decodeIfPresent(String.self, forKey: .version)
        self.qbitOK = try c.decodeIfPresent(ComponentStatus.self, forKey: .qbit)?.ok
        self.crawlerOK = try c.decodeIfPresent(ComponentStatus.self, forKey: .crawler)?.ok
    }
}

/// 强类型 /api/auth 鉴权状态响应（供「测试连接」验证 Key 是否真正具备写权限）。
public struct AuthStatusInfo: Equatable, Sendable, Decodable {
    public let mode: String?
    public let trusted: Bool
    public let write: Bool
    public let key: String
    public let reason: String?

    private enum CodingKeys: String, CodingKey { case mode, trusted, write, key, reason }

    public init(mode: String?, trusted: Bool, write: Bool, key: String, reason: String?) {
        self.mode = mode
        self.trusted = trusted
        self.write = write
        self.key = key
        self.reason = reason
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.mode = try c.decodeIfPresent(String.self, forKey: .mode)
        self.trusted = try c.decodeIfPresent(Bool.self, forKey: .trusted) ?? false
        self.write = try c.decodeIfPresent(Bool.self, forKey: .write) ?? false
        self.key = try c.decodeIfPresent(String.self, forKey: .key) ?? "unknown"
        self.reason = try c.decodeIfPresent(String.self, forKey: .reason)
    }

    public var isWritableOrValidKey: Bool { write || key == "valid" }
}

public struct IngestResponse: Equatable, Sendable, Decodable {
    public var ok: Bool
    public var status: String
    public var reason: String?
    public var itemID: String?
    public var jobID: String?
    public var downloadStatus: String?

    private enum CodingKeys: String, CodingKey {
        case ok, status, reason
        case itemID = "item_id"
        case jobID = "job_id"
        case downloadStatus = "download_status"
    }

    public init(
        ok: Bool,
        status: String,
        reason: String? = nil,
        itemID: String? = nil,
        jobID: String? = nil,
        downloadStatus: String? = nil
    ) {
        self.ok = ok
        self.status = status
        self.reason = reason
        self.itemID = itemID
        self.jobID = jobID
        self.downloadStatus = downloadStatus
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let rawStatus = try c.decodeIfPresent(String.self, forKey: .status)
        let rawOk = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? (rawStatus != nil)
        self.ok = rawOk
        self.status = rawStatus ?? (rawOk ? "accepted" : "rejected")
        let rawReason = try c.decodeIfPresent(String.self, forKey: .reason)
        self.reason = rawReason.flatMap { $0.isEmpty ? nil : $0 }
        let rawItemID = try c.decodeIfPresent(String.self, forKey: .itemID)
        self.itemID = rawItemID.flatMap { $0.isEmpty ? nil : $0 }
        let rawJobID = try c.decodeIfPresent(String.self, forKey: .jobID)
        self.jobID = rawJobID.flatMap { $0.isEmpty ? nil : $0 }
        self.downloadStatus = try c.decodeIfPresent(String.self, forKey: .downloadStatus)
    }
}

public struct JobResponse: Sendable {
    public let id: String
    public let status: String
    public let found: Int
    public let submitted: Int
    public let submissionUnknown: Bool
    public let hasErrors: Bool
    public let reason: String

    public var terminal: Bool { status == "done" || status == "error" }
}

private struct RawJobPayload: Decodable {
    struct AnyItem: Decodable {
        init(from decoder: Decoder) throws {}
    }
    let job_id: String?
    let status: String?
    let found: Int?
    let submitted: Int?
    let submission_unknown: Bool?
    let errors: [AnyItem]?
    let reason: String?
}

public enum APIError: Error, Sendable, Equatable {
    case offline(String)
    case unauthorized
    case forbidden(String)
    case http(Int, String)
    case badResponse(String)

    public var isConnectivity: Bool {
        if case .offline = self { return true }
        return false
    }

    public var shortDescription: String {
        switch self {
        case .offline(let m): return "连不上 NAS（\(m)）"
        case .unauthorized: return "API Key 被拒绝（401）"
        case .forbidden(let reason):
            return reason.isEmpty ? "访问被 NAS 安全护栏拒绝（403）" : "访问被拒（403：\(reason)）"
        case .http(let code, let summary):
            return summary.isEmpty ? "NAS 返回 HTTP \(code)" : "NAS 返回 HTTP \(code)（\(summary)）"
        case .badResponse(let m): return "NAS 返回无法解析（\(m)）"
        }
    }
}

/// 严格重定向防护代理（P1-18）：禁止跨源与 HTTPS→HTTP 降级，且任何重定向均剥离认证头。
public final class SafeRedirectDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    public static func shouldAllowRedirect(from originalURL: URL?, to targetURL: URL?) -> Bool {
        guard let orig = originalURL, let target = targetURL,
              let origScheme = orig.scheme?.lowercased(),
              let targetScheme = target.scheme?.lowercased(),
              let origHost = orig.host?.lowercased(),
              let targetHost = target.host?.lowercased() else {
            return false
        }
        if origScheme == "https" && targetScheme != "https" { return false }
        let origPort = orig.port ?? (origScheme == "https" ? 443 : 80)
        let targetPort = target.port ?? (targetScheme == "https" ? 443 : 80)
        return origScheme == targetScheme && origHost == targetHost && origPort == targetPort
    }

    public static func sanitizedRedirectRequest(from originalRequest: URLRequest?, to newRequest: URLRequest) -> URLRequest? {
        guard shouldAllowRedirect(from: originalRequest?.url, to: newRequest.url) else { return nil }
        var sanitized = newRequest
        sanitized.setValue(nil, forHTTPHeaderField: "X-API-Key")
        sanitized.setValue(nil, forHTTPHeaderField: "Authorization")
        return sanitized
    }

    public func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(
            Self.sanitizedRedirectRequest(from: task.originalRequest ?? task.currentRequest, to: request)
        )
    }
}

/// 线程安全内存 Key 缓存槽（P1-22）：避免每次心跳/轮询触发 Keychain IPC。
public final class APIKeyCache: @unchecked Sendable {
    private let lock = NSLock()
    private var cached: String?

    public init(_ initial: String? = nil) { self.cached = initial }

    public func get() -> String? {
        lock.lock(); defer { lock.unlock() }
        return cached
    }

    public func set(_ value: String?) {
        lock.lock(); defer { lock.unlock() }
        cached = value
    }
}

/// 端点：GET /api/v1/health（免鉴权）、GET /api/auth、POST /api/v1/ingest、GET /api/v1/jobs/:id。
public final class APIClient: @unchecked Sendable {
    private struct IngestBody: Encodable {
        let event_id: String
        let kind: String
        let value: String
        let captured_at: String
    }

    public var baseURLProvider: @Sendable () -> URL?
    public var apiKeyProvider: @Sendable () -> String?

    private let session: URLSession
    private let redirectDelegate: SafeRedirectDelegate?
    private let ownsSession: Bool

    public init(
        baseURLProvider: @escaping @Sendable () -> URL?,
        apiKeyProvider: @escaping @Sendable () -> String?,
        session: URLSession? = nil
    ) {
        self.baseURLProvider = baseURLProvider
        self.apiKeyProvider = apiKeyProvider
        if let session {
            self.session = session
            self.redirectDelegate = nil
            self.ownsSession = false
        } else {
            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForRequest = 20
            config.timeoutIntervalForResource = 40
            config.waitsForConnectivity = false
            config.httpAdditionalHeaders = ["User-Agent": "QBNASMacAgent/\(AgentVersion.string)"]
            let delegate = SafeRedirectDelegate()
            self.redirectDelegate = delegate
            self.session = URLSession(configuration: config, delegate: delegate, delegateQueue: nil)
            self.ownsSession = true
        }
    }

    public func invalidate() {
        if ownsSession { session.finishTasksAndInvalidate() }
    }

    private func send(
        path: String,
        method: String = "GET",
        body: Data? = nil,
        server: URL? = nil,
        includeAuth: Bool = true
    ) async throws -> Data {
        guard let base = server ?? baseURLProvider() else { throw APIError.offline("NAS 地址无效") }
        var req = URLRequest(url: path.isEmpty ? base : base.appendingPathComponent(path))
        req.httpMethod = method
        if includeAuth, let key = apiKeyProvider(), !key.isEmpty {
            req.setValue(key, forHTTPHeaderField: "X-API-Key")
        }
        if let body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: req)
        } catch {
            throw APIError.offline(describe(error))
        }
        guard let http = response as? HTTPURLResponse else {
            throw APIError.badResponse("没有 HTTP 响应")
        }
        if http.statusCode == 401 { throw APIError.unauthorized }
        if http.statusCode == 403 { throw APIError.forbidden(Self.safeErrorCode(from: data)) }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError.http(http.statusCode, Self.safeErrorCode(from: data))
        }
        return data
    }

    private static func safeErrorCode(from data: Data) -> String {
        struct ErrorPayload: Decodable { let code: String? }
        guard let raw = (try? JSONDecoder().decode(ErrorPayload.self, from: data))?.code else { return "" }
        let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty, cleaned.count <= 48,
              cleaned.range(of: "^[A-Za-z0-9_.-]+$", options: .regularExpression) != nil else {
            return ""
        }
        return cleaned
    }

    public func health() async throws -> HealthInfo {
        var lastError: APIError = .offline("未知错误")
        for path in ["api/v1/health", "api/health"] {
            do {
                // 免鉴权健康端点绝不附带 X-API-Key（P1-18）
                let data = try await send(path: path, includeAuth: false)
                guard let info = try? JSONDecoder().decode(HealthInfo.self, from: data) else {
                    throw APIError.badResponse("健康响应不是有效 JSON")
                }
                if info.ok { return info }
                throw APIError.badResponse("health ok=false")
            } catch let error as APIError {
                lastError = error
                if case .unauthorized = error { throw error }
                if case .forbidden = error { throw error }
            } catch {
                lastError = .offline(describe(error))
            }
        }
        throw lastError
    }

    public func authStatus(server: URL? = nil) async throws -> AuthStatusInfo {
        let data = try await send(path: "api/auth", server: server, includeAuth: true)
        guard let info = try? JSONDecoder().decode(AuthStatusInfo.self, from: data) else {
            throw APIError.badResponse("鉴权状态响应无效")
        }
        return info
    }

    public func ingest(_ entry: QueueEntry, server: URL? = nil) async throws -> IngestResponse {
        let body = try JSONEncoder().encode(
            IngestBody(event_id: entry.id, kind: entry.kind.rawValue, value: entry.value, captured_at: entry.capturedAt)
        )
        let data = try await send(path: "api/v1/ingest", method: "POST", body: body, server: server, includeAuth: true)
        guard let decoded = try? JSONDecoder().decode(IngestResponse.self, from: data) else {
            throw APIError.badResponse("响应不是 JSON")
        }
        return decoded
    }

    public func job(_ id: String, server: URL? = nil) async throws -> JobResponse {
        guard !id.isEmpty, id.count <= 128,
              id.range(of: "^[A-Za-z0-9_-]+$", options: .regularExpression) != nil else {
            throw APIError.badResponse("任务编号无效")
        }
        let data = try await send(path: "api/v1/jobs/\(id)", server: server, includeAuth: true)
        guard let raw = try? JSONDecoder().decode(RawJobPayload.self, from: data),
              raw.job_id == id,
              let status = raw.status,
              ["queued", "running", "done", "error"].contains(status) else {
            throw APIError.badResponse("任务响应无效")
        }
        return JobResponse(
            id: id,
            status: status,
            found: max(0, raw.found ?? 0),
            submitted: max(0, raw.submitted ?? 0),
            submissionUnknown: raw.submission_unknown ?? true,
            hasErrors: !(raw.errors ?? []).isEmpty,
            reason: raw.reason ?? ""
        )
    }

    private func describe(_ error: Error) -> String {
        if let urlError = error as? URLError {
            switch urlError.code {
            case .cannotConnectToHost, .cannotFindHost, .networkConnectionLost: return "服务没开或地址不对"
            case .timedOut: return "超时"
            case .notConnectedToInternet: return "网络断开"
            case .appTransportSecurityRequiresSecureConnection: return "被 ATS 拦下（公网请使用 HTTPS）"
            default: return urlError.localizedDescription
            }
        }
        return error.localizedDescription
    }
}

public enum AgentVersion {
    public static var string: String {
        let short = (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "1.0.0"
        let build = (Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String) ?? "1"
        return "\(short)(\(build))"
    }
}
