import Foundation

protocol PasteboardSource: AnyObject {
    var changeCount: Int { get }
    /// 只读字符串类型；读不到就返回 nil。
    func string() -> String?
}

struct AgentSnapshot: Equatable {
    var paused = false
    var online = false
    var keyConfigured = false
    var keyRejected = false
    var queueCount = 0
    var trackedJobCount = 0
    var results: [ResultRecord] = []
    var baseURL = ""
    var lastHealthAt: Double?
    var lastSentAt: Double?
    var lastError: String?
    var lastCaptureAt: Double?
    var lastCaptureLabel: String?
    var version = AgentVersion.string

    static func == (lhs: AgentSnapshot, rhs: AgentSnapshot) -> Bool {
        lhs.paused == rhs.paused && lhs.online == rhs.online
            && lhs.keyConfigured == rhs.keyConfigured && lhs.keyRejected == rhs.keyRejected
            && lhs.queueCount == rhs.queueCount && lhs.results == rhs.results
            && lhs.baseURL == rhs.baseURL && lhs.lastError == rhs.lastError
            && lhs.lastSentAt == rhs.lastSentAt && lhs.lastCaptureLabel == rhs.lastCaptureLabel
            && lhs.lastHealthAt == rhs.lastHealthAt
    }
}

/// 全部状态都在 coreQueue 上改，UI 只拿不可变快照。
final class AgentCore: @unchecked Sendable {
    let coreQueue = DispatchQueue(label: "com.qbnas.macagent.core")
    private let store: QueueStore
    private let client: APIClient
    private let settings: Settings
    private let log: AgentLog
    private var pasteboard: PasteboardSource?

    private var timer: DispatchSourceTimer?
    private var lastChangeCount = -1
    private var state: AgentSnapshot
    private var nextHealthAt: Double = 0
    private var nextSendAt: Double = 0
    private var inFlightSend = false
    private var inFlightHealth = false
    private var inFlightJob = false
    private var cachedKey: String?
    private var keyCacheValidUntil: Double = 0
    private var didSeedClipboard = false
    private var running = false
    private var failureNotified = false
    private var keyMissingNotified = false
    private var lastDedupeNoticeAt = 0.0

    /// 记录“离线从什么时候开始”，恢复后菜单可以说明补齐了多少条。
    private var offlineSince: Double?

    var onSnapshot: ((AgentSnapshot) -> Void)?
    var onCapture: ((ClipItem) -> Void)?
    var onNotice: ((AgentNotice) -> Void)?

    init(settings: Settings, store: QueueStore, client: APIClient, log: AgentLog) {
        self.settings = settings
        self.store = store
        self.client = client
        self.log = log
        self.state = AgentSnapshot()
        self.state.paused = settings.paused
        self.state.baseURL = settings.baseURLString
        self.state.queueCount = store.queueCount
        self.state.results = store.results.suffix(6).reversed()
    }

    func attach(pasteboard: PasteboardSource) {
        coreQueue.sync { self.pasteboard = pasteboard }
    }

    func start() {
        coreQueue.sync {
            running = true
            // 启动时把当前剪贴板当作“已处理”，这样重启/登录时不会把旧内容再收一遍。
            if let pasteboard {
                lastChangeCount = pasteboard.changeCount
            }
            didSeedClipboard = true
            state.queueCount = store.queueCount
            log.info("agent 启动 · 队列 \(store.queueCount) 条 · 地址 \(settings.baseURLString) · key \(settings.keySourceDescription)")
            state.trackedJobCount = store.jobs.count
            if !store.entries.isEmpty || !store.jobs.isEmpty {
                store.kickAll(now: now())
            }
            nextHealthAt = 0
        }
        let timer = DispatchSource.makeTimerSource(queue: coreQueue)
        timer.schedule(deadline: .now() + 0.2, repeating: 1.0, leeway: .milliseconds(100))
        timer.setEventHandler { [weak self] in self?.tick() }
        timer.resume()
        self.timer = timer
        publish(force: true)
    }

    func stop() {
        timer?.cancel()
        timer = nil
        coreQueue.sync { running = false; store.save() }
    }

    // MARK: - 用户动作

    func setPaused(_ paused: Bool) {
        coreQueue.sync {
            state.paused = paused
            settings.paused = paused
            // 暂停期间不读剪贴板，但记住位置，恢复后不会把暂停时复制的旧内容补收上来。
            if let pasteboard { lastChangeCount = pasteboard.changeCount }
            log.info(paused ? "已暂停监视" : "恢复监视")
        }
        publish(force: true)
    }

    func retryNow() {
        coreQueue.sync {
            store.kickAll(now: now())
            nextHealthAt = 0
            nextSendAt = 0
            log.info("用户要求立即重试")
        }
        tick()
    }

    func reloadSettings() {
        coreQueue.sync {
            state.baseURL = settings.baseURLString
            keyCacheValidUntil = 0
            nextHealthAt = 0
            nextSendAt = 0
        }
        tick()
    }

    func snapshot() -> AgentSnapshot {
        coreQueue.sync { state }
    }

    // MARK: - 主循环

    func tick() {
        coreQueue.async { [weak self] in
            guard let self, self.running else { return }
            let t = self.now()
            self.refreshKey(t)
            if !self.state.paused {
                self.pollPasteboard(t)
            } else if let pasteboard = self.pasteboard {
                self.lastChangeCount = pasteboard.changeCount
            }
            self.maybeProbeHealth(t)
            self.maybeSend(t)
            self.maybeCheckJob(t)
            self.publish()
        }
    }

    private func now() -> Double { Date().timeIntervalSince1970 }

    private func refreshKey(_ t: Double) {
        if t < keyCacheValidUntil { return }
        cachedKey = settings.apiKey
        keyCacheValidUntil = t + 20
        state.keyConfigured = (cachedKey?.isEmpty == false)
        if state.keyConfigured { keyMissingNotified = false }
    }

    private func pollPasteboard(_ t: Double) {
        guard let pasteboard else { return }
        let count = pasteboard.changeCount
        guard count != lastChangeCount else { return }
        lastChangeCount = count
        guard count > 0 else { return }
        guard let text = pasteboard.string(), !text.isEmpty else { return }
        guard let item = Classifier.classify(text) else {
            // 不匹配的内容连日志都不写内容，只记一次“忽略”。
            log.info("忽略一段剪贴板文本（不是磁力也不是单个网址）")
            return
        }
        guard store.shouldAccept(item, now: t) else {
            log.info("本地去重：\(item.kind.rawValue) \(item.shortLabel)")
            state.lastCaptureAt = t
            state.lastCaptureLabel = item.shortLabel
            if t - lastDedupeNoticeAt > 60 {
                lastDedupeNoticeAt = t
                notify(AgentNotice(id: "dedupe-\(Int(t))", title: "本地重复，未再次上报",
                                   body: "这条内容刚处理过，不会重复提交。最近结果见菜单。",
                                   destination: "center"))
            }
            publish(force: true)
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
            notify(AgentNotice(id: "nokey-\(Int(t))", title: "还没设置 API Key",
                               body: "链接已留在本机队列；设置 Key 后会自动补发。",
                               destination: "settings"))
        }
        log.info("收下 \(item.kind.rawValue) \(item.shortLabel) · 队列 \(state.queueCount)")
        onCapture?(item)
        nextSendAt = t
        publish(force: true)
    }

    private func maybeProbeHealth(_ t: Double) {
        guard t >= nextHealthAt, !inFlightHealth else { return }
        inFlightHealth = true
        nextHealthAt = t + (state.online ? 10 : 4)
        let started = t
        Task { [weak self] in
            guard let self else { return }
            var success = false
            var failure: String?
            var unauthorized = false
            do {
                let info = try await self.client.health()
                success = info.ok
                if !info.ok { failure = "NAS 说不健康" }
            } catch let error as APIError {
                failure = error.shortDescription
                if case .unauthorized = error { unauthorized = true }
            } catch {
                failure = error.localizedDescription
            }
            self.coreQueue.async {
                guard self.running else { return }
                self.inFlightHealth = false
                let now = self.now()
                let wasOnline = self.state.online
                self.state.online = success
                self.state.lastHealthAt = now
                self.state.keyRejected = unauthorized
                if success {
                    if !wasOnline {
                        self.log.info("NAS 恢复在线")
                        self.offlineSince = nil
                        self.store.kickAll(now: now)
                        self.nextSendAt = 0
                    }
                    self.state.lastError = self.state.queueCount > 0 ? self.state.lastError : nil
                    self.nextHealthAt = now + 10
                } else {
                    if wasOnline { self.log.warn("NAS 不在线：\(failure ?? "未知")") }
                    self.offlineSince = self.offlineSince ?? started
                    self.state.lastError = failure ?? "NAS 不在线"
                    self.nextHealthAt = now + 4
                }
                self.publish(force: true)
            }
        }
    }

    private func maybeSend(_ t: Double) {
        guard !inFlightSend, state.online, state.keyConfigured, t >= nextSendAt else { return }
        guard let server = settings.baseURL, let entry = store.nextReady(now: t) else { return }
        inFlightSend = true
        nextSendAt = t + 0.3
        Task { [weak self] in
            guard let self else { return }
            do {
                let response = try await self.client.ingest(entry, server: server)
                self.coreQueue.async {
                    guard self.running else { return }
                    self.inFlightSend = false
                    let now = self.now()
                    self.state.keyRejected = false
                    let result = ResultRecord(at: now,
                                              kind: entry.kind.rawValue,
                                              status: response.status,
                                              detail: self.detail(for: entry, response: response))
                    let tracking = response.jobID.map { TrackedJob(id: $0, server: server.absoluteString) }
                    guard self.store.markSent(entry.id, result: result, tracking: tracking) else {
                        self.state.lastError = "本地记录未保存，将自动重试"
                        self.nextSendAt = now + 30
                        self.publish(force: true)
                        return
                    }
                    self.state.trackedJobCount = self.store.jobs.count
                    let notice = NoticeBuilder.ingest(response, id: entry.id)
                    if self.failureNotified {
                        self.failureNotified = false
                        self.notify(AgentNotice(id: "recovered-\(Int(now))", title: "连接已恢复，队列已补发",
                                                body: "积压的链接已重新上报；是否真正提交以下载中心结果为准。",
                                                destination: "center"))
                    }
                    DispatchQueue.main.async { self.onNotice?(notice) }
                    self.state.queueCount = self.store.queueCount
                    self.state.results = self.store.results.suffix(6).reversed()
                    self.state.lastSentAt = now
                    self.state.lastError = nil
                    self.log.info("上报成功 \(entry.kind.rawValue) \(entry.shortLabel) → \(response.status)\(response.reason.map { " · \($0)" } ?? "")")
                    self.publish(force: true)
                }
            } catch let error as APIError {
                self.coreQueue.async {
                    guard self.running else { return }
                    self.inFlightSend = false
                    self.handle(error: error, entry: entry)
                }
            } catch {
                self.coreQueue.async {
                    guard self.running else { return }
                    self.inFlightSend = false
                    self.handle(error: .offline(error.localizedDescription), entry: entry)
                }
            }
        }
    }

    private func handle(error: APIError, entry: QueueEntry) {
        let now = self.now()
        switch error {
        case .unauthorized:
            state.keyRejected = true
            state.lastError = "API Key 被拒绝，去「设置」里核对"
            store.markFailed(entry.id, error: "API Key 被拒绝", now: now, retryIn: 60)
            log.warn("API Key 被拒绝，暂停 60s 后重试")
            if !keyMissingNotified {
                keyMissingNotified = true
                notify(AgentNotice(id: "keyrejected-\(Int(now))", title: "API Key 被拒绝",
                                   body: "链接仍在本机队列。请在设置里核对 Key，保存后会自动补发。",
                                   destination: "settings"))
            }
        case .offline:
            state.online = false
            offlineSince = offlineSince ?? now
            state.lastError = "连不上 NAS，稍后自动重试"
            store.markFailed(entry.id, error: "连不上 NAS", now: now, retryIn: backoff(entry.attempts))
            nextHealthAt = now + 3
            log.warn("上报失败：\(error.shortDescription) · 队列 \(store.queueCount) 条，稍后重试")
            noteTransientFailure()
        case .http(let code, _) where code == 400 || code == 404 || code == 422:
            // 服务明确不收这一条（例如 URL 安全校验没过），重试也没用，记为结果并出队。
            let result = ResultRecord(at: now, kind: entry.kind.rawValue, status: "rejected",
                                      detail: "NAS 拒收：\(error.shortDescription)")
            store.markSent(entry.id, result: result)
            state.queueCount = store.queueCount
            state.results = store.results.suffix(6).reversed()
            state.lastError = "NAS 拒收这条链接"
            log.warn("NAS 拒收 \(entry.kind.rawValue) \(entry.shortLabel)：\(error.shortDescription)")
            notify(AgentNotice(id: "rejected-\(entry.id)", title: "NAS 未接收此链接",
                               body: "这条链接不会自动重试。请打开下载中心查看拒收原因。",
                               destination: "center"))
        default:
            state.lastError = "NAS 上报失败，稍后自动重试"
            store.markFailed(entry.id, error: "上报失败", now: now, retryIn: backoff(entry.attempts))
            log.warn("上报失败：\(error.shortDescription)")
            noteTransientFailure()
        }
        publish(force: true)
    }

    private func maybeCheckJob(_ t: Double) {
        guard !inFlightJob, state.online, state.keyConfigured,
              let server = settings.baseURL,
              let job = store.nextJob(server: server.absoluteString, now: t) else { return }
        inFlightJob = true
        Task { [weak self] in
            guard let self else { return }
            do {
                let response = try await self.client.job(job.id, server: server)
                self.coreQueue.async {
                    guard self.running else { return }
                    self.inFlightJob = false
                    self.state.keyRejected = false
                    if response.terminal {
                        let notice = NoticeBuilder.job(response, id: job.key)
                        let result = ResultRecord(at: self.now(), kind: "url", status: response.status, detail: notice.title)
                        if self.store.finishJob(job.key, result: result) {
                            DispatchQueue.main.async { self.onNotice?(notice) }
                        } else {
                            self.store.deferJob(job.key, until: self.now() + 30, failed: true)
                            self.state.lastError = "本地记录未保存，将自动重试"
                        }
                    } else {
                        self.store.deferJob(job.key, until: self.now() + 5, failed: false)
                    }
                    self.state.trackedJobCount = self.store.jobs.count
                    self.state.results = self.store.results.suffix(6).reversed()
                    self.publish(force: true)
                }
            } catch {
                self.coreQueue.async {
                    guard self.running else { return }
                    self.inFlightJob = false
                    if case APIError.unauthorized = error { self.state.keyRejected = true }
                    self.state.lastError = "网页结果暂时无法查询，保留跟踪并自动重试"
                    self.store.deferJob(job.key, until: self.now() + self.backoff(job.attempts), failed: true)
                    self.publish(force: true)
                }
            }
        }
    }

    private func notify(_ notice: AgentNotice) {
        DispatchQueue.main.async { [weak self] in self?.onNotice?(notice) }
    }

    private func noteTransientFailure() {
        guard !failureNotified else { return }
        failureNotified = true
        notify(AgentNotice(id: "fault-\(Int(now()))", title: "上报失败，将自动重试",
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

    private var lastPublished: AgentSnapshot?

    private func publish(force: Bool = false) {
        let snapshot = state
        if !force, let lastPublished, lastPublished == snapshot { return }
        lastPublished = snapshot
        DispatchQueue.main.async { [weak self] in
            self?.onSnapshot?(snapshot)
        }
        StatusReport.write(snapshot: snapshot, settings: settings)
    }
}

extension QueueEntry {
    var shortLabel: String {
        switch kind {
        case .magnet:
            if let range = value.range(of: "xt=urn:btih:", options: .caseInsensitive) {
                let tail = value[range.upperBound...]
                let end = tail.firstIndex(where: { $0 == "&" || $0 == "#" }) ?? tail.endIndex
                let raw = String(tail[tail.startIndex..<end])
                if let normalized = Classifier.normalizeInfohash(raw) { return Redact.hashPrefix(normalized) }
            }
            return "磁力"
        case .url:
            return Redact.host(value)
        }
    }
}
