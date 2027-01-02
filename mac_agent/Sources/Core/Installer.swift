import Foundation

/// 安装与核心卸载（纯 Foundation，无 AppKit 依赖，零 Shell 脚本拼接）：
/// - 安装：同目录临时拷贝 + FileManager.replaceItemAt 原子替换，绝不先删旧版再拷；
///   未安装临时副本绝不自行调 SMAppService.register()，由启动后的已安装副本带 --register-login-item 注册。
/// - 卸载：先 unregister SMAppService + 清理遗留用户 plist + 删支持目录 + 清钥匙串；
///   App 本体移至废纸篓由 Sources/App 层调用 NSWorkspace.shared.recycle 执行。
public enum Installer {
    public static var paths: LaunchAgent.Paths { LaunchAgent.paths }
    public static var currentBundle: URL { Bundle.main.bundleURL }

    /// 精确比对已安装路径（兼容 ~/Applications 与 /Applications，杜绝前缀误判 .app.bak）。
    public static func isInstalledPath(_ bundleURL: URL, paths: LaunchAgent.Paths = Installer.paths) -> Bool {
        let current = bundleURL.standardizedFileURL.path
        let userTarget = paths.app.standardizedFileURL.path
        let systemTarget = "/Applications/NAS 剪贴板代理.app"
        return current == userTarget || current == systemTarget
    }

    public static var isInstalled: Bool {
        isInstalledPath(currentBundle)
    }

    public static var installTargetDescription: String { paths.app.path }

    public enum InstallError: Error, Sendable {
        case copyFailed(String)
        case replaceFailed(String)
        case registerFailed(String)
    }

    /// 原子安装或升级：只把当前 .app 安全替换到 ~/Applications，不在此处注册临时路径的 SMAppService。
    public static func installAppBundle(
        source: URL = currentBundle,
        paths: LaunchAgent.Paths = Installer.paths
    ) throws {
        let target = paths.app
        if source.standardizedFileURL.path == target.standardizedFileURL.path {
            return
        }
        let fm = FileManager.default
        try fm.createDirectory(at: paths.appsDir, withIntermediateDirectories: true)
        try fm.createDirectory(
            at: paths.supportDir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )

        let staging = paths.appsDir.appendingPathComponent(".NAS 剪贴板代理.staging-\(UUID().uuidString).app")
        defer { try? fm.removeItem(at: staging) }
        do {
            try fm.copyItem(at: source, to: staging)
        } catch {
            throw InstallError.copyFailed(error.localizedDescription)
        }

        // 拷贝成功后、覆盖前再摘除旧服务注册，避免拷贝失败把原有登录项拆掉；
        // 若替换阶段抛错且旧 .app 仍在原地，则尽力恢复原有登录项注册。
        let shouldRestoreRegistration = fm.fileExists(atPath: target.path)
            && (LaunchAgent.isEnabled || LaunchAgent.requiresApproval)
        LaunchAgent.unregister()

        do {
            if fm.fileExists(atPath: target.path) {
                _ = try fm.replaceItemAt(target, withItemAt: staging)
            } else {
                try fm.moveItem(at: staging, to: target)
            }
        } catch {
            if shouldRestoreRegistration, fm.fileExists(atPath: target.path) {
                _ = try? LaunchAgent.register()
            }
            throw InstallError.replaceFailed(error.localizedDescription)
        }
    }

    /// 清理代理在 UserDefaults 中保存的偏好键（不碰钥匙串与登录项，便于单测复用）。
    public static func clearUserDefaults(_ defaults: UserDefaults = .standard) {
        for key in ["baseURL", "paused", "didPromptKey"] {
            defaults.removeObject(forKey: key)
        }
    }

    /// 纯 Foundation 卸载核心：先清理钥匙串、偏好设置、遗留 plist 与支持目录，最后按需注销登录项。
    /// 若由 launchd 托管的 UI 进程执行卸载，应传 `unregisterLaunchAgent: false`，
    /// 待 `NSWorkspace.shared.recycle` 完成后再最后调用 `LaunchAgent.unregister()`，
    /// 避免提前注销触发 launchd 发送 SIGTERM 中断后续清理与移入废纸篓。
    public static func uninstallCore(
        paths: LaunchAgent.Paths = Installer.paths,
        defaults: UserDefaults = .standard,
        unregisterLaunchAgent: Bool = true,
        deleteKeychain: Bool = true
    ) {
        if deleteKeychain {
            Keychain.delete()
        }
        clearUserDefaults(defaults)
        LaunchAgent.cleanupLegacyUserPlist(paths: paths)
        try? FileManager.default.removeItem(at: paths.supportDir)
        if unregisterLaunchAgent {
            LaunchAgent.unregister()
        }
    }
}
