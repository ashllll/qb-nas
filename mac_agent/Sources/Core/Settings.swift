import Foundation
import Darwin
import Security

/// 配置：地址、暂停状态放 UserDefaults；API Key 只放钥匙串。
/// 支持环境变量覆盖，仅用于自动化验收与排障，正常双击启动不会用到。
/// 提供无歧义别名 `AgentSettings`，避免 `import SwiftUI` 时与 `SwiftUI.Settings` 命名冲突。
public typealias AgentSettings = Settings

public struct Settings: @unchecked Sendable {
    public static let defaultBaseURL = ""

    public let defaults: UserDefaults
    public let environment: [String: String]

    public init(defaults: UserDefaults = .standard, environment: [String: String] = ProcessInfo.processInfo.environment) {
        self.defaults = defaults
        self.environment = environment
    }

    // MARK: - 支持目录与安全权限

    public static func ensurePrivateDirectory(_ dir: URL) {
        try? FileManager.default.createDirectory(
            at: dir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
    }

    public var supportDir: URL {
        if let override = environment["QBNAS_AGENT_HOME"], !override.isEmpty {
            return URL(fileURLWithPath: override, isDirectory: true)
        }
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Application Support")
        return base.appendingPathComponent("QBNASMacAgent", isDirectory: true)
    }

    // MARK: - 地址校验与默认协议（P1-18 / P2-12）

    private static func isPrivateIPv4(_ a: Int, _ b: Int) -> Bool {
        a == 127 || a == 10
            || (a == 172 && (16...31).contains(b))
            || (a == 192 && b == 168)
            || (a == 169 && b == 254)
            || (a == 100 && (64...127).contains(b))
    }

    /// 将 IPv6 字面量中未转义的裸 zone ID 分隔符 `%`（非 `%25`）编码为 `%25`（RFC 6874），兼容 URLComponents。
    public static func encodeIPv6ZonePercent(
        _ literal: String,
        preserveExistingEncodedPrefix: Bool = true
    ) -> String {
        guard let pctIndex = literal.firstIndex(of: "%") else { return literal }
        let prefix = literal[..<pctIndex]
        let afterPct = literal[literal.index(after: pctIndex)...]
        guard !afterPct.isEmpty else { return literal }
        if preserveExistingEncodedPrefix,
           afterPct.hasPrefix("25"),
           afterPct.count > 2 {
            let zoneTail = afterPct[afterPct.index(afterPct.startIndex, offsetBy: 2)...]
            let validZoneChars = zoneTail.allSatisfy {
                $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "." || $0 == "_" || $0 == "-")
            }
            if validZoneChars && !zoneTail.contains("%") {
                return literal
            }
        }
        return "\(prefix)%25\(afterPct)"
    }

    private static func isBareIPv6Literal(_ authority: String) -> Bool {
        guard !authority.isEmpty,
              !authority.hasPrefix("["),
              !authority.contains("]"),
              !authority.contains("@") else { return false }
        let parts = authority.split(separator: "%", maxSplits: 1, omittingEmptySubsequences: false)
        let addrPart = String(parts[0])
        if parts.count == 2 {
            let zonePart = parts[1]
            guard !zonePart.isEmpty,
                  zonePart.allSatisfy({
                      $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "." || $0 == "_" || $0 == "-")
                  }) else {
                return false
            }
        }
        guard addrPart.filter({ $0 == ":" }).count >= 2 else { return false }
        var addr6 = in6_addr()
        return addrPart.withCString { inet_pton(AF_INET6, $0, &addr6) } == 1
    }

    /// 判断主机名/IP 是否属于局域网或本机：局域网默认补 http://，公网域名默认补 https://（遵循 ATS）。
    public static func isLocalOrPrivateHost(_ rawHost: String) -> Bool {
        var host = rawHost.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            .trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        while host.hasSuffix(".") {
            host.removeLast()
        }
        if host.isEmpty { return false }
        if host == "localhost"
            || host.hasSuffix(".local") || host.hasSuffix(".lan")
            || host.hasSuffix(".home.arpa") || host.hasSuffix(".internal") {
            return true
        }
        if !host.contains(".") && !host.contains(":") { return true }
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        if parts.count == 4 {
            let octets = parts.compactMap { Int($0) }
            if octets.count == 4 && octets.allSatisfy({ (0...255).contains($0) }) {
                return isPrivateIPv4(octets[0], octets[1])
            }
        }
        let ipv6Candidate = host.split(separator: "%", maxSplits: 1).first.map(String.init) ?? host
        var addr6 = in6_addr()
        if ipv6Candidate.withCString({ inet_pton(AF_INET6, $0, &addr6) }) == 1 {
            let bytes = withUnsafeBytes(of: &addr6) { Array($0) }
            let isLoopback = bytes[0..<15].allSatisfy { $0 == 0 } && bytes[15] == 1
            let isUnspecified = bytes.allSatisfy { $0 == 0 }
            let isLinkLocal = bytes[0] == 0xfe && (bytes[1] & 0xc0) == 0x80
            let isULA = (bytes[0] & 0xfe) == 0xfc
            if isLoopback || isUnspecified || isLinkLocal || isULA { return true }
            let isIPv4Mapped = bytes[0..<10].allSatisfy { $0 == 0 } && bytes[10] == 0xff && bytes[11] == 0xff
            return isIPv4Mapped && isPrivateIPv4(Int(bytes[12]), Int(bytes[13]))
        }
        return false
    }

    public static func normalizedBaseURL(from raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              !trimmed.contains(where: { $0.isWhitespace || $0.isNewline }) else { return nil }

        let schemePrefix: String?
        let remainder: Substring
        if let schemeRange = trimmed.range(of: "://"),
           !trimmed[..<schemeRange.lowerBound].contains(where: { $0 == "/" || $0 == "?" || $0 == "#" }) {
            let rawScheme = trimmed[..<schemeRange.lowerBound]
            guard !rawScheme.isEmpty else { return nil }
            schemePrefix = "\(rawScheme)://"
            remainder = trimmed[schemeRange.upperBound...]
        } else {
            schemePrefix = nil
            remainder = trimmed[...]
        }

        let splitIdx = remainder.firstIndex(where: { $0 == "/" || $0 == "?" || $0 == "#" }) ?? remainder.endIndex
        var authority = String(remainder[..<splitIdx])
        let suffix = String(remainder[splitIdx...])

        if authority.isEmpty || authority.contains("@") { return nil }

        if isBareIPv6Literal(authority) {
            authority = "[\(encodeIPv6ZonePercent(authority))]"
        } else if authority.hasPrefix("["), let closeIdx = authority.firstIndex(of: "]") {
            let inside = String(authority[authority.index(after: authority.startIndex)..<closeIdx])
            let afterBracket = String(authority[authority.index(after: closeIdx)...])
            authority = "[\(encodeIPv6ZonePercent(inside))]\(afterBracket)"
        }

        let candidate: String
        if let schemePrefix {
            candidate = "\(schemePrefix)\(authority)\(suffix)"
        } else {
            let probeHost: String
            if authority.hasPrefix("["), let end = authority.firstIndex(of: "]") {
                probeHost = String(authority[authority.index(after: authority.startIndex)..<end])
            } else {
                probeHost = authority.split(separator: ":", maxSplits: 1).first.map(String.init) ?? authority
            }
            candidate = "\(isLocalOrPrivateHost(probeHost) ? "http" : "https")://\(authority)\(suffix)"
        }

        guard let components = URLComponents(string: candidate),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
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

    public var baseURL: URL? { Settings.normalizedBaseURL(from: baseURLString) }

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

    public var apiKey: String? { resolveAPIKey().key }
    public var keySourceDescription: String { resolveAPIKey().sourceDescription }

    public func storeAPIKey(_ value: String) throws {
        try Keychain.write(value.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    @discardableResult
    public func clearAPIKey() -> Bool {
        Keychain.delete() == errSecSuccess
    }
}
