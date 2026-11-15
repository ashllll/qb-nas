import AppKit
import UserNotifications
import Combine

/// 系统授权只由用户动作申请；Core 只提供固定目的地，不提供可执行 URL。
final class AgentNotifications: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    @Published private(set) var statusText = "系统通知：正在读取权限…"
    @Published private(set) var lastResult = ""
    @Published private(set) var requestingAuthorization = false
    @Published private(set) var testing = false
    @Published private(set) var authorization: UNAuthorizationStatus?

    var onOpenDestination: ((String) -> Void)?
    var onError: ((String) -> Void)?
    private let center = UNUserNotificationCenter.current()

    override init() {
        super.init()
        center.delegate = self
    }

    var canRequestAuthorization: Bool {
        authorization == .notDetermined && !requestingAuthorization
    }

    func refresh(completion: (() -> Void)? = nil) {
        center.getNotificationSettings { [weak self] settings in
            DispatchQueue.main.async {
                guard let self else { return }
                self.authorization = settings.authorizationStatus
                switch settings.authorizationStatus {
                case .notDetermined:
                    self.statusText = "系统通知：尚未授权（不会自动申请）"
                case .denied:
                    self.statusText = "系统通知：已拒绝，请在系统设置中开启"
                case .authorized:
                    self.statusText = settings.alertSetting == .enabled
                        ? "系统通知：已授权（显示受专注模式等设置影响）"
                        : "系统通知：已授权，但横幅/提醒未开启"
                case .provisional:
                    self.statusText = "系统通知：临时授权（可能仅在通知中心显示）"
                @unknown default:
                    self.statusText = "系统通知：未知授权状态"
                }
                completion?()
            }
        }
    }

    func requestAuthorization() {
        guard !requestingAuthorization else { return }
        requestingAuthorization = true
        // 仅由「允许系统通知」按钮调用，不请求声音，也不在启动或投递时弹授权框。
        center.requestAuthorization(options: [.alert]) { [weak self] _, error in
            DispatchQueue.main.async {
                guard let self else { return }
                self.requestingAuthorization = false
                if let error {
                    self.recordError("申请通知权限失败", error: error)
                } else {
                    self.lastResult = "授权状态已更新；授权不代表每条通知都会显示。"
                }
                self.refresh()
            }
        }
    }

    func send(_ notice: AgentNotice) {
        DispatchQueue.main.async { [weak self] in
            self?.enqueue(notice)
        }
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

    private func enqueue(_ notice: AgentNotice, completion: (() -> Void)? = nil) {
        guard Self.safeDestination(notice.destination) != nil else {
            lastResult = "未发送：通知目的地无效。"
            completion?()
            return
        }
        refresh { [weak self] in
            guard let self else { return }
            guard self.authorization == .authorized || self.authorization == .provisional else {
                self.lastResult = self.authorization == .denied
                    ? "未发送：系统通知已被拒绝，请打开通知系统设置。"
                    : "未发送：尚未获得系统通知授权，请先点击「允许系统通知」。"
                completion?()
                return
            }
            let content = UNMutableNotificationContent()
            content.title = notice.title
            content.body = notice.body
            content.userInfo = ["destination": notice.destination]
            content.sound = nil
            let request = UNNotificationRequest(identifier: notice.id, content: content, trigger: nil)
            self.center.add(request) { [weak self] error in
                DispatchQueue.main.async {
                    guard let self else { return }
                    if let error {
                        self.recordError("提交系统通知失败", error: error)
                    } else {
                        self.lastResult = "已提交系统通知队列；不代表已显示，请检查通知中心及专注模式。"
                    }
                    completion?()
                }
            }
        }
    }

    private func recordError(_ message: String, error: Error) {
        let error = error as NSError
        // 不记录标题、正文、userInfo 或系统错误的任意附加内容。
        lastResult = "\(message)（\(error.domain) / \(error.code)）。"
        onError?(lastResult)
    }

    func openSystemSettings() {
        let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension")!
        if !NSWorkspace.shared.open(url) {
            lastResult = "无法打开系统设置，请手动前往「系统设置 → 通知 → QBNAS 剪贴板代理」。"
        }
    }

    static func safeDestination(_ value: String) -> String? {
        value == "settings" || value == "center" ? value : nil
    }

    static func validatedCenterURL(_ url: URL?) -> URL? {
        guard let url, let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = url.host, !host.isEmpty,
              url.user == nil, url.password == nil else { return nil }
        return url
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier,
              let raw = response.notification.request.content.userInfo["destination"] as? String,
              let destination = Self.safeDestination(raw) else {
            completionHandler()
            return
        }
        DispatchQueue.main.async { [weak self] in
            // 打开失败时 UI 可能弹模态提示，不让系统完成回调等待用户关闭提示。
            completionHandler()
            self?.onOpenDestination?(destination)
        }
    }
}

#if NOTIFICATION_POLICY_CHECK
// swiftc -D NOTIFICATION_POLICY_CHECK Sources/Core/*.swift Sources/App/Notifications.swift -o /tmp/qbnas-notification-policy && /tmp/qbnas-notification-policy
@main
private enum NotificationPolicyCheck {
    static func main() {
        assert(AgentNotifications.safeDestination("settings") == "settings")
        assert(AgentNotifications.safeDestination("center") == "center")
        for value in ["", "https://example.com", "file:///tmp/a", "Settings"] {
            assert(AgentNotifications.safeDestination(value) == nil)
        }
        for value in ["http://127.0.0.1:8899", "https://example.com/center", "HTTP://example.com"] {
            assert(AgentNotifications.validatedCenterURL(URL(string: value)) != nil)
        }
        for value in ["file:///tmp/a", "javascript:alert(1)", "https:///", "https://user:secret@example.com"] {
            assert(AgentNotifications.validatedCenterURL(URL(string: value)) == nil)
        }
        assert(AgentNotifications.validatedCenterURL(nil) == nil)
        print("notification destination/URL policy checks passed")
    }
}
#endif
