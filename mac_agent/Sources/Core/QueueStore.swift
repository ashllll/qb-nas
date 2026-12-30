import Foundation
import GRDB

public struct QueueEntry: Codable, Equatable, Sendable {
    public let id: String            // event_id（uuid），NAS 侧按它幂等
    public let kind: ClipKind
    public let value: String
    public let infohash: String?     // 归一化 40 位小写十六进制 infohash（磁力唯一去重键）
    public let capturedAt: String    // ISO8601
    public var attempts: Int
    public var nextAttemptAt: Double // epoch 秒
    public var lastError: String?

    public init(
        id: String,
        kind: ClipKind,
        value: String,
        infohash: String? = nil,
        capturedAt: String,
        attempts: Int,
        nextAttemptAt: Double,
        lastError: String?
    ) {
        self.id = id
        self.kind = kind
        self.value = value
        self.infohash = infohash
        self.capturedAt = capturedAt
        self.attempts = attempts
        self.nextAttemptAt = nextAttemptAt
        self.lastError = lastError
    }
}

public struct ResultRecord: Codable, Equatable, Sendable {
    public let at: Double
    public let kind: String
    public let status: String
    public let detail: String

    public init(at: Double, kind: String, status: String, detail: String) {
        self.at = at
        self.kind = kind
        self.status = status
        self.detail = detail
    }
}

public struct TrackedJob: Codable, Equatable, Sendable {
    public let id: String
    public let server: String
    public var createdAt: Double = Date().timeIntervalSince1970
    public var nextCheckAt: Double = 0
    public var attempts: Int = 0

    public init(
        id: String,
        server: String,
        createdAt: Double = Date().timeIntervalSince1970,
        nextCheckAt: Double = 0,
        attempts: Int = 0
    ) {
        self.id = id
        self.server = server
        self.createdAt = createdAt
        self.nextCheckAt = nextCheckAt
        self.attempts = attempts
    }

    public var key: String { Classifier.sha256(server + "|" + id) }
}

private struct LegacyPersistedState: Codable {
    var version: Int?
    var entries: [LegacyQueueEntry] = []
    var history: [String: Double] = [:]
    var results: [ResultRecord] = []
    var jobs: [LegacyTrackedJob]?
}

private struct LegacyQueueEntry: Codable {
    let id: String
    let kind: ClipKind
    let value: String
    let capturedAt: String
    let attempts: Int
    let nextAttemptAt: Double
    let lastError: String?
}

private struct LegacyTrackedJob: Codable {
    let id: String
    let server: String
    let nextCheckAt: Double?
    let attempts: Int?
}

/// 基于 GRDB.swift（SQLite WAL + FULLFSYNC）的增量事务持久化队列存储（P1-20）：
/// - 每次状态变更只更新受影响的 1–2 行，根治 1,500 行全表清空重写写放大；
/// - 归一化 40 位小写 infohash 唯一索引，杜绝 Base32 / 大小写磁力重复入队；
/// - 首次启动执行老用户 state.json 一次性单事务无损迁移（.migrated / .corrupt.<ts>）。
public final class QueueStore: @unchecked Sendable {
    public static let maxEntries = 1000

    private let dir: URL
    private let dbURL: URL
    private let legacyJSONURL: URL
    private let lock = NSRecursiveLock()
    private var dbQueue: DatabaseQueue?
    private var isClosed = false

    private var _entries: [QueueEntry] = []
    private var history: [String: Double] = [:]
    private var _results: [ResultRecord] = []
    private var _jobs: [TrackedJob] = []
    private var nextSeq: Int = 1
    private var _persistenceFailed = false
    private var needsFullSync = false
    private var _migrationWarning: String?
    private var _dedupeWindow: TimeInterval = 300
    private let maxHistory = 500
    private let maxResults = 20

    public var entries: [QueueEntry] { lock.lock(); defer { lock.unlock() }; return _entries }
    public var results: [ResultRecord] { lock.lock(); defer { lock.unlock() }; return _results }
    public var jobs: [TrackedJob] { lock.lock(); defer { lock.unlock() }; return _jobs }
    public var queueCount: Int { lock.lock(); defer { lock.unlock() }; return _entries.count }
    public var persistenceFailed: Bool { lock.lock(); defer { lock.unlock() }; return _persistenceFailed }
    public var migrationWarning: String? { lock.lock(); defer { lock.unlock() }; return _migrationWarning }
    public var dedupeWindow: TimeInterval {
        get { lock.lock(); defer { lock.unlock() }; return _dedupeWindow }
        set { lock.lock(); defer { lock.unlock() }; _dedupeWindow = newValue }
    }

    public init(dir: URL) {
        self.dir = dir
        self.dbURL = dir.appendingPathComponent("agent.sqlite3")
        self.legacyJSONURL = dir.appendingPathComponent("state.json")
        Settings.ensurePrivateDirectory(dir)
        lock.lock()
        defer { lock.unlock() }
        openDatabaseAndMigrate()
        reloadFromDB()
    }

    // MARK: - 数据库初始化与老用户 state.json 无损迁移

    private func openDatabaseAndMigrate() {
        do {
            var config = Configuration()
            config.prepareDatabase { db in
                try db.execute(sql: "PRAGMA journal_mode = WAL")
                try db.execute(sql: "PRAGMA synchronous = FULL")
                try db.execute(sql: "PRAGMA fullfsync = ON")
                try db.execute(sql: "PRAGMA foreign_keys = ON")
                try db.execute(sql: "PRAGMA busy_timeout = 5000")
            }
            let queue = try DatabaseQueue(path: dbURL.path, configuration: config)
            var migrator = DatabaseMigrator()
            migrator.registerMigration("v1_initial") { db in
                try db.execute(sql: """
                    CREATE TABLE IF NOT EXISTS queue_entries (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        value TEXT NOT NULL,
                        infohash TEXT,
                        captured_at TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at REAL NOT NULL,
                        last_error TEXT,
                        created_seq INTEGER NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_entries_infohash
                        ON queue_entries(infohash)
                        WHERE infohash IS NOT NULL;
                    CREATE TABLE IF NOT EXISTS dedupe_history (
                        dedupe_key TEXT PRIMARY KEY,
                        accepted_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS result_records (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        at REAL NOT NULL,
                        kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        detail TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS tracked_jobs (
                        job_key TEXT PRIMARY KEY,
                        id TEXT NOT NULL,
                        server TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        next_check_at REAL NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0
                    );
                    """)
            }
            try migrator.migrate(queue)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dbURL.path)
            self.dbQueue = queue
            self._persistenceFailed = false
            migrateLegacyStateJSONIfNeeded(queue)
        } catch {
            self.dbQueue = nil
            self._persistenceFailed = true
            self._migrationWarning = "SQLite 初始化失败：\(error.localizedDescription)"
        }
    }

    private func migrateLegacyStateJSONIfNeeded(_ queue: DatabaseQueue) {
        guard FileManager.default.fileExists(atPath: legacyJSONURL.path) else { return }
        do {
            let isEmpty: Bool = try queue.read { db in
                let total =
                    (try Int.fetchOne(db, sql: "SELECT COUNT(*) FROM queue_entries") ?? 0)
                    + (try Int.fetchOne(db, sql: "SELECT COUNT(*) FROM dedupe_history") ?? 0)
                    + (try Int.fetchOne(db, sql: "SELECT COUNT(*) FROM result_records") ?? 0)
                    + (try Int.fetchOne(db, sql: "SELECT COUNT(*) FROM tracked_jobs") ?? 0)
                return total == 0
            }
            guard isEmpty else { return }

            let data = try Data(contentsOf: legacyJSONURL)
            let legacy: LegacyPersistedState
            do {
                legacy = try JSONDecoder().decode(LegacyPersistedState.self, from: data)
            } catch {
                let ts = Int(Date().timeIntervalSince1970)
                let corruptURL = dir.appendingPathComponent("state.json.corrupt.\(ts)")
                try? FileManager.default.moveItem(at: legacyJSONURL, to: corruptURL)
                _migrationWarning = "旧队列文件 state.json 损坏，已备份至 \(corruptURL.lastPathComponent)"
                return
            }

            let nowEpoch = Date().timeIntervalSince1970
            try queue.write { db in
                var seenHashes = Set<String>()
                var seq = 1
                for item in legacy.entries.suffix(Self.maxEntries) {
                    let ih = Self.extractNormalizedInfohash(kind: item.kind, value: item.value)
                    if let ih {
                        if seenHashes.contains(ih) { continue }
                        seenHashes.insert(ih)
                    }
                    let entry = QueueEntry(
                        id: item.id, kind: item.kind, value: item.value, infohash: ih,
                        capturedAt: item.capturedAt, attempts: item.attempts,
                        nextAttemptAt: item.nextAttemptAt, lastError: item.lastError
                    )
                    try Self.insertEntry(db, entry: entry, seq: seq, ignore: true)
                    seq += 1
                }
                for (k, v) in legacy.history.sorted(by: { $0.value > $1.value }).prefix(maxHistory) {
                    try db.execute(
                        sql: "INSERT OR REPLACE INTO dedupe_history (dedupe_key, accepted_at) VALUES (?, ?)",
                        arguments: [k, v]
                    )
                }
                for rec in legacy.results.suffix(maxResults) {
                    try Self.insertResult(db, rec)
                }
                for job in (legacy.jobs ?? []) {
                    let tracked = TrackedJob(
                        id: job.id, server: job.server, createdAt: nowEpoch,
                        nextCheckAt: job.nextCheckAt ?? 0, attempts: job.attempts ?? 0
                    )
                    try Self.upsertJob(db, tracked)
                }
            }
            let migratedURL = dir.appendingPathComponent("state.json.migrated")
            try? FileManager.default.removeItem(at: migratedURL)
            try? FileManager.default.moveItem(at: legacyJSONURL, to: migratedURL)
        } catch {
            _migrationWarning = "迁移旧 state.json 失败：\(error.localizedDescription)"
        }
    }

    private func reloadFromDB() {
        guard let queue = dbQueue else { return }
        do {
            try queue.read { db in
                let entryRows = try Row.fetchAll(db, sql: "SELECT * FROM queue_entries ORDER BY created_seq ASC")
                self._entries = entryRows.compactMap { row in
                    guard let kindRaw: String = row["kind"], let kind = ClipKind(rawValue: kindRaw) else { return nil }
                    return QueueEntry(
                        id: row["id"], kind: kind, value: row["value"], infohash: row["infohash"],
                        capturedAt: row["captured_at"], attempts: row["attempts"],
                        nextAttemptAt: row["next_attempt_at"], lastError: row["last_error"]
                    )
                }
                let maxSeq = try Int.fetchOne(db, sql: "SELECT COALESCE(MAX(created_seq), 0) FROM queue_entries") ?? 0
                self.nextSeq = maxSeq + 1

                let histRows = try Row.fetchAll(db, sql: "SELECT dedupe_key, accepted_at FROM dedupe_history")
                self.history = Dictionary(uniqueKeysWithValues: histRows.map {
                    ($0["dedupe_key"] as String, $0["accepted_at"] as Double)
                })

                let resultRows = try Row.fetchAll(db, sql: "SELECT at, kind, status, detail FROM result_records ORDER BY seq ASC")
                self._results = resultRows.map {
                    ResultRecord(at: $0["at"], kind: $0["kind"], status: $0["status"], detail: $0["detail"])
                }

                let jobRows = try Row.fetchAll(db, sql: "SELECT id, server, created_at, next_check_at, attempts FROM tracked_jobs")
                self._jobs = jobRows.map {
                    TrackedJob(id: $0["id"], server: $0["server"], createdAt: $0["created_at"],
                               nextCheckAt: $0["next_check_at"], attempts: $0["attempts"])
                }
            }
            _persistenceFailed = false
        } catch {
            _persistenceFailed = true
        }
    }

    // MARK: - 增量 SQL 辅助

    private static func insertEntry(_ db: Database, entry: QueueEntry, seq: Int, ignore: Bool = false) throws {
        let verb = ignore ? "INSERT OR IGNORE" : "INSERT"
        try db.execute(
            sql: """
                \(verb) INTO queue_entries
                    (id, kind, value, infohash, captured_at, attempts, next_attempt_at, last_error, created_seq)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
            arguments: [
                entry.id, entry.kind.rawValue, entry.value, entry.infohash,
                entry.capturedAt, entry.attempts, entry.nextAttemptAt, entry.lastError, seq,
            ]
        )
    }

    private static func insertResult(_ db: Database, _ rec: ResultRecord) throws {
        try db.execute(
            sql: "INSERT INTO result_records (at, kind, status, detail) VALUES (?, ?, ?, ?)",
            arguments: [rec.at, rec.kind, rec.status, rec.detail]
        )
    }

    private static func trimResults(_ db: Database, maxResults: Int) throws {
        try db.execute(
            sql: """
                DELETE FROM result_records WHERE seq NOT IN (
                    SELECT seq FROM result_records ORDER BY seq DESC LIMIT ?
                )
                """,
            arguments: [maxResults]
        )
    }

    private static func upsertJob(_ db: Database, _ job: TrackedJob) throws {
        try db.execute(
            sql: """
                INSERT OR REPLACE INTO tracked_jobs
                    (job_key, id, server, created_at, next_check_at, attempts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
            arguments: [job.key, job.id, job.server, job.createdAt, job.nextCheckAt, job.attempts]
        )
    }

    @discardableResult
    private func fullRewriteLocked() -> Bool {
        guard !isClosed, let queue = dbQueue else {
            _persistenceFailed = true
            needsFullSync = true
            return false
        }
        let snapshotEntries = Array(_entries.suffix(Self.maxEntries))
        let snapshotHistory = history
        let snapshotResults = Array(_results.suffix(maxResults))
        let snapshotJobs = _jobs
        do {
            try queue.write { db in
                try db.execute(sql: "DELETE FROM queue_entries")
                for (idx, entry) in snapshotEntries.enumerated() {
                    try Self.insertEntry(db, entry: entry, seq: idx + 1, ignore: true)
                }
                try db.execute(sql: "DELETE FROM dedupe_history")
                for (k, v) in snapshotHistory {
                    try db.execute(sql: "INSERT INTO dedupe_history (dedupe_key, accepted_at) VALUES (?, ?)", arguments: [k, v])
                }
                try db.execute(sql: "DELETE FROM result_records")
                for rec in snapshotResults { try Self.insertResult(db, rec) }
                try db.execute(sql: "DELETE FROM tracked_jobs")
                for job in snapshotJobs { try Self.upsertJob(db, job) }
            }
            nextSeq = max(nextSeq, snapshotEntries.count + 1)
            _persistenceFailed = false
            needsFullSync = false
            return true
        } catch {
            _persistenceFailed = true
            needsFullSync = true
            return false
        }
    }

    @discardableResult
    private func writeTx(markDirtyOnFailure: Bool = true, _ body: (Database) throws -> Void) -> Bool {
        guard !isClosed, let queue = dbQueue else {
            _persistenceFailed = true
            if markDirtyOnFailure { needsFullSync = true }
            return false
        }
        if needsFullSync {
            return fullRewriteLocked()
        }
        do {
            try queue.write(body)
            _persistenceFailed = false
            return true
        } catch {
            _persistenceFailed = true
            if markDirtyOnFailure { needsFullSync = true }
            return false
        }
    }

    public static func extractNormalizedInfohash(kind: ClipKind, value: String) -> String? {
        guard kind == .magnet else { return nil }
        return Classifier.infohash(fromMagnet: value)
    }

    // MARK: - 去重

    private func dedupeKeys(for item: ClipItem) -> [String] {
        var keys = ["d:\(item.digest)"]
        if let infohash = item.infohash { keys.append("ih:\(infohash)") }
        return keys
    }

    public func shouldAccept(_ item: ClipItem, now: Double) -> Bool {
        lock.lock(); defer { lock.unlock() }
        for key in dedupeKeys(for: item) {
            if let last = history[key], now - last < _dedupeWindow { return false }
        }
        if let infohash = item.infohash, _entries.contains(where: { $0.infohash == infohash }) {
            return false
        }
        return true
    }

    public func noteAccepted(_ item: ClipItem, now: Double) {
        lock.lock(); defer { lock.unlock() }
        let keys = dedupeKeys(for: item)
        for key in keys { history[key] = now }
        let trimmed = trimHistory()
        writeTx { db in
            for key in keys {
                try db.execute(
                    sql: "INSERT OR REPLACE INTO dedupe_history (dedupe_key, accepted_at) VALUES (?, ?)",
                    arguments: [key, now]
                )
            }
            if trimmed {
                try db.execute(
                    sql: """
                        DELETE FROM dedupe_history WHERE dedupe_key NOT IN (
                            SELECT dedupe_key FROM dedupe_history ORDER BY accepted_at DESC, dedupe_key ASC LIMIT ?
                        )
                        """,
                    arguments: [maxHistory]
                )
            }
        }
    }

    @discardableResult
    public func enqueue(_ item: ClipItem, now: Double, nextAttemptAt: Double) -> QueueEntry {
        lock.lock(); defer { lock.unlock() }
        if let ih = item.infohash, let existing = _entries.first(where: { $0.infohash == ih }) {
            return existing
        }
        let entry = QueueEntry(
            id: UUID().uuidString,
            kind: item.kind,
            value: item.value,
            infohash: item.infohash,
            capturedAt: Date(timeIntervalSince1970: now).formatted(.iso8601),
            attempts: 0,
            nextAttemptAt: nextAttemptAt,
            lastError: nil
        )
        let seq = nextSeq
        nextSeq += 1
        _entries.append(entry)
        var evictedIDs: [String] = []
        if _entries.count > Self.maxEntries {
            let overflow = _entries.count - Self.maxEntries
            evictedIDs = _entries.prefix(overflow).map { $0.id }
            _entries.removeFirst(overflow)
        }
        let keys = dedupeKeys(for: item)
        for key in keys { history[key] = now }
        let trimmedHistory = trimHistory()
        writeTx { db in
            try Self.insertEntry(db, entry: entry, seq: seq)
            for id in evictedIDs {
                try db.execute(sql: "DELETE FROM queue_entries WHERE id = ?", arguments: [id])
            }
            for key in keys {
                try db.execute(
                    sql: "INSERT OR REPLACE INTO dedupe_history (dedupe_key, accepted_at) VALUES (?, ?)",
                    arguments: [key, now]
                )
            }
            if trimmedHistory {
                try db.execute(
                    sql: """
                        DELETE FROM dedupe_history WHERE dedupe_key NOT IN (
                            SELECT dedupe_key FROM dedupe_history ORDER BY accepted_at DESC, dedupe_key ASC LIMIT ?
                        )
                        """,
                    arguments: [maxHistory]
                )
            }
        }
        return entry
    }

    // MARK: - 发送与任务追踪

    public func nextReady(now: Double) -> QueueEntry? {
        lock.lock(); defer { lock.unlock() }
        return _entries.filter { $0.nextAttemptAt <= now }.min(by: { $0.nextAttemptAt < $1.nextAttemptAt })
    }

    @discardableResult
    public func markSent(_ id: String, result: ResultRecord, tracking job: TrackedJob? = nil) -> Bool {
        lock.lock(); defer { lock.unlock() }
        let previous = (_entries, _results, _jobs)
        var upsertedJob: TrackedJob?
        if let job {
            if let existingIndex = _jobs.firstIndex(where: { $0.key == job.key }) {
                _jobs[existingIndex].createdAt = job.createdAt
                _jobs[existingIndex].nextCheckAt = job.nextCheckAt
                _jobs[existingIndex].attempts = job.attempts
                upsertedJob = _jobs[existingIndex]
            } else {
                _jobs.append(job)
                upsertedJob = job
            }
        }
        _entries.removeAll { $0.id == id }
        let needsTrim = appendResult(result)
        guard writeTx(markDirtyOnFailure: false, { db in
            try db.execute(sql: "DELETE FROM queue_entries WHERE id = ?", arguments: [id])
            if let upsertedJob { try Self.upsertJob(db, upsertedJob) }
            try Self.insertResult(db, result)
            if needsTrim { try Self.trimResults(db, maxResults: maxResults) }
        }) else {
            (_entries, _results, _jobs) = previous
            return false
        }
        return true
    }

    public func nextJob(server: String, now: Double) -> TrackedJob? {
        lock.lock(); defer { lock.unlock() }
        return _jobs.filter { $0.server == server && $0.nextCheckAt <= now }.min { $0.nextCheckAt < $1.nextCheckAt }
    }

    public func deferJob(_ key: String, until: Double, failed: Bool) {
        lock.lock(); defer { lock.unlock() }
        guard let index = _jobs.firstIndex(where: { $0.key == key }) else { return }
        _jobs[index].nextCheckAt = until
        _jobs[index].attempts = failed ? _jobs[index].attempts + 1 : 0
        let attempts = _jobs[index].attempts
        writeTx { db in
            try db.execute(
                sql: "UPDATE tracked_jobs SET next_check_at = ?, attempts = ? WHERE job_key = ?",
                arguments: [until, attempts, key]
            )
        }
    }

    @discardableResult
    public func finishJob(_ key: String, result: ResultRecord) -> Bool {
        lock.lock(); defer { lock.unlock() }
        let previous = (_jobs, _results)
        _jobs.removeAll { $0.key == key }
        let needsTrim = appendResult(result)
        guard writeTx(markDirtyOnFailure: false, { db in
            try db.execute(sql: "DELETE FROM tracked_jobs WHERE job_key = ?", arguments: [key])
            try Self.insertResult(db, result)
            if needsTrim { try Self.trimResults(db, maxResults: maxResults) }
        }) else {
            (_jobs, _results) = previous
            return false
        }
        return true
    }

    @discardableResult
    public func pruneExpiredJobs(
        now: Double,
        maxAge: TimeInterval,
        excludingKeys: Set<String> = []
    ) -> Int {
        lock.lock(); defer { lock.unlock() }
        let expired = _jobs.filter { !excludingKeys.contains($0.key) && (now - $0.createdAt) >= maxAge }
        guard !expired.isEmpty else { return 0 }
        let previous = (_jobs, _results)
        let expiredKeys = Set(expired.map { $0.key })
        _jobs.removeAll { expiredKeys.contains($0.key) }
        var inserted: [ResultRecord] = []
        var needsTrim = false
        for _ in expired {
            let rec = ResultRecord(at: now, kind: "url", status: "error", detail: "网页任务超过 24 小时未完成，已停止轮询")
            inserted.append(rec)
            if appendResult(rec) { needsTrim = true }
        }
        guard writeTx(markDirtyOnFailure: false, { db in
            for key in expiredKeys {
                try db.execute(sql: "DELETE FROM tracked_jobs WHERE job_key = ?", arguments: [key])
            }
            for rec in inserted { try Self.insertResult(db, rec) }
            if needsTrim { try Self.trimResults(db, maxResults: maxResults) }
        }) else {
            (_jobs, _results) = previous
            return 0
        }
        return expired.count
    }

    public func markFailed(_ id: String, error: String, now: Double, retryIn: TimeInterval) {
        lock.lock(); defer { lock.unlock() }
        guard let idx = _entries.firstIndex(where: { $0.id == id }) else { return }
        _entries[idx].attempts += 1
        _entries[idx].lastError = error
        _entries[idx].nextAttemptAt = now + retryIn
        let updated = _entries[idx]
        writeTx { db in
            try db.execute(
                sql: "UPDATE queue_entries SET attempts = ?, last_error = ?, next_attempt_at = ? WHERE id = ?",
                arguments: [updated.attempts, updated.lastError, updated.nextAttemptAt, id]
            )
        }
    }

    public func kickAll(now: Double) {
        lock.lock(); defer { lock.unlock() }
        for idx in _entries.indices { _entries[idx].nextAttemptAt = now }
        for idx in _jobs.indices { _jobs[idx].nextCheckAt = now }
        writeTx { db in
            try db.execute(sql: "UPDATE queue_entries SET next_attempt_at = ?", arguments: [now])
            try db.execute(sql: "UPDATE tracked_jobs SET next_check_at = ?", arguments: [now])
        }
    }

    public func record(_ result: ResultRecord) {
        lock.lock(); defer { lock.unlock() }
        let needsTrim = appendResult(result)
        writeTx { db in
            try Self.insertResult(db, result)
            if needsTrim { try Self.trimResults(db, maxResults: maxResults) }
        }
    }

    private func appendResult(_ result: ResultRecord) -> Bool {
        _results.append(result)
        if _results.count > maxResults {
            _results.removeFirst(_results.count - maxResults)
            return true
        }
        return false
    }

    @discardableResult
    private func trimHistory() -> Bool {
        guard history.count > maxHistory else { return false }
        let sorted = history.sorted {
            $0.value != $1.value ? $0.value > $1.value : $0.key < $1.key
        }
        history = Dictionary(uniqueKeysWithValues: sorted.prefix(maxHistory).map { ($0.key, $0.value) })
        return true
    }

    // MARK: - 显式全量落盘兜底（所有写方法已实时增量落盘；仅持久化曾失败时全量重写）

    @discardableResult
    public func save() -> Bool {
        lock.lock(); defer { lock.unlock() }
        guard !isClosed, dbQueue != nil else {
            _persistenceFailed = true
            needsFullSync = true
            return false
        }
        if !_persistenceFailed && !needsFullSync { return true }
        return fullRewriteLocked()
    }

    /// 关闭底层 SQLite 连接并禁止后续写入（供退出/卸载删除 supportDir 前调用）。
    public func close() {
        lock.lock()
        defer { lock.unlock() }
        guard !isClosed else { return }
        isClosed = true
        let queue = dbQueue
        dbQueue = nil
        try? queue?.close()
    }
}
