import Foundation
import Darwin

/// 配置：地址、暂停状态放 UserDefaults；API Key 只放钥匙串。
/// 支持环境变量覆盖，仅用于自动化验收与排障，正常双击启动不会用到。
/// 提供无歧义别名 `AgentSettings`，避免 `import SwiftUI` 时与 `SwiftUI.Settings` 命名冲突。
public typealias AgentSettings = Settings

public struct Settings: @unchecked Sendable {
    public static let defaultBaseURL = "http://192.168.20.193:8899"

    public let defaults: UserDefaults
    public let environment: [String: String]

    public init(defaults: UserDefaults = .standard, environment: [String: String] = ProcessInfo.processInfo.environment) {
        self.defaults = defaults
        self.environment = environment
    }

    // MARK: - 支持目录

    public var supportDir: URL {
        if let override = environment["QBNAS_AGENT_HOME"], !override.isEmpty {
            return URL(fileURLWithPath: override, isDirectory: true)
        }
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Application Support")
        return base.appendingPathComponent("QBNASMacAgent", isDirectory: true)
    }

    // MARK: - 地址校验与默认协议（P1-18 / P2-12）

    /// 判断主机名/IP 是否属于局域网或本机：局域网默认补 http://，公网域名默认补 https://（遵循 ATS）。
    public static func isLocalOrPrivateHost(_ rawHost: String) -> Bool {
        let host = rawHost.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            .trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        if host.isEmpty { return false }
        if host == "localhost" || host == "localhost." || host.hasSuffix(".local") || host.hasSuffix(".lan") || host.hasSuffix(".home.arpa") || host.hasSuffix(".internal") {
            return true
        }
        // 单标签局域网主机名（如 nas、fnos）
        if !host.contains(".") && !host.contains(":") {
            return true
        }
        // IPv4 检查：loopback / RFC1918 / link-local / CGNAT
        let octets = host.split(separator: ".").compactMap { Int($0) }
        if octets.count == 4 && octets.allSatisfy({ (0...255).contains($0) }) {
            let a = octets[0], b = octets[1]
            if a == 127 || a == 10 { return true }
            if a == 172 && (16...31).contains(b) { return true }
            if a == 192 && b == 168 { return true }
            if a == 169 && b == 254 { return true }
            if a == 100 && (64...127).contains(b) { return true }
            return false
        }
        // IPv6 检查：仅对合法 IPv6 字面量使用 inet_pton 解析，避免误伤 fc2.com / fdroid.org 等域名
        let ipv6Candidate = host.split(separator: "%", maxSplits: 1).first.map(String.init) ?? host
        var addr6 = in6_addr()
        if ipv6Candidate.withCString({ inet_pton(AF_INET6, $0, &addr6) }) == 1 {
            let bytes = withUnsafeBytes(of: &addr6) { Array($0) }
            let isLoopback = bytes[0..<15].allSatisfy { $0 == 0 } && bytes[15] == 1
            let isUnspecified = bytes.allSatisfy { $0 == 0 }
            let isLinkLocal = bytes[0] == 0xfe && (bytes[1] & 0xc0) == 0x80
            let isULA = (bytes[0] & 0xfe) == 0xfc
            if isLoopback || isUnspecified || isLinkLocal || isULA {
                return true
            }
            let isIPv4Mapped = bytes[0..<10].allSatisfy { $0 == 0 } && bytes[10] == 0xff && bytes[11] == 0xff
            if isIPv4Mapped {
                let a = Int(bytes[12]), b = Int(bytes[13])
                if a == 127 || a == 10 { return true }
                if a == 172 && (16...31).contains(b) { return true }
                if a == 192 && b == 168 { return true }
                if a == 169 && b == 254 { return true }
                if a == 100 && (64...127).contains(b) { return true }
            }
            return false
        }
        return false
    }

    /// 归一化并严格校验 NAS 地址：
    /// - 仅接受 http / https 协议且必须包含有效 host；
    /// - 严格禁止 userinfo（用户名/密码），防止凭据落入 UserDefaults、日志或诊断；
    /// - 未写协议时，局域网/私网默认补 http://，公网域名默认补 https://。
    public static func normalizedBaseURL(from raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              !trimmed.contains(where: { $0.isWhitespace || $0.isNewline }) else { return nil }

        let candidate: String
        if trimmed.contains("://") {
            candidate = trimmed
        } else {
            let hostPart = trimmed.split(separator: "/", maxSplits: 1).first.map(String.init) ?? trimmed
            // 若含 @（userinfo），按原样交给 URLComponents 拒绝
            if hostPart.contains("@") { return nil }
            let probeHost: String
            if hostPart.hasPrefix("["), let end = hostPart.firstIndex(of: "]") {
                probeHost = String(hostPart[hostPart.index(after: hostPart.startIndex)..<end])
            } else {
                probeHost = hostPart.split(separator: ":", maxSplits: 1).first.map(String.init) ?? hostPart
            }
            let scheme = isLocalOrPrivateHost(probeHost) ? "http" : "https"
            candidate = "\(scheme)://\(trimmed)"
        }

        guard let components = URLComponents(string: candidate),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              components.user == nil,
              components.password == nil,
              let host = components.host,
              !host.isEmpty else {
            return nil
        }
        return components.url
    }

    public var baseURLString: String {
        if let override = environment["QBNAS_BASE_URL"], !override.isEmpty { return override }
        return defaults.string(forKey: "baseURL") ?? Settings.defaultBaseURL
    }

    public var baseURL: URL? {
        Settings.normalizedBaseURL(from: baseURLString)
    }

    @discardableResult
    public func setBaseURL(_ value: String) -> Bool {
        guard let normalized = Settings.normalizedBaseURL(from: value) else { return false }
        defaults.set(normalized.absoluteString, forKey: "baseURL")
        return true
    }

    // MARK: - 暂停

    public var paused: Bool {
        get {
            if let override = environment["QBNAS_PAUSED"], !override.isEmpty {
                return override == "1" || override.lowercased() == "true"
            }
            return defaults.bool(forKey: "paused")
        }
        nonmutating set { defaults.set(newValue, forKey: "paused") }
    }

    // MARK: - Key

    /// 单次读取 API Key 及其来源描述，避免重复钥匙串 IPC 查询。
    public func resolveAPIKey() -> (key: String?, sourceDescription: String) {
        if let override = environment["QBNAS_API_KEY"], !override.isEmpty {
            let trimmed = override.trimmingCharacters(in: .whitespacesAndNewlines)
            return (trimmed.isEmpty ? nil : trimmed, "环境变量（仅验收用）")
        }
        switch Keychain.readResult() {
        case .found(let secret):
            let trimmed = secret.trimmingCharacters(in: .whitespacesAndNewlines)
            return (trimmed.isEmpty ? nil : trimmed, "钥匙串")
        case .notFound:
            return (nil, "未设置")
        case .error(let status):
            return (nil, "钥匙串异常（\(status)）")
        }
    }

    /// 来源优先级：显式环境变量（测试/应急）> 钥匙串。
    public var apiKey: String? {
        resolveAPIKey().key
    }

    public var keySourceDescription: String {
        resolveAPIKey().sourceDescription
    }

    public func storeAPIKey(_ value: String) throws {
        try Keychain.write(value.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    @discardableResult
    public func clearAPIKey() -> Bool {
        Keychain.delete() == errSecSuccess
    }

    public var version: String {
        (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "1.0.0"
    }
}
