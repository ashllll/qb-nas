import Foundation
import Darwin

/// 单实例进程排他锁（POSIX flock）：进程正常退出或崩溃时由内核自动释放。
public final class InstanceLock: @unchecked Sendable {
    public let lockURL: URL
    private let stateLock = NSLock()
    private var fd: Int32 = -1

    public init(supportDir: URL) {
        self.lockURL = supportDir.appendingPathComponent("agent.lock")
    }

    /// 尝试获取排他锁；支持短退避重试（供 launchd 受管实例等待移交方放锁退出）。
    @discardableResult
    public func acquire(retryFor timeout: TimeInterval = 0) -> Bool {
        Settings.ensurePrivateDirectory(lockURL.deletingLastPathComponent())

        let deadline = Date().addingTimeInterval(max(0, timeout))
        while true {
            if tryAcquireOnce() { return true }
            if timeout <= 0 || Date() >= deadline { return false }
            Thread.sleep(forTimeInterval: 0.05)
        }
    }

    /// 异步尝试获取排他锁（供 @MainActor 异步流程使用，不阻塞主线程）。
    @discardableResult
    public func acquireAsync(retryFor timeout: TimeInterval = 0) async -> Bool {
        Settings.ensurePrivateDirectory(lockURL.deletingLastPathComponent())

        let deadline = Date().addingTimeInterval(max(0, timeout))
        while true {
            if tryAcquireOnce() { return true }
            if timeout <= 0 || Date() >= deadline { return false }
            try? await Task.sleep(for: .milliseconds(50))
        }
    }

    private func tryAcquireOnce() -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        if fd >= 0 { return true }
        let descriptor = open(lockURL.path, O_CREAT | O_RDWR | O_CLOEXEC, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { return false }
        if flock(descriptor, LOCK_EX | LOCK_NB) == 0 {
            fd = descriptor
            return true
        }
        close(descriptor)
        return false
    }

    /// 显式释放锁（非托管进程在调用 SMAppService.agent.register() 前先放锁，防止双退竞态）。
    public func release() {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard fd >= 0 else { return }
        _ = flock(fd, LOCK_UN)
        close(fd)
        fd = -1
    }

    deinit {
        release()
    }
}
