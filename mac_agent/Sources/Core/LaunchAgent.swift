import Darwin
import Foundation
import ServiceManagement

/// 基于 macOS 13+ 原生 ServiceManagement（SMAppService.agent）管理后台代理：
/// 内嵌 Contents/Library/LaunchAgents/com.qbnas.macagent.plist，保留 KeepAlive 崩溃自启，
/// 彻底消灭向 ~/Library/LaunchAgents 手写 plist 与主线程阻塞 launchctl。
public struct LaunchAgent {
    public static let label = "com.qbnas.macagent"
    public static let plistName = "com.qbnas.macagent.plist"
    public static let agentFlag = "--launchd-agent"
    public static let registerFlag = "--register-login-item"

    public struct Paths: Sendable {
        public let home: URL
        public init(home: URL = URL(fileURLWithPath: NSHomeDirectory())) { self.home = home }
        public var legacyAgentsDir: URL { home.appendingPathComponent("Library/LaunchAgents", isDirectory: true) }
        public var legacyPlist: URL { legacyAgentsDir.appendingPathComponent(LaunchAgent.plistName) }
        public var appsDir: URL { home.appendingPathComponent("Applications", isDirectory: true) }
        public var app: URL { appsDir.appendingPathComponent("NAS 剪贴板代理.app", isDirectory: true) }
        public var binary: URL { app.appendingPathComponent("Contents/MacOS/QBNASAgent") }
        public var supportDir: URL {
            home.appendingPathComponent("Library/Application Support/QBNASMacAgent", isDirectory: true)
        }
    }

    public static var paths: Paths {
        #if DEBUG
        let env = ProcessInfo.processInfo.environment
        if let root = env["QBNAS_INSTALL_ROOT"], !root.isEmpty {
            return Paths(home: URL(fileURLWithPath: root, isDirectory: true))
        }
        #endif
        return Paths()
    }

    public static var usesFakeRoot: Bool {
        #if DEBUG
        let env = ProcessInfo.processInfo.environment
        return !(env["QBNAS_INSTALL_ROOT"] ?? "").isEmpty
        #else
        return false
        #endif
    }

    /// 嵌入式 LaunchAgent plist 声明（供测试与构建一致性校验）。
    public static func embeddedPlistObject() -> [String: Any] {
        [
            "Label": label,
            "BundleProgram": "Contents/MacOS/QBNASAgent",
            "ProgramArguments": ["Contents/MacOS/QBNASAgent", agentFlag],
            "RunAtLoad": true,
            // 崩溃（非 0 退出）会被拉起；菜单里「退出」正常退出（0）不会拉起。
            "KeepAlive": ["SuccessfulExit": false],
            "ThrottleInterval": 10,
            "ProcessType": "Interactive",
            "LimitLoadToSessionType": "Aqua",
            "AssociatedBundleIdentifiers": [label],
        ]
    }

    /// 精确判断当前进程是否由 launchd LaunchAgent 托管：
    /// 绝不判断 XPC_SERVICE_NAME 非空（Finder 双击打开的 GUI App 同样带有 application.<bundle>.<inode>）。
    public static func isManagedByLaunchd(
        arguments: [String] = CommandLine.arguments,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        if arguments.contains(agentFlag) { return true }
        return environment["XPC_SERVICE_NAME"] == label
    }

    public static var service: SMAppService {
        SMAppService.agent(plistName: plistName)
    }

    public static var status: SMAppService.Status {
        guard !usesFakeRoot else { return .notRegistered }
        return service.status
    }

    public static var isEnabled: Bool {
        status == .enabled
    }

    public static var requiresApproval: Bool {
        status == .requiresApproval
    }

    /// 老用户升级一次性清理旧版 ~/Library/LaunchAgents/com.qbnas.macagent.plist，避免同 Label 冲突。
    public static func cleanupLegacyUserPlist(paths: Paths = LaunchAgent.paths) {
        let plist = paths.legacyPlist
        guard FileManager.default.fileExists(atPath: plist.path) else { return }
        if !usesFakeRoot {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            process.arguments = ["bootout", "gui/\(getuid())/\(label)"]
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            let done = DispatchSemaphore(value: 0)
            process.terminationHandler = { _ in done.signal() }
            do {
                try process.run()
            } catch {
                process.terminationHandler = nil
                NSLog("[LaunchAgent] failed to spawn launchctl bootout: %@", String(describing: error))
                try? FileManager.default.removeItem(at: plist)
                return
            }
            if done.wait(timeout: .now() + 5.0) == .timedOut {
                process.terminate()
                if done.wait(timeout: .now() + 1.0) == .timedOut && process.isRunning {
                    kill(process.processIdentifier, SIGKILL)
                    _ = done.wait(timeout: .now() + 1.0)
                }
            }
        }
        try? FileManager.default.removeItem(at: plist)
    }

    @discardableResult
    public static func register() throws -> SMAppService.Status {
        cleanupLegacyUserPlist()
        guard !usesFakeRoot else { return .enabled }
        try service.register()
        return service.status
    }

    public static func unregister() {
        cleanupLegacyUserPlist()
        guard !usesFakeRoot else { return }
        try? service.unregister()
    }

    public static func openLoginItemsSettings() {
        SMAppService.openSystemSettingsLoginItems()
    }
}
