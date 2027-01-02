import AppKit
import ArgumentParser
import Foundation
#if canImport(QBNASCore)
import QBNASCore
#endif

/// 无头模式 CLI 参数解析与校验（swift-argument-parser，P2-14）。
struct HeadlessOptions: ParsableArguments {
    @Flag(name: .long, help: "以无界面后台模式运行（供自动化验收与排障使用）")
    var headless: Bool = false

    @Option(name: .long, help: "自动退出前的运行时长（秒，必须为正有限数值）")
    var duration: Double?

    func validate() throws {
        if let duration {
            guard duration.isFinite, duration > 0, duration <= 86_400 else {
                throw ValidationError("--duration 必须为 (0, 86400] 范围内的有限正数")
            }
        }
    }
}

/// 无界面运行：与菜单栏 App 用同一份核心代码，只是不画界面。
/// 用途：自动化验收（离线排队 / 恢复补发 / 重启不重收）、排障。
@MainActor
enum HeadlessRunner {
    private static var signalSources: [DispatchSourceSignal] = []
    private static var shuttingDown = false

    static func run(arguments: [String], settings: Settings, instanceLock: InstanceLock) -> Never {
        setvbuf(stdout, nil, _IONBF, 0)
        let cliArgs = Array(arguments.dropFirst())
        let options: HeadlessOptions
        do {
            options = try HeadlessOptions.parse(cliArgs)
        } catch {
            let message = HeadlessOptions.message(for: error)
            try? FileHandle.standardError.write(contentsOf: Data("参数错误：\(message)\n".utf8))
            instanceLock.release()
            exit(2)
        }

        let log = AgentLog(dir: settings.supportDir, echoToStderr: true)
        let store = QueueStore(dir: settings.supportDir)
        let keyCache = APIKeyCache(settings.apiKey)
        let client = APIClient(
            baseURLProvider: { settings.baseURL },
            apiKeyProvider: { keyCache.get() }
        )
        let core = AgentCore(
            settings: settings,
            store: store,
            client: client,
            log: log,
            keyCache: keyCache
        )
        let pasteboard = SystemPasteboard()

        Task {
            await core.attach(pasteboard: pasteboard)
            await core.setHandlers(
                onSnapshot: { snapshot in
                    print("state online=\(snapshot.online) paused=\(snapshot.paused) key=\(snapshot.keyConfigured) queue=\(snapshot.queueCount) jobs=\(snapshot.trackedJobCount)")
                },
                onCapture: { item in
                    print("capture \(item.kind.rawValue) \(item.shortLabel)")
                },
                onNotice: nil
            )
            await core.start()
        }

        let shutdown: @MainActor @Sendable () -> Void = {
            guard !HeadlessRunner.shuttingDown else { return }
            HeadlessRunner.shuttingDown = true
            Task {
                await core.shutdown()
                client.invalidate()
                store.close()
                await log.shutdown()
                instanceLock.release()
                exit(0)
            }
        }

        if let duration = options.duration {
            DispatchQueue.main.asyncAfter(deadline: .now() + duration) {
                MainActor.assumeIsolated { shutdown() }
            }
        }

        for signalNumber in [SIGTERM, SIGINT] {
            signal(signalNumber, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
            source.setEventHandler {
                MainActor.assumeIsolated { shutdown() }
            }
            source.resume()
            signalSources.append(source)
        }
        RunLoop.main.run()
        instanceLock.release()
        exit(0)
    }
}

#if DEBUG
/// 仅 DEBUG 构建开放的安装逻辑自检：校验原子安装、嵌入式 LaunchAgent plist 与纯 Foundation 卸载。
enum InstallCheck {
    static func run() -> Never {
        let paths = LaunchAgent.paths
        print("fake root: \(paths.home.path)")
        do {
            try Installer.installAppBundle(paths: paths)
            print("app copied: \(FileManager.default.fileExists(atPath: paths.app.path))")
            let plistObj = LaunchAgent.embeddedPlistObject()
            let data = try PropertyListSerialization.data(fromPropertyList: plistObj, format: .xml, options: 0)
            print("embedded plist valid: \(data.count > 0)")
            Installer.uninstallCore(paths: paths)
            print("support dir cleaned: \(!FileManager.default.fileExists(atPath: paths.supportDir.path))")
        } catch {
            print("install check failed: \(error)")
            exit(1)
        }
        exit(0)
    }
}
#endif
