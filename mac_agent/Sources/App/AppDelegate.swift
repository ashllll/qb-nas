import AppKit
import Darwin
import SwiftUI
#if canImport(QBNASCore)
import QBNASCore
#endif

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let settings: AgentSettings
    private let instanceLock: InstanceLock
    private let shouldRegisterLoginItem: Bool

    private var log: AgentLog!
    private var store: QueueStore!
    private var keyCache: APIKeyCache!
    private var client: APIClient!
    private var core: AgentCore!
    private var notifications: AgentNotifications!
    private var statusItem: NSStatusItem!

    private var settingsWindow: NSWindow?
    private var selfCheckWindow: NSWindow?
    private var selfCheckModel: SelfCheckModel?
    private var installWindow: NSWindow?
    private var loginGuidanceWindow: NSWindow?
    private weak var activeNotificationItem: NSMenuItem?
    private weak var activeNotificationMenu: NSMenu?
    private var snapshot = AgentSnapshot()
    private var isDrainingTermination = false
    private var readyToTerminateNow = false
    private var isUninstalling = false

    init(settings: AgentSettings = AgentSettings(), instanceLock: InstanceLock, shouldRegisterLoginItem: Bool = false) {
        self.settings = settings
        self.instanceLock = instanceLock
        self.shouldRegisterLoginItem = shouldRegisterLoginItem
        super.init()
    }

    // MARK: - 生命周期

    func applicationDidFinishLaunching(_ notification: Notification) {
        log = AgentLog(dir: settings.supportDir)
        store = QueueStore(dir: settings.supportDir)
        keyCache = APIKeyCache(settings.apiKey)
        let currentSettings = settings
        let sharedCache = keyCache!
        client = APIClient(
            baseURLProvider: { currentSettings.baseURL },
            apiKeyProvider: { sharedCache.get() }
        )
        core = AgentCore(
            settings: settings,
            store: store,
            client: client,
            log: log,
            keyCache: sharedCache
        )

        if shouldRegisterLoginItem, Installer.isInstalled, !LaunchAgent.isManagedByLaunchd() {
            Task { @MainActor [weak self] in
                guard let self else { return }
                let outcome = await self.registerLoginItemAndHandOffIfEnabled(
                    restartCoreIfKept: false,
                    presentGuidanceInline: false
                )
                if outcome == .enabled {
                    return
                }
                self.finishLaunchingUI()
                if outcome == .requiresApproval {
                    LaunchAgent.openLoginItemsSettings()
                    self.showLoginGuidanceWindow(
                        title: "请在系统设置中允许后台启动",
                        message: "请在「系统设置 → 通用 → 登录项」中允许 QBNAS 剪贴板代理在后台运行。"
                    )
                } else if outcome == .failed {
                    self.showLoginGuidanceWindow(
                        title: "没能启用登录项",
                        message: "可以稍后在菜单中重新开启「登录时启动」。"
                    )
                }
            }
            return
        }

        finishLaunchingUI()
    }

    private func finishLaunchingUI() {
        if Installer.isInstalled {
            LaunchAgent.cleanupLegacyUserPlist()
        }

        notifications = AgentNotifications()
        notifications.onOpenDestination = { [weak self] destination in
            switch destination {
            case "settings": self?.showSettings()
            case "center": self?.openCenter()
            default: break
            }
        }
        notifications.onError = { [weak self] message in self?.log.warn(message) }
        notifications.refresh()
        setUpStatusItem()

        let activeCore = core!
        let pasteboard = SystemPasteboard()
        Task { [weak self] in
            await activeCore.attach(pasteboard: pasteboard)
            await activeCore.setHandlers(
                onSnapshot: { [weak self] snapshot in self?.apply(snapshot) },
                onCapture: { [weak self] item in self?.flashCapture(item) },
                onNotice: { [weak self] notice in self?.notifications.send(notice) }
            )
            await activeCore.start()
        }

        let resolvedKey = settings.resolveAPIKey()
        log.info("UI 启动 · 已安装=\(Installer.isInstalled) · 登录项=\(LaunchAgent.isEnabled) · key=\(resolvedKey.sourceDescription)")

        if !Installer.isInstalled {
            showInstallPrompt()
        } else if resolvedKey.key == nil, !UserDefaults.standard.bool(forKey: "didPromptKey") {
            UserDefaults.standard.set(true, forKey: "didPromptKey")
            showSettings()
        }
    }

    private func drainBeforeImmediateExit() async {
        readyToTerminateNow = true
        client?.invalidate()
        store?.close()
        await log?.shutdown()
        instanceLock.release()
    }

    private func finishHandoffTermination() async {
        client?.invalidate()
        store?.close()
        await log?.shutdown()
        instanceLock.release()
        readyToTerminateNow = true
        if isDrainingTermination {
            finishTerminationReply()
        } else {
            NSApp.terminate(nil)
        }
    }

    /// 无竞态移交协议：注册 SMAppService.agent 前先停止 AgentCore（排空 SQLite 与在途任务）再释放 flock；
    /// 若注册后 status == .enabled 则立即退出交由 launchd 托管唯一实例；
    /// 否则重新加锁并按需恢复 AgentCore，在需要用户批准时打开登录项设置。
    @discardableResult
    private func registerLoginItemAndHandOffIfEnabled(
        restartCoreIfKept: Bool,
        presentGuidanceInline: Bool = true
    ) async -> LoginItemOutcome {
        if let activeCore = core {
            await activeCore.stop()
        }
        instanceLock.release()
        do {
            let status = try LaunchAgent.register()
            if status == .enabled {
                log.info("登录项已启用，交由 launchd 托管唯一实例")
                await drainBeforeImmediateExit()
                exit(0)
            }
            guard await instanceLock.acquireAsync(retryFor: 1.0) else {
                await drainBeforeImmediateExit()
                exit(0)
            }
            if restartCoreIfKept, let activeCore = core {
                await activeCore.start()
            }
            if status == .requiresApproval {
                log.info("登录项等待系统设置批准")
                if presentGuidanceInline {
                    LaunchAgent.openLoginItemsSettings()
                    showLoginGuidanceWindow(
                        title: "请在系统设置中允许后台启动",
                        message: "请在「系统设置 → 通用 → 登录项」中允许 QBNAS 剪贴板代理在后台运行。"
                    )
                }
                return .requiresApproval
            }
            return .failed
        } catch {
            log.warn("注册登录项失败：\(error.localizedDescription)")
            guard await instanceLock.acquireAsync(retryFor: 1.0) else {
                await drainBeforeImmediateExit()
                exit(0)
            }
            if restartCoreIfKept, let activeCore = core {
                await activeCore.start()
            }
            if presentGuidanceInline {
                showSimpleAlert(
                    title: "没能启用登录项",
                    message: "可以稍后在菜单中重新开启「登录时启动」。错误：\(error.localizedDescription)"
                )
            }
            return .failed
        }
    }

    private var terminationReplied = false

    private func finishTerminationReply() {
        readyToTerminateNow = true
        guard !terminationReplied else { return }
        terminationReplied = true
        instanceLock.release()
        NSApp.reply(toApplicationShouldTerminate: true)
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if readyToTerminateNow {
            instanceLock.release()
            return .terminateNow
        }
        if isDrainingTermination || isUninstalling {
            isDrainingTermination = true
            return .terminateLater
        }
        guard let activeCore = core else {
            readyToTerminateNow = true
            instanceLock.release()
            return .terminateNow
        }
        isDrainingTermination = true
        Task { @MainActor [weak self] in
            await activeCore.stop()
            self?.client?.invalidate()
            self?.store?.close()
            await self?.log?.shutdown()
            self?.finishTerminationReply()
        }
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(2))
            self?.finishTerminationReply()
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        instanceLock.release()
    }

    // MARK: - 菜单栏

    private func setUpStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.image = StatusIcon.image(for: .offline)
        statusItem.button?.imagePosition = .imageOnly
        statusItem.button?.toolTip = "QBNAS 剪贴板代理"
        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        statusItem.menu = menu
    }

    private func apply(_ snapshot: AgentSnapshot) {
        self.snapshot = snapshot
        statusItem.button?.image = StatusIcon.image(for: visual(for: snapshot))
        statusItem.button?.toolTip = "QBNAS · \(MenuBuilder.statusText(snapshot))"
        if selfCheckWindow?.isVisible == true {
            selfCheckModel?.reload()
        }
    }

    private func visual(for snapshot: AgentSnapshot) -> StatusIcon.Visual {
        if snapshot.keyRejected { return .keyRejected }
        if snapshot.accessDenied { return .accessDenied }
        if !snapshot.keyConfigured { return .keyMissing }
        if snapshot.paused { return .paused }
        return snapshot.online ? .online : .offline
    }

    private func flashCapture(_ item: ClipItem) {
        _ = item
        statusItem.button?.image = StatusIcon.image(for: visual(for: snapshot))
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let notificationItem = NSMenuItem(title: notifications.statusText, action: nil, keyEquivalent: "")
        let notificationMenu = NSMenu()
        notificationMenu.autoenablesItems = false
        notificationItem.submenu = notificationMenu
        menu.addItem(notificationItem)
        populateNotificationMenu(notificationMenu)
        activeNotificationItem = notificationItem
        activeNotificationMenu = notificationMenu
        Task { @MainActor [weak self] in
            await self?.notifications.refreshAsync()
            guard let self, let menu = self.activeNotificationMenu else { return }
            self.activeNotificationItem?.title = self.notifications.statusText
            self.populateNotificationMenu(menu)
        }
        menu.addItem(.separator())
        let sections = MenuBuilder.build(snapshot: snapshot,
                                         launchAtLogin: LaunchAgent.isEnabled,
                                         installed: Installer.isInstalled)
        for (index, section) in sections.enumerated() {
            if index > 0, !section.rows.isEmpty {
                menu.addItem(.separator())
            }
            for row in section.rows where row.kind != .separator {
                menu.addItem(menuItem(for: row))
            }
        }
    }

    private func populateNotificationMenu(_ menu: NSMenu) {
        menu.removeAllItems()
        let allow = NSMenuItem(title: "允许系统通知", action: #selector(allowNotifications), keyEquivalent: "")
        allow.target = self
        allow.isEnabled = notifications.canRequestAuthorization
        menu.addItem(allow)
        let test = NSMenuItem(title: "发送测试通知", action: #selector(sendTestNotification), keyEquivalent: "")
        test.target = self
        test.isEnabled = !notifications.testing
        menu.addItem(test)
        let settingsItem = NSMenuItem(title: "打开通知系统设置…", action: #selector(openNotificationSettings), keyEquivalent: "")
        settingsItem.target = self
        menu.addItem(settingsItem)
        if !notifications.lastResult.isEmpty {
            menu.addItem(.separator())
            let result = NSMenuItem(title: notifications.lastResult, action: nil, keyEquivalent: "")
            result.isEnabled = false
            menu.addItem(result)
        }
    }

    @objc private func allowNotifications() { notifications.requestAuthorization() }

    @objc private func sendTestNotification() {
        showSettings()
        notifications.sendTest()
    }

    @objc private func openNotificationSettings() { notifications.openSystemSettings() }

    private func menuItem(for row: MenuRow) -> NSMenuItem {
        let item = NSMenuItem(title: row.title,
                              action: row.action == nil ? nil : #selector(handleAction(_:)),
                              keyEquivalent: "")
        item.target = self
        item.isEnabled = row.enabled
        if let action = row.action { item.representedObject = action.rawValue }
        if let checked = row.checked {
            item.state = checked ? NSControl.StateValue.on : NSControl.StateValue.off
        }
        switch row.kind {
        case .header:
            item.attributedTitle = NSAttributedString(string: row.title, attributes: [
                .font: NSFont.systemFont(ofSize: 12, weight: .semibold),
                .foregroundColor: NSColor.labelColor,
            ])
        case .info:
            item.attributedTitle = NSAttributedString(string: row.title, attributes: [
                .font: NSFont.systemFont(ofSize: 12, weight: .regular),
                .foregroundColor: NSColor.secondaryLabelColor,
            ])
        default:
            break
        }
        return item
    }

    @objc private func handleAction(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String, let action = MenuAction(rawValue: raw) else { return }
        switch action {
        case .togglePause:
            let nextPaused = !snapshot.paused
            log.info(nextPaused ? "菜单：暂停监视" : "菜单：继续监视")
            let activeCore = core!
            Task { await activeCore.setPaused(nextPaused) }
        case .retryNow:
            let activeCore = core!
            Task { await activeCore.retryNow() }
        case .openNAS:
            openCenter()
        case .openSettings:
            showSettings()
        case .toggleLoginItem:
            toggleLoginItem()
        case .selfCheck:
            showSelfCheck()
        case .install:
            showInstallPrompt()
        case .about:
            showAbout()
        case .uninstall:
            confirmUninstall()
        case .quit:
            NSApp.terminate(nil)
        }
    }

    // MARK: - 登录项与窗口复用辅助

    private func registerManagedLoginItem(showAlert: Bool = false) -> LoginItemOutcome {
        do {
            let status = try LaunchAgent.register()
            log.info("登录项注册结果：\(status.rawValue)")
            if status == .enabled { return .enabled }
            if status == .requiresApproval {
                LaunchAgent.openLoginItemsSettings()
                return .requiresApproval
            }
            return .failed
        } catch {
            if showAlert {
                showSimpleAlert(title: "没能启用登录项", message: "错误：\(error.localizedDescription)")
            }
            return .failed
        }
    }

    private func makeWindow<V: View>(
        title: String,
        rootView: V,
        resizable: Bool = false,
        size: NSSize? = nil
    ) -> NSWindow {
        let hosting = NSHostingController(rootView: rootView)
        let window = NSWindow(contentViewController: hosting)
        window.title = title
        window.styleMask = resizable ? [.titled, .closable, .resizable] : [.titled, .closable]
        window.isReleasedWhenClosed = false
        if let size { window.setContentSize(size) }
        window.center()
        return window
    }

    private func toggleLoginItem() {
        guard Installer.isInstalled else {
            showInstallPrompt()
            return
        }
        if LaunchAgent.isEnabled {
            LaunchAgent.unregister()
            log.info("登录项已移除")
        } else if LaunchAgent.requiresApproval {
            log.info("登录项等待系统批准，打开登录项设置引导开启")
            LaunchAgent.openLoginItemsSettings()
            showLoginGuidanceWindow(
                title: "请在系统设置中允许后台启动",
                message: "登录项已提交，请在「系统设置 → 通用 → 登录项」中打开允许开关。"
            )
        } else if LaunchAgent.isManagedByLaunchd() {
            _ = registerManagedLoginItem(showAlert: true)
        } else {
            Task { @MainActor [weak self] in
                await self?.registerLoginItemAndHandOffIfEnabled(restartCoreIfKept: true)
            }
        }
    }

    // MARK: - 窗口

    private func openCenter() {
        guard let url = AgentNotifications.validatedCenterURL(settings.baseURL) else {
            showSimpleAlert(title: "无法打开 NAS 页面", message: "请在代理设置中填写有效的 HTTP(S) 地址，不要在地址中包含用户名或密码。")
            return
        }
        if !NSWorkspace.shared.open(url) {
            showSimpleAlert(title: "无法打开 NAS 页面", message: "系统未能打开浏览器，请检查默认浏览器设置。")
        }
    }

    private func showSettings() {
        notifications.refresh()
        if settingsWindow == nil {
            let model = SettingsModel(settings: settings,
                                      launchAtLogin: LaunchAgent.isEnabled,
                                      installed: Installer.isInstalled)
            model.onSaved = { [weak self] in
                guard let self, let activeCore = self.core else { return }
                Task { await activeCore.reloadSettings() }
                self.log.info("设置已保存 · 地址 \(Redact.urlSummary(self.settings.baseURLString)) · key \(self.settings.keySourceDescription)")
            }
            model.onToggleLogin = { [weak self] want in
                guard let self else { return .failed }
                if !want {
                    LaunchAgent.unregister()
                    return .disabled
                }
                guard Installer.isInstalled else { self.showInstallPrompt(); return .failed }
                if LaunchAgent.isManagedByLaunchd() {
                    return self.registerManagedLoginItem()
                }
                return await self.registerLoginItemAndHandOffIfEnabled(restartCoreIfKept: true)
            }
            settingsWindow = makeWindow(
                title: "QBNAS 剪贴板代理 · 设置",
                rootView: SettingsView(model: model, notifications: notifications)
            )
        }
        NSApp.activate(ignoringOtherApps: true)
        settingsWindow?.makeKeyAndOrderFront(nil)
        (settingsWindow?.contentViewController as? NSHostingController<SettingsView>)?.rootView.model.reloadFromDisk()
    }

    private func showSelfCheck() {
        if selfCheckWindow == nil {
            let model = SelfCheckModel(snapshotProvider: { [weak self] in self?.snapshot ?? AgentSnapshot() },
                                       settings: settings,
                                       log: log)
            selfCheckModel = model
            selfCheckWindow = makeWindow(
                title: "自检与日志",
                rootView: SelfCheckView(model: model),
                resizable: true,
                size: NSSize(width: 560, height: 460)
            )
        }
        selfCheckModel?.reload()
        NSApp.activate(ignoringOtherApps: true)
        selfCheckWindow?.makeKeyAndOrderFront(nil)
    }

    private func showInstallPrompt() {
        let model = InstallViewModel(installed: Installer.isInstalled,
                                     targetPath: Installer.installTargetDescription,
                                     onInstall: { [weak self] in
            guard let self else { return }
            do {
                try Installer.installAppBundle()
                self.log.info("已原子安装到 \(Installer.paths.app.path)")
                self.installWindow?.close()
                self.installWindow = nil
                if Installer.isInstalled {
                    Task { @MainActor [weak self] in
                        await self?.registerLoginItemAndHandOffIfEnabled(restartCoreIfKept: true)
                    }
                    return
                }
                // 未安装临时副本绝不自行调用 SMAppService.register()：先停核心再放锁，再唤起已安装副本带 --register-login-item 注册并退出。
                let activeCore = self.core!
                let currentPID = ProcessInfo.processInfo.processIdentifier
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    await activeCore.stop()
                    self.instanceLock.release()
                    let config = NSWorkspace.OpenConfiguration()
                    config.arguments = [LaunchAgent.registerFlag]
                    config.activates = false
                    config.createsNewApplicationInstance = true
                    NSWorkspace.shared.openApplication(at: Installer.paths.app, configuration: config) { runningApp, error in
                        let handoffFailure: String?
                        if let err = error {
                            handoffFailure = err.localizedDescription
                        } else if runningApp == nil || runningApp?.processIdentifier == currentPID {
                            handoffFailure = "系统未拉起独立新进程"
                        } else {
                            handoffFailure = nil
                        }
                        Task { @MainActor [weak self] in
                            guard let self else { return }
                            if let handoffFailure {
                                self.log.warn("启动已安装副本失败：\(handoffFailure)")
                                guard await self.instanceLock.acquireAsync(retryFor: 1.0) else {
                                    await self.finishHandoffTermination()
                                    return
                                }
                                await activeCore.start()
                                self.showSimpleAlert(
                                    title: "没能启动已安装版本",
                                    message: "已安装到「应用程序」，但自动启动独立新进程失败，请手动打开。错误：\(handoffFailure)"
                                )
                            } else {
                                await self.finishHandoffTermination()
                            }
                        }
                    }
                }
            } catch {
                self.showSimpleAlert(title: "安装没成功", message: "\(error)")
            }
        }, onLater: { [weak self] in
            self?.installWindow?.close()
            self?.installWindow = nil
        })
        if installWindow == nil {
            installWindow = makeWindow(
                title: "安装 QBNAS 剪贴板代理",
                rootView: InstallView(model: model)
            )
        }
        NSApp.activate(ignoringOtherApps: true)
        installWindow?.makeKeyAndOrderFront(nil)
    }

    private func showAbout() {
        let loginState: String
        switch LaunchAgent.status {
        case .enabled: loginState = "已开启"
        case .requiresApproval: loginState = "等待系统设置批准"
        default: loginState = "未开启"
        }
        let info = """
        QBNAS 剪贴板代理 \(AgentVersion.string)

        只读剪贴板文本，只认 magnet: 和 http(s)://，
        交给 NAS 入库；不在本地保存剪贴板全文。

        地址：\(Redact.urlSummary(settings.baseURLString))
        API Key：\(settings.keySourceDescription)
        登录项：\(loginState)
        安装位置：\(Installer.currentBundle.path)
        """
        showSimpleAlert(title: "关于", message: info)
    }

    private func confirmUninstall() {
        let alert = NSAlert()
        alert.messageText = "卸载 QBNAS 剪贴板代理？"
        alert.informativeText = "会移除这个 app（移至废纸篓）、登录项、本地队列和钥匙串里的 API Key。NAS 上的资源库和下载不受影响。"
        alert.addButton(withTitle: "卸载")
        alert.addButton(withTitle: "取消")
        alert.alertStyle = .warning
        NSApp.activate(ignoringOtherApps: true)
        if alert.runModal() == .alertFirstButtonReturn {
            log.info("开始卸载")
            let activeCore = core!
            let bundleToRecycle = Installer.currentBundle
            let shouldRecycle = Installer.isInstalledPath(bundleToRecycle)
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.isUninstalling = true
                signal(SIGTERM, SIG_IGN)
                await activeCore.shutdown()
                self.client?.invalidate()
                self.store?.close()
                await self.log?.shutdown()
                self.instanceLock.release()
                Installer.uninstallCore(unregisterLaunchAgent: false)
                if shouldRecycle {
                    NSWorkspace.shared.recycle([bundleToRecycle]) { _, _ in
                        Task { @MainActor [weak self] in
                            LaunchAgent.unregister()
                            guard let self else {
                                NSApp.terminate(nil)
                                return
                            }
                            self.finishUninstallExit()
                        }
                    }
                } else {
                    LaunchAgent.unregister()
                    self.finishUninstallExit()
                }
            }
        }
    }

    private func finishUninstallExit() {
        readyToTerminateNow = true
        if isDrainingTermination {
            finishTerminationReply()
        } else {
            NSApp.terminate(nil)
        }
    }

    private func showLoginGuidanceWindow(title: String, message: String) {
        loginGuidanceWindow?.close()
        let model = LoginGuidanceModel(
            title: title,
            message: message,
            onOpenSettings: { LaunchAgent.openLoginItemsSettings() },
            onClose: { [weak self] in
                self?.loginGuidanceWindow?.close()
                self?.loginGuidanceWindow = nil
            }
        )
        let window = makeWindow(title: title, rootView: LoginGuidanceView(model: model))
        loginGuidanceWindow = window
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private func showSimpleAlert(title: String, message: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }
}

@MainActor
private final class LoginGuidanceModel: ObservableObject {
    let title: String
    let message: String
    let onOpenSettings: @MainActor () -> Void
    let onClose: @MainActor () -> Void

    init(
        title: String,
        message: String,
        onOpenSettings: @escaping @MainActor () -> Void,
        onClose: @escaping @MainActor () -> Void
    ) {
        self.title = title
        self.message = message
        self.onOpenSettings = onOpenSettings
        self.onClose = onClose
    }
}

private struct LoginGuidanceView: View {
    @ObservedObject var model: LoginGuidanceModel

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(model.title)
                .font(.headline)
            Text(model.message)
                .font(.callout)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 10) {
                Button("打开登录项设置…") { model.onOpenSettings() }
                    .keyboardShortcut(.defaultAction)
                Button("好") { model.onClose() }
                Spacer()
            }
        }
        .padding(20)
        .frame(width: 420)
    }
}
