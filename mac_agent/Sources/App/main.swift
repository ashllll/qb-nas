import AppKit
import Foundation
#if canImport(QBNASCore)
import QBNASCore
#endif

let arguments = CommandLine.arguments

#if DEBUG
if arguments.contains("--install-check") {
    InstallCheck.run()
}
#endif

// 先解析 supportDir（支持 QBNAS_AGENT_HOME 隔离验收），在初始化存储与日志前加进程排他锁。
let bootstrapSettings = Settings()
let instanceLock = InstanceLock(supportDir: bootstrapSettings.supportDir)

if arguments.contains("--headless") {
    guard instanceLock.acquire(retryFor: 0) else {
        try? FileHandle.standardError.write(
            contentsOf: Data("错误：已有另一个 QBNAS 剪贴板代理实例在使用同一数据目录（\(bootstrapSettings.supportDir.path)）。\n".utf8)
        )
        exit(1)
    }
    HeadlessRunner.run(arguments: arguments, settings: bootstrapSettings, instanceLock: instanceLock)
} else {
    let managedByLaunchd = LaunchAgent.isManagedByLaunchd(arguments: arguments)
    let retryTimeout: TimeInterval = managedByLaunchd ? 2.0 : 0.0
    guard instanceLock.acquire(retryFor: retryTimeout) else {
        // 非托管普通 GUI 副本抢锁失败：唤起已安装实例并以 0 退出；
        // launchd 受管副本在 2 秒退避后仍被占也必须 exit(0)，绝不触发 KeepAlive 崩溃重启循环。
        if !managedByLaunchd,
           !Installer.isInstalled,
           FileManager.default.fileExists(atPath: Installer.paths.app.path) {
            NSWorkspace.shared.open(Installer.paths.app)
        }
        exit(0)
    }
    let application = NSApplication.shared
    let delegate = AppDelegate(
        settings: bootstrapSettings,
        instanceLock: instanceLock,
        shouldRegisterLoginItem: arguments.contains(LaunchAgent.registerFlag)
    )
    application.delegate = delegate
    application.setActivationPolicy(.accessory)
    application.run()
}
