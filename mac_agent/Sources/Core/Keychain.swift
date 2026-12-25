import Foundation
import Security

/// 三态钥匙串读取结果：明确区分「未设置」（errSecItemNotFound）与真实钥匙串故障（其他 OSStatus）。
public enum KeychainReadResult: Equatable, Sendable {
    case found(String)
    case notFound
    case error(OSStatus)

    public var value: String? {
        if case .found(let secret) = self { return secret }
        return nil
    }

    public var isUsable: Bool {
        if case .error = self { return false }
        return true
    }
}

/// API Key 只放在钥匙串里，不写文件、不进日志。
/// 签名与钥匙串边界（P1-22）：
/// - 本地 ad-hoc / 自签名构建使用登录钥匙串（kSecUseDataProtectionKeychain = false），避免无 Team ID / entitlements 触发 -34018；
/// - 正式 Developer ID 分发带 keychain-access-groups 时通过编译条件 QBNAS_DATA_PROTECTION_KEYCHAIN 切换至 Data Protection Keychain。
public enum Keychain {
    public static let service = "com.qbnas.macagent"
    public static let account = "apiKey"

    public enum Failure: Error, Sendable {
        case status(OSStatus)
        public var message: String {
            switch self {
            case .status(let code):
                let text = (SecCopyErrorMessageString(code, nil) as String?) ?? "代码 \(code)"
                return "钥匙串访问失败：\(text)"
            }
        }
    }

    private static func baseQuery() -> [String: Any] {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        #if QBNAS_DATA_PROTECTION_KEYCHAIN
        query[kSecUseDataProtectionKeychain as String] = true
        #else
        query[kSecUseDataProtectionKeychain as String] = false
        #endif
        return query
    }

    public static func readResult() -> KeychainReadResult {
        var query = baseQuery()
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &out)
        if status == errSecItemNotFound {
            return .notFound
        }
        guard status == errSecSuccess else {
            return .error(status)
        }
        guard let data = out as? Data,
              let value = String(data: data, encoding: .utf8),
              !value.isEmpty else {
            return .notFound
        }
        return .found(value)
    }

    public static func read() -> String? {
        readResult().value
    }

    /// 先 SecItemUpdate，遇 errSecItemNotFound 再 SecItemAdd，消除读后写 TOCTOU 竞态。
    public static func write(_ value: String) throws {
        let data = Data(value.utf8)
        let query = baseQuery()
        let updateStatus = SecItemUpdate(
            query as CFDictionary,
            [kSecValueData as String: data] as CFDictionary
        )
        if updateStatus == errSecSuccess {
            return
        }
        if updateStatus != errSecItemNotFound {
            throw Failure.status(updateStatus)
        }
        var add = query
        add[kSecValueData as String] = data
        add[kSecAttrLabel as String] = "QBNAS 剪贴板代理 · API Key"
        #if QBNAS_DATA_PROTECTION_KEYCHAIN
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        #else
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock
        #endif
        let addStatus = SecItemAdd(add as CFDictionary, nil)
        if addStatus != errSecSuccess {
            throw Failure.status(addStatus)
        }
    }

    /// 校验删除结果：仅 errSecSuccess / errSecItemNotFound 视为成功，其余返回 OSStatus 错误。
    @discardableResult
    public static func delete() -> OSStatus {
        let status = SecItemDelete(baseQuery() as CFDictionary)
        return status == errSecItemNotFound ? errSecSuccess : status
    }

    public static func hasKey() -> Bool {
        if case .found = readResult() { return true }
        return false
    }
}
