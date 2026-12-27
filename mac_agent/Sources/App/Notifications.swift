import AppKit
import UserNotifications
import Combine
#if canImport(QBNASCore)
import QBNASCore
#endif

/// 系统授权只由用户动作申请；Core 只提供固定目的地，不提供可执行 URL。
@MainActor
final class AgentNotifications: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    @Published private(set) var statusText = "系统通知：正在读取权限…"
    @Published private(set) var lastResult = ""
    @Published private(set) var requestingAuthorization = false
    @Published private(set) var testing = false
    @Published private(set) var authorization: UNAuthorizationStatus?

    var onOpenDestination: (@MainActor (String) -> Void)?
    var onError: (@MainActor (String) -> Void)?
    private let center = UNUserNotificationCenter.current()

    override init() {
        super.init()
        center.delegate = self
    }

    var canRequestAuthorization: Bool {
        authorization == .notDetermined && !requestingAuthorization
    }

    nonisolated private static func fetchNotificationStatus() async -> (UNAuthorizationStatus, Bool) {
        await withCheckedContinuation { continuation in
            UNUserNotificationCenter.current().getNotificationSettings { settings in
                continuation.resume(returning: (settings.authorizationStatus, settings.alertSetting == .enabled))
            }
        }
    }

    nonisolated private static func addNotificationRequest(for notice: AgentNotice) async -> (String, Int)? {
        let content = UNMutableNotificationContent()
        content.title = notice.title
        content.body = notice.body
        content.userInfo = ["destination": notice.destination]
        content.sound = nil
        let request = UNNotificationRequest(identifier: notice.id, content: content, trigger: nil)
        return await withCheckedContinuation { continuation in
            UNUserNotificationCenter.current().add(request) { error in
                let errInfo = error.map { (($0 as NSError).domain, ($0 as NSError).code) }
                continuation.resume(returning: errInfo)
            }
        }
    }

    func refreshAsync() async {
        let (authStatus, alertEnabled) = await Self.fetchNotificationStatus()
        self.authorization = authStatus
        switch authStatus {
        case .notDetermined:
            self.statusText = "系统通知：尚未授权（不会自动申请）"
        case .denied:
            self.statusText = "系统通知：已拒绝，请在系统设置中开启"
        case .authorized:
            self.statusText = alertEnabled
                ? "系统通知：已授权（显示受专注模式等设置影响）"
                : "系统通知：已授权，但横幅/提醒未开启"
        case .provisional:
            self.statusText = "系统通知：临时授权（可能仅在通知中心显示）"
        @unknown default:
            self.statusText = "系统通知：未知授权状态"
        }
    }

    func refresh() {
        Task { @MainActor [weak self] in
            await self?.refreshAsync()
        }
    }

    func requestAuthorization() {
        guard !requestingAuthorization else { return }
        requestingAuthorization = true
        // 仅由「允许系统通知」按钮调用，不请求声音，也不在启动或投递时弹授权框。
        center.requestAuthorization(options: [.alert]) { [weak self] _, error in
            let errInfo = error.map { (($0 as NSError).domain, ($0 as NSError).code) }
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.requestingAuthorization = false
                if let errInfo {
                    self.recordError("申请通知权限失败", domain: errInfo.0, code: errInfo.1)
                } else {
                    self.lastResult = "授权状态已更新；授权不代表每条通知都会显示。"
                }
                await self.refreshAsync()
            }
        }
    }

    func send(_ notice: AgentNotice) {
        enqueue(notice)
    }

    func sendTest() {
        guard !testing else { return }
        testing = true
        lastResult = "正在提交测试通知…"
        enqueue(AgentNotice(id: "test-\(UUID().uuidString)", title: "QBNAS 通知测试",
                            body: "这是一条安全测试通知，不包含剪贴板内容。点击打开代理设置。",
                            destination: "settings")) { [weak self] in
            self?.testing = false
        }
    }

    private func enqueue(_ notice: AgentNotice, completion: (@MainActor @Sendable () -> Void)? = nil) {
        guard Self.safeDestination(notice.destination) != nil else {
            lastResult = "未发送：通知目的地无效。"
            completion?()
            return
        }
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.refreshAsync()
            guard self.authorization == .authorized || self.authorization == .provisional else {
                self.lastResult = self.authorization == .denied
                    ? "未发送：系统通知已被拒绝，请打开通知系统设置。"
                    : "未发送：尚未获得系统通知授权，请先点击「允许系统通知」。"
                completion?()
                return
            }
            if let errInfo = await Self.addNotificationRequest(for: notice) {
                self.recordError("提交系统通知失败", domain: errInfo.0, code: errInfo.1)
            } else {
                self.lastResult = "已提交系统通知队列；不代表已显示，请检查通知中心及专注模式。"
            }
            completion?()
        }
    }

    private func recordError(_ message: String, domain: String, code: Int) {
        // 不记录标题、正文、userInfo 或系统错误的任意附加内容。
        lastResult = "\(message)（\(domain) / \(code)）。"
        onError?(lastResult)
    }

    func openSystemSettings() {
        let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension")!
        if !NSWorkspace.shared.open(url) {
            lastResult = "无法打开系统设置，请手动前往「系统设置 → 通知 → QBNAS 剪贴板代理」。"
        }
    }

    nonisolated static func safeDestination(_ value: String) -> String? {
        value == "settings" || value == "center" ? value : nil
    }

    nonisolated static func validatedCenterURL(_ url: URL?) -> URL? {
        guard let url, let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = url.host, !host.isEmpty,
              url.user == nil, url.password == nil else { return nil }
        return url
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            willPresent notification: UNNotification,
                                            withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list])
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            didReceive response: UNNotificationResponse,
                                            withCompletionHandler completionHandler: @escaping () -> Void) {
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier,
              let raw = response.notification.request.content.userInfo["destination"] as? String,
              let destination = Self.safeDestination(raw) else {
            completionHandler()
            return
        }
        // 打开失败时 UI 可能弹模态提示，不让系统完成回调等待用户关闭提示。
        completionHandler()
        Task { @MainActor [weak self] in
            self?.onOpenDestination?(destination)
        }
    }
}
