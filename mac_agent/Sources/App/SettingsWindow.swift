import SwiftUI
import AppKit
#if canImport(QBNASCore)
import QBNASCore
#endif

enum LoginItemOutcome: Sendable {
    case enabled
    case disabled
    case requiresApproval
    case failed
}

@MainActor
final class SettingsModel: ObservableObject {
    @Published var address: String
    @Published var key: String = ""
    @Published var message: String = ""
    @Published var messageIsError = false
    @Published var testing = false
    @Published var launchAtLogin: Bool
    @Published var keySource: String

    let installed: Bool
    let supportPath: String
    let version: String
    private let settings: AgentSettings
    var onSaved: (@MainActor () -> Void)?
    var onToggleLogin: (@MainActor @Sendable (Bool) async -> LoginItemOutcome)?

    init(settings: AgentSettings, launchAtLogin: Bool, installed: Bool) {
        self.settings = settings
        self.address = settings.baseURLString
        self.launchAtLogin = launchAtLogin
        self.installed = installed
        self.keySource = settings.keySourceDescription
        self.supportPath = settings.supportDir.path
        self.version = AgentVersion.string
    }

    func reloadFromDisk() {
        address = settings.baseURLString
        keySource = settings.keySourceDescription
        launchAtLogin = LaunchAgent.isEnabled
    }

    func save() {
        let trimmedAddress = address.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let normalizedURL = AgentSettings.normalizedBaseURL(from: trimmedAddress) else {
            message = "请输入有效的 HTTP(S) 地址，且不要包含用户名、密码、查询参数或片段。"
            messageIsError = true
            return
        }
        address = normalizedURL.absoluteString
        _ = settings.setBaseURL(normalizedURL.absoluteString)
        if !key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            do {
                try settings.storeAPIKey(key)
                key = ""
                message = "已保存。API Key 存进钥匙串了。"
                messageIsError = false
            } catch {
                message = "地址已保存，但 API Key 没写进钥匙串：\(error)"
                messageIsError = true
            }
        } else {
            message = "已保存。"
            messageIsError = false
        }
        keySource = settings.keySourceDescription
        onSaved?()
    }

    func testConnection() {
        guard let targetURL = AgentSettings.normalizedBaseURL(from: address) else {
            message = "请输入有效的 HTTP(S) 地址，且不要包含用户名、密码、查询参数或片段。"
            messageIsError = true
            return
        }
        testing = true
        message = "正在连接并验证写权限…"
        messageIsError = false
        let typedKey = key.trimmingCharacters(in: .whitespacesAndNewlines)
        let storedKey = settings.apiKey
        let effectiveKey = typedKey.isEmpty ? storedKey : typedKey
        Task {
            let client = APIClient(
                baseURLProvider: { targetURL },
                apiKeyProvider: { effectiveKey }
            )
            defer { client.invalidate() }
            do {
                let info = try await client.health()
                let auth = try await client.authStatus(server: targetURL)
                var text = "连接成功 · NAS \(info.version ?? "版本未报")"
                if let qbit = info.qbitOK { text += " · 下载中心\(qbit ? "在线" : "未连接")" }
                if let crawler = info.crawlerOK { text += " · 取页 \(crawler ? "就绪" : "未就绪")" }
                let writable = auth.isWritableOrValidKey
                let hasEffectiveKey = !(effectiveKey?.isEmpty ?? true)
                let keyInvalid = auth.key == "invalid"
                let readyForAgent = writable && hasEffectiveKey && !keyInvalid
                if keyInvalid && writable {
                    text += " · 局域网当前允许写入，但所填 API Key 与 NAS 不匹配（切换 strict 模式将失败）"
                } else if readyForAgent {
                    text += auth.key == "valid" ? " · API Key 有效" : " · 局域网可写（已带 Key）"
                } else if writable {
                    text += " · NAS 局域网可写，但 Mac 代理自动上报仍需填写 API Key"
                } else {
                    text += " · 但写权限未通过（API Key 缺失或错误，仅可只读）"
                }
                await MainActor.run {
                    self.message = text
                    self.messageIsError = !readyForAgent
                    self.testing = false
                }
            } catch {
                let text = (error as? APIError)?.shortDescription ?? error.localizedDescription
                await MainActor.run {
                    self.message = "连不上或鉴权失败：\(text)"
                    self.messageIsError = true
                    self.testing = false
                }
            }
        }
    }

    func setLaunchAtLogin(_ want: Bool) {
        guard let onToggleLogin else { return }
        Task { @MainActor [weak self] in
            guard let self else { return }
            let outcome = await onToggleLogin(want)
            switch outcome {
            case .enabled:
                self.launchAtLogin = true
                self.message = "已开启登录时启动。"
                self.messageIsError = false
            case .disabled:
                self.launchAtLogin = false
                self.message = "已关闭登录时启动。"
                self.messageIsError = false
            case .requiresApproval:
                self.launchAtLogin = false
                self.message = "已提交登录项，请在「系统设置 → 通用 → 登录项」中允许后台启动。"
                self.messageIsError = false
            case .failed:
                self.launchAtLogin = LaunchAgent.isEnabled
                if want {
                    self.message = "没能写入登录项"
                    self.messageIsError = true
                }
            }
        }
    }

    func clearKey() {
        let ok = settings.clearAPIKey()
        keySource = settings.keySourceDescription
        message = ok ? "钥匙串里的 Key 已删除。" : "未能删除钥匙串里的 Key，请检查系统钥匙串权限。"
        messageIsError = !ok
        onSaved?()
    }

    func openNASPage() {
        guard let normalized = AgentSettings.normalizedBaseURL(from: address),
              let url = AgentNotifications.validatedCenterURL(normalized) else {
            message = "请输入有效的 HTTP(S) 地址，不要在地址中包含用户名或密码。"
            messageIsError = true
            return
        }
        if !NSWorkspace.shared.open(url) {
            message = "系统未能打开浏览器，请检查默认浏览器设置。"
            messageIsError = true
        }
    }
}

struct SettingsView: View {
    @ObservedObject var model: SettingsModel
    var notifications: AgentNotifications? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("连接 NAS")
                .font(.headline)
            Text("NAS 上跑着常驻采集服务。这里只填地址和 API Key，代理自己会排队、补发。")
                .font(.callout)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            VStack(alignment: .leading, spacing: 6) {
                Text("地址").font(.caption).foregroundStyle(.secondary)
                TextField("http://192.168.20.193:8899", text: $model.address)
                    .textFieldStyle(.roundedBorder)
            }

            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Text("API Key").font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Text("来源：\(model.keySource)").font(.caption2).foregroundStyle(.tertiary)
                }
                SecureField("留空表示不修改", text: $model.key)
                    .textFieldStyle(.roundedBorder)
                HStack(spacing: 10) {
                    Button("清除钥匙串里的 Key") { model.clearKey() }
                        .buttonStyle(.link)
                        .font(.caption)
                    Spacer()
                }
            }

            Toggle("登录时启动（只加这一个登录项）", isOn: Binding(
                get: { model.launchAtLogin },
                set: { model.setLaunchAtLogin($0) }))
                .disabled(!model.installed)

            HStack(spacing: 10) {
                Button(model.testing ? "正在测试…" : "测试连接") { model.testConnection() }
                    .disabled(model.testing)
                Button("保存") { model.save() }
                    .keyboardShortcut(.defaultAction)
                Button("打开 NAS 页面") { model.openNASPage() }
                Spacer()
            }

            if !model.message.isEmpty {
                Text(model.message)
                    .font(.callout)
                    .foregroundStyle(model.messageIsError ? Color.red : Color.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            if let notifications {
                Divider()
                NotificationSettingsView(notifications: notifications)
            }

            Spacer(minLength: 0)
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: "lock.shield")
                    .foregroundStyle(.tertiary)
                Text("只读剪贴板文本；不读浏览器和窗口标题，不要辅助功能权限；剪贴板全文不落盘，日志里只有哈希前缀和域名。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Divider()
            Text("版本 \(model.version) · 数据目录 \(model.supportPath)")
                .font(.caption2)
                .foregroundStyle(.tertiary)
                .lineLimit(1)
                .truncationMode(.middle)
        }
        .padding(20)
        .frame(width: 460, height: notifications == nil ? 430 : 600)
    }
}

private struct NotificationSettingsView: View {
    @ObservedObject var notifications: AgentNotifications

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(notifications.statusText)
                .font(.callout)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Button("允许系统通知") { notifications.requestAuthorization() }
                    .disabled(!notifications.canRequestAuthorization)
                Button(notifications.testing ? "正在提交…" : "发送测试通知") { notifications.sendTest() }
                    .disabled(notifications.testing)
                Button("通知系统设置…") { notifications.openSystemSettings() }
            }
            Text(notifications.lastResult.isEmpty
                 ? "默认无声；测试不读取剪贴板。系统仍可能因专注模式或通知样式而不显示横幅。"
                 : notifications.lastResult)
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .onAppear { notifications.refresh() }
    }
}
