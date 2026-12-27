import Foundation

@MainActor
public protocol PasteboardSource: AnyObject, Sendable {
    var changeCount: Int { get }
    /// 只读字符串类型；读不到就返回 nil。
    func string() -> String?
}

/// 编译器自动合成 Equatable（含全部字段，杜绝漏字段静默丢更新）。
public struct AgentSnapshot: Equatable, Sendable {
    public var paused = false
    public var online = false
    public var keyConfigured = false
    public var keyRejected = false
    public var keySourceDescription = "未设置"
    public var queueCount = 0
    public var trackedJobCount = 0
    public var results: [ResultRecord] = []
    public var baseURL = ""
    public var lastHealthAt: Double?
    public var lastSentAt: Double?
    public var lastError: String?
    public var lastCaptureAt: Double?
    public var lastCaptureLabel: String?
    public var version = AgentVersion.string

    public init() {}
}

/// Swift Concurrency actor：编译器静态强制全部可变状态单隔离域访问，
/// 彻底消除 @unchecked Sendable、跨线程主队列竞态与后台线程触碰 AppKit UI。
public actor AgentCore {
    private let store: QueueStore
    private let client: APIClient
    private let settings: Settings
    private let log: AgentLog
    private let keyCache: APIKeyCache?
    private var pasteboard: (any PasteboardSource)?

    /// 单个网页任务最长跟踪 24 小时，超时自动出队防永久僵尸轮询（P1-20）。
    public static let maxJobAgeSeconds: TimeInterval = 24 * 60 * 60

    private var loopTask: Task<Void, Never>?
    private var inFlightTasks: [UUID: Task<Void, Never>] = [:]
    private var lastChangeCount = -1
    private var state: AgentSnapshot
    private var nextHealthAt: Double = 0
    private var nextSendAt: Double = 0
    private var inFlightSend = false
    private var inFlightHealth = false
    private var inFlightJob = false
    private var cachedKey: String?
    private var keyCacheValidUntil: Double = 0
    private var running = false
    private var lifecycleToken: UInt64 = 0
    private var failureNotified = false
    private var keyMissingNotified = false
    private var keyRejectedNotified = false
    private var lastDedupeNoticeAt = 0.0
    private var offlineSince: Double?
    private var lastPublished: AgentSnapshot?
    private var lastStatusSignature: String = ""

    private var onSnapshot: (@MainActor @Sendable (AgentSnapshot) -> Void)?
    private var onCapture: (@MainActor @Sendable (ClipItem) -> Void)?
    private var onNotice: (@MainActor @Sendable (AgentNotice) -> Void)?

    public init(
        settings: Settings,
        store: QueueStore,
        client: APIClient,
        log: AgentLog,
        keyCache: APIKeyCache? = nil
    ) {
        self.settings = settings
        self.store = store
        self.client = client
        self.log = log
        self.keyCache = keyCache
        var initial = AgentSnapshot()
        initial.paused = settings.paused
        initial.baseURL = settings.baseURLString
        initial.queueCount = store.queueCount
        initial.trackedJobCount = store.jobs.count
        initial.results = store.results.suffix(6).reversed()
        self.state = initial
    }

    public func setHandlers(
        onSnapshot: (@MainActor @Sendable (AgentSnapshot) -> Void)? = nil,
        onCapture: (@MainActor @Sendable (ClipItem) -> Void)? = nil,
        onNotice: (@MainActor @Sendable (AgentNotice) -> Void)? = nil
    ) {
        self.onSnapshot = onSnapshot
        self.onCapture = onCapture
        self.onNotice = onNotice
    }

    public func attach(pasteboard: any PasteboardSource) {
        self.pasteboard = pasteboard
    }

    public func start() async {
        guard !running else { return }
        running = true
        lifecycleToken &+= 1
        let token = lifecycleToken
        // 启动时在主线程读取初始剪贴板计数，避免把旧内容再收一遍。
        if let pb = pasteboard {
            lastChangeCount = await MainActor.run { pb.changeCount }
        }
        guard running, lifecycleToken == token else { return }
        state.queueCount = store.queueCount
        state.trackedJobCount = store.jobs.count
        if let warning = store.migrationWarning {
            log.warn(warning)
        }
        refreshKey(now(), force: true)
        log.info("agent 启动 · 队列 \(store.queueCount) 条 · 地址 \(Redact.urlSummary(settings.baseURLString)) · key \(state.keySourceDescription)")
        if !store.entries.isEmpty || !store.jobs.isEmpty {
            store.kickAll(now: now())
        }
        nextHealthAt = 0
        await publish(force: true)
        guard running, lifecycleToken == token else { return }

        loopTask?.cancel()
        loopTask = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(200))
            while !Task.isCancelled {
                guard let self else { break }
                guard await self.isActive(token: token) else { break }
                await self.tick()
                try? await Task.sleep(for: .seconds(1))
            }
        }
    }

    private func isActive(token: UInt64) -> Bool {
        running && lifecycleToken == token
    }

    public func stop() async {
        running = false
        lifecycleToken &+= 1
        let stopToken = lifecycleToken
        let loop = loopTask
        loopTask = nil
        loop?.cancel()
        await loop?.value
        guard lifecycleToken == stopToken else { return }
        let tasks = Array(inFlightTasks.values)
        for task in tasks {
            task.cancel()
        }
        inFlightTasks.removeAll()
        for task in tasks {
            _ = await task.value
        }
        guard lifecycleToken == stopToken else { return }
        inFlightSend = false
        inFlightHealth = false
        inFlightJob = false
        store.save()
    }

    public func shutdown() async {
        await stop()
    }

    // MARK: - 用户动作

    public func setPaused(_ paused: Bool) async {
        state.paused = paused
        settings.paused = paused
        if let pb = pasteboard {
            lastChangeCount = await MainActor.run { pb.changeCount }
        }
        log.info(paused ? "已暂停监视" : "恢复监视")
        await publish(force: true)
    }

    public func retryNow() async {
        store.kickAll(now: now())
        nextHealthAt = 0
        nextSendAt = 0
        log.info("用户要求立即重试")
        await tick()
    }

    public func reloadSettings() async {
        state.baseURL = settings.baseURLString
        keyCacheValidUntil = 0
        state.keyRejected = false
        keyRejectedNotified = false
        store.kickAll(now: now())
        nextHealthAt = 0
        nextSendAt = 0
        await tick()
    }

    public func snapshot() -> AgentSnapshot {
        state
    }

    // MARK: - 主循环

    public func tick() async {
        guard running else { return }
        let t = now()
        refreshKey(t)
        let pruned = store.pruneExpiredJobs(now: t, maxAge: Self.maxJobAgeSeconds)
        if pruned > 0 {
            state.trackedJobCount = store.jobs.count
            state.results = store.results.suffix(6).reversed()
            log.warn("自动清理 \(pruned) 个超过 24 小时的网页任务")
        }
        if !state.paused {
            await pollPasteboard(t)
        } else if let pb = pasteboard {
            lastChangeCount = await MainActor.run { pb.changeCount }
        }
        guard running else { return }
        maybeProbeHealth(t)
        maybeSend(t)
        maybeCheckJob(t)
        await publish()
    }

    private func now() -> Double { Date().timeIntervalSince1970 }

    private func refreshKey(_ t: Double, force: Bool = false) {
        if !force, t < keyCacheValidUntil { return }
        let previousKey = cachedKey
        let resolved = settings.resolveAPIKey()
        cachedKey = resolved.key
        keyCache?.set(resolved.key)
        keyCacheValidUntil = t + 300
        state.keyConfigured = (cachedKey?.isEmpty == false)
        state.keySourceDescription = resolved.sourceDescription
        if state.keyConfigured { keyMissingNotified = false }
        if resolved.key != previousKey { keyRejectedNotified = false }
    }

    private func pollPasteboard(_ t: Double) async {
        guard let pb = pasteboard else { return }
        let previousCount = lastChangeCount
        let readResult: (Int, String?) = await MainActor.run {
            let current = pb.changeCount
            guard current != previousCount else { return (current, nil) }
            guard current > 0 else { return (current, nil) }
            return (current, pb.string())
        }
        guard running else { return }
        let count = readResult.0
        guard count != lastChangeCount else { return }
        lastChangeCount = count
        guard count > 0, let text = readResult.1, !text.isEmpty else { return }

        guard let item = Classifier.classify(text) else {
            log.info("忽略一段剪贴板文本（不是磁力也不是单个网址）")
            return
        }
        guard store.shouldAccept(item, now: t) else {
            log.info("本地去重：\(item.kind.rawValue) \(item.shortLabel)")
            state.lastCaptureAt = t
            state.lastCaptureLabel = item.shortLabel
            if t - lastDedupeNoticeAt > 60 {
                lastDedupeNoticeAt = t
                await notify(AgentNotice(id: "dedupe-\(Int(t))", title: "本地重复，未再次上报",
                                         body: "这条内容刚处理过，不会重复提交。最近结果见菜单。",
                                         destination: "center"))
            }
            await publish(force: true)
            return
        }
        store.enqueue(item, now: t, nextAttemptAt: t)
        state.queueCount = store.queueCount
        state.lastCaptureAt = t
        state.lastCaptureLabel = item.shortLabel
        state.lastError = nil
        if state.keyConfigured {
            keyMissingNotified = false
        } else if !keyMissingNotified {
            keyMissingNotified = true
            await notify(AgentNotice(id: "nokey-\(Int(t))", title: "还没设置 API Key",
                                     body: "链接已留在本机队列；设置 Key 后会自动补发。",
                                     destination: "settings"))
        }
        log.info("收下 \(item.kind.rawValue) \(item.shortLabel) · 队列 \(state.queueCount)")
        if let handler = onCapture {
            await MainActor.run { handler(item) }
        }
        nextSendAt = t
        await publish(force: true)
    }

    private func spawnInFlight(_ operation: @escaping @Sendable () async -> Void) {
        let id = UUID()
        let task = Task { [weak self] in
            await operation()
            await self?.clearInFlight(id)
        }
        inFlightTasks[id] = task
    }

    private func clearInFlight(_ id: UUID) {
        inFlightTasks.removeValue(forKey: id)
    }

    private func maybeProbeHealth(_ t: Double) {
        guard t >= nextHealthAt, !inFlightHealth else { return }
        inFlightHealth = true
        nextHealthAt = t + (state.online ? 10 : 4)
        let started = t
        let client = self.client
        spawnInFlight { [weak self] in
            var success = false
            var failure: String?
            var unauthorized = false
            do {
                let info = try await client.health()
                success = info.ok
                if !info.ok { failure = "NAS 说不健康" }
            } catch let error as APIError {
                failure = error.shortDescription
                if case .unauthorized = error { unauthorized = true }
            } catch {
                failure = error.localizedDescription
            }
            await self?.finishHealth(success: success, failure: failure, unauthorized: unauthorized, started: started)
        }
    }

    private func finishHealth(success: Bool, failure: String?, unauthorized: Bool, started: Double) async {
        guard running else { return }
        inFlightHealth = false
        let now = self.now()
        let wasOnline = state.online
        state.online = success
        state.lastHealthAt = now
        // 不得用免鉴权 /health 的 200 清空 keyRejected；只在收到 401 时置位。
        if unauthorized {
            state.keyRejected = true
        }
        if success {
            if !wasOnline {
                log.info("NAS 恢复在线")
                offlineSince = nil
                store.kickAll(now: now)
                nextSendAt = 0
            }
            state.lastError = state.queueCount > 0 ? state.lastError : nil
            nextHealthAt = now + 10
        } else {
            if wasOnline { log.warn("NAS 不在线：\(failure ?? "未知")") }
            offlineSince = offlineSince ?? started
            state.lastError = failure ?? "NAS 不在线"
            nextHealthAt = now + 4
        }
        await publish(force: true)
    }

    private func maybeSend(_ t: Double) {
        guard !inFlightSend, state.online, state.keyConfigured, t >= nextSendAt else { return }
        guard let server = settings.baseURL, let entry = store.nextReady(now: t) else { return }
        inFlightSend = true
        nextSendAt = t + 0.3
        let client = self.client
        spawnInFlight { [weak self] in
            do {
                let response = try await client.ingest(entry, server: server)
                await self?.finishSendSuccess(entry: entry, server: server, response: response)
            } catch let error as APIError {
                await self?.finishSendFailure(entry: entry, error: error)
            } catch {
                await self?.finishSendFailure(entry: entry, error: .offline(error.localizedDescription))
            }
        }
    }

    private func finishSendSuccess(entry: QueueEntry, server: URL, response: IngestResponse) async {
        guard running else { return }
        inFlightSend = false
        let now = self.now()
        state.keyRejected = false
        keyRejectedNotified = false
        let result = ResultRecord(at: now,
                                  kind: entry.kind.rawValue,
                                  status: response.status,
                                  detail: detail(for: entry, response: response))
        let tracking = response.jobID.map { TrackedJob(id: $0, server: server.absoluteString, createdAt: now) }
        guard store.markSent(entry.id, result: result, tracking: tracking) else {
            state.lastError = "本地记录未保存，将自动重试"
            nextSendAt = now + 30
            await publish(force: true)
            return
        }
        state.trackedJobCount = store.jobs.count
        let notice = NoticeBuilder.ingest(response, id: entry.id)
        if failureNotified {
            failureNotified = false
            await notify(AgentNotice(id: "recovered-\(Int(now))", title: "连接已恢复，队列已补发",
                                     body: "积压的链接已重新上报；是否真正提交以下载中心结果为准。",
                                     destination: "center"))
        }
        await notify(notice)
        state.queueCount = store.queueCount
        state.results = store.results.suffix(6).reversed()
        state.lastSentAt = now
        state.lastError = nil
        log.info("上报成功 \(entry.kind.rawValue) \(entry.shortLabel) → \(response.status)\(response.reason.map { " · \($0)" } ?? "")")
        await publish(force: true)
    }

    private func finishSendFailure(entry: QueueEntry, error: APIError) async {
        guard running else { return }
        inFlightSend = false
        await handle(error: error, entry: entry)
    }

    private func handle(error: APIError, entry: QueueEntry) async {
        let now = self.now()
        switch error {
        case .unauthorized:
            // 401 时强制刷新 Key 缓存，防止钥匙串刚更新仍拿着旧 Key 重试
            refreshKey(now, force: true)
            state.keyRejected = true
            state.lastError = "API Key 被拒绝，去「设置」里核对"
            store.markFailed(entry.id, error: "API Key 被拒绝", now: now, retryIn: 60)
            nextSendAt = now + 60
            log.warn("API Key 被拒绝，暂停 60s 后重试")
            if !keyRejectedNotified {
                keyRejectedNotified = true
                await notify(AgentNotice(id: "keyrejected-\(Int(now))", title: "API Key 被拒绝",
                                         body: "链接仍在本机队列。请在设置里核对 Key，保存后会自动补发。",
                                         destination: "settings"))
            }
        case .forbidden:
            state.lastError = "NAS 安全护栏拒绝了此次请求（403），请核对 NAS 地址"
            store.markFailed(entry.id, error: "访问被拒（403）", now: now, retryIn: 60)
            nextSendAt = now + 60
            log.warn("上报被 NAS 403 拒绝：\(error.shortDescription)")
        case .offline:
            state.online = false
            offlineSince = offlineSince ?? now
            state.lastError = "连不上 NAS，稍后自动重试"
            store.markFailed(entry.id, error: "连不上 NAS", now: now, retryIn: backoff(entry.attempts))
            nextHealthAt = now + 3
            log.warn("上报失败：\(error.shortDescription) · 队列 \(store.queueCount) 条，稍后重试")
            await noteTransientFailure()
        case .http(let code, _) where code == 400 || code == 404 || code == 422:
            let result = ResultRecord(at: now, kind: entry.kind.rawValue, status: "rejected",
                                      detail: "NAS 拒收：\(error.shortDescription)")
            guard store.markSent(entry.id, result: result) else {
                state.lastError = "本地记录未保存，将自动重试"
                nextSendAt = now + 30
                await publish(force: true)
                return
            }
            state.queueCount = store.queueCount
            state.results = store.results.suffix(6).reversed()
            state.lastError = "NAS 拒收这条链接"
            log.warn("NAS 拒收 \(entry.kind.rawValue) \(entry.shortLabel)：\(error.shortDescription)")
            await notify(AgentNotice(id: "rejected-\(entry.id)", title: "NAS 未接收此链接",
                                     body: "这条链接不会自动重试。请打开下载中心查看拒收原因。",
                                     destination: "center"))
        default:
            state.lastError = "NAS 上报失败，稍后自动重试"
            store.markFailed(entry.id, error: "上报失败", now: now, retryIn: backoff(entry.attempts))
            log.warn("上报失败：\(error.shortDescription)")
            await noteTransientFailure()
        }
        await publish(force: true)
    }

    private func maybeCheckJob(_ t: Double) {
        guard !inFlightJob, state.online, state.keyConfigured,
              let server = settings.baseURL,
              let job = store.nextJob(server: server.absoluteString, now: t) else { return }
        inFlightJob = true
        let client = self.client
        spawnInFlight { [weak self] in
            do {
                let response = try await client.job(job.id, server: server)
                await self?.finishJobSuccess(job: job, response: response)
            } catch {
                await self?.finishJobFailure(job: job, error: error)
            }
        }
    }

    private func finishJobSuccess(job: TrackedJob, response: JobResponse) async {
        guard running else { return }
        inFlightJob = false
        state.keyRejected = false
        keyRejectedNotified = false
        if response.terminal {
            let notice = NoticeBuilder.job(response, id: job.key)
            let result = ResultRecord(at: now(), kind: "url", status: response.status, detail: notice.title)
            if store.finishJob(job.key, result: result) {
                await notify(notice)
            } else {
                store.deferJob(job.key, until: now() + 30, failed: true)
                state.lastError = "本地记录未保存，将自动重试"
            }
        } else {
            store.deferJob(job.key, until: now() + 5, failed: false)
        }
        state.trackedJobCount = store.jobs.count
        state.results = store.results.suffix(6).reversed()
        await publish(force: true)
    }

    private func finishJobFailure(job: TrackedJob, error: Error) async {
        guard running else { return }
        inFlightJob = false
        let now = self.now()
        // P1-20：服务端 404/400 或任务超过 24 小时强制收敛出队，杜绝僵尸任务永久轮询
        var shouldEvict = (now - job.createdAt) >= Self.maxJobAgeSeconds
        var evictDetail = "网页任务超过 24 小时未完成，已停止轮询"
        if case APIError.http(let code, _) = error, code == 404 || code == 400 {
            shouldEvict = true
            evictDetail = "网页任务在 NAS 侧已不存在（HTTP \(code)），已停止轮询"
        }
        if shouldEvict {
            let result = ResultRecord(at: now, kind: "url", status: "error", detail: evictDetail)
            _ = store.finishJob(job.key, result: result)
            state.trackedJobCount = store.jobs.count
            state.results = store.results.suffix(6).reversed()
            state.lastError = evictDetail
            log.warn("收敛僵尸任务 id=\(job.id)：\(evictDetail)")
            await publish(force: true)
            return
        }
        if case APIError.unauthorized = error {
            refreshKey(now, force: true)
            state.keyRejected = true
        }
        state.lastError = "网页结果暂时无法查询，保留跟踪并自动重试"
        store.deferJob(job.key, until: now + backoff(job.attempts), failed: true)
        await publish(force: true)
    }

    private func notify(_ notice: AgentNotice) async {
        guard let handler = onNotice else { return }
        await MainActor.run { handler(notice) }
    }

    private func noteTransientFailure() async {
        guard !failureNotified else { return }
        failureNotified = true
        await notify(AgentNotice(id: "fault-\(Int(now()))", title: "上报失败，将自动重试",
                                 body: "链接仍在本机队列，会自动重试，不需要重新复制。详情见菜单「最近结果」。",
                                 destination: "center"))
    }

    private func backoff(_ attempts: Int) -> TimeInterval {
        let table: [TimeInterval] = [3, 6, 12, 30, 60, 120, 300]
        let base = table[min(attempts, table.count - 1)]
        return base + Double.random(in: 0...1.5)
    }

    private func detail(for entry: QueueEntry, response: IngestResponse) -> String {
        let label = entry.shortLabel
        switch response.status {
        case "accepted":
            return entry.kind == .magnet ? "已入库 · \(label)" : "已交给 NAS 检查 · \(label)"
        case "duplicate":
            return "已在库里 · \(label)"
        case "rejected":
            return "被拒收 · \(response.reason ?? "服务器未说原因")"
        default:
            if let reason = response.reason { return "\(response.status) · \(reason)" }
            return "\(response.status) · \(label)"
        }
    }

    private func publish(force: Bool = false) async {
        guard running else { return }
        let snapshot = state
        if !force, let lastPublished, lastPublished == snapshot { return }
        lastPublished = snapshot
        if let handler = onSnapshot {
            await MainActor.run { handler(snapshot) }
        }
        lastStatusSignature = StatusReport.write(
            snapshot: snapshot,
            settings: settings,
            previousSignature: lastStatusSignature
        )
    }
}

public extension QueueEntry {
    var shortLabel: String {
        switch kind {
        case .magnet:
            return (infohash ?? Classifier.infohash(fromMagnet: value)).map(Redact.hashPrefix) ?? "磁力"
        case .url:
            return Redact.host(value)
        }
    }
}
