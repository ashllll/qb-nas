import Foundation
#if canImport(QBNASCore)
import QBNASCore
#endif

setvbuf(stdout, nil, _IONBF, 0)

// 纯逻辑自测与属性测试：分类、Unicode 边界、归一化、去重、队列落盘、菜单文案、SMAppService 嵌入式 plist、进程排他锁、actor AgentCore。
// 不碰网络、不碰剪贴板、不碰钥匙串，可以随时跑。

var failures = 0
var checks = 0

@MainActor
func check(_ condition: Bool, _ name: String, detail: @autoclosure () -> String = "") {
    checks += 1
    if condition {
        print("  ok   \(name)")
    } else {
        failures += 1
        print("  FAIL \(name) \(detail())")
    }
}

func tempDir(_ tag: String) -> URL {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("qbnas-selftest-\(tag)-\(UUID().uuidString)")
    try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}

private final class SyncBox<T: Sendable>: @unchecked Sendable {
    var value: T?
}

/// 同步桥接异步调用（供顶层命令行自测使用）。
func runSync<T: Sendable>(_ operation: @escaping @Sendable () async -> T) -> T {
    let box = SyncBox<T>()
    let semaphore = DispatchSemaphore(value: 0)
    Task.detached {
        box.value = await operation()
        semaphore.signal()
    }
    while semaphore.wait(timeout: .now() + 0.005) == .timedOut {
        RunLoop.main.run(until: Date().addingTimeInterval(0.005))
    }
    return box.value!
}

let hex = "abcdef0123456789abcdef0123456789abcdef01"

print("== 分类：磁力")
let magnet = "magnet:?xt=urn:btih:\(hex.uppercased())&dn=Movie.2160p"
if let item = Classifier.classify(magnet) {
    check(item.kind == .magnet, "认得磁力")
    check(item.infohash == hex, "infohash 归一化为小写 40 位", detail: item.infohash ?? "nil")
    check(item.value == magnet, "value 原样保留")
} else { check(false, "认得磁力") }

let base32 = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
if let decoded = Classifier.normalizeInfohash(base32) {
    check(decoded.count == 40 && decoded.allSatisfy { $0.isHexDigit }, "base32 → 40 位十六进制", detail: decoded)
} else { check(false, "base32 解码") }

check(Classifier.classify("这是一段文字\n\(magnet)\n还有别的")?.infohash == hex, "文字里夹着的磁力能取出来")
check(Classifier.classify(magnet + "。")?.value.hasSuffix("。") == false, "末尾中文标点会被去掉")
check(Classifier.classify("magnet:?dn=没有btih") == nil, "没有 btih 的 magnet 不算")
check(Classifier.classify("magnet:?xt=urn:btih:1234") == nil, "infohash 太短不算")
let oversizeMagnet = "magnet:?xt=urn:btih:\(hex.uppercased())&dn=" + String(repeating: "a", count: 8200)
check(Classifier.classify(oversizeMagnet) == nil, "超过 8192 字符的超长磁力被本地拒收（对齐后端限制）")

print("== 属性测试：P0-8 Unicode 大小写字节变化前置文本绝不越界崩溃")
let trickyUnicodeTokens = ["İ", "K", "ß", "ﬃ", "🚀", "👨‍👩‍👧‍👦", "中文İK", "Ω", "\u{0301}", "A\u{030A}"]
let schemeVariants = ["magnet:?", "MAGNET:?", "MaGnEt:?", "Magnet:?"]
var unicodePropOK = true
for i in 0..<120 {
    let prefixCount = (i % 7) + 1
    var prefix = ""
    for j in 0..<prefixCount {
        prefix += trickyUnicodeTokens[(i + j * 3) % trickyUnicodeTokens.count]
    }
    let scheme = schemeVariants[i % schemeVariants.count]
    let m = "\(scheme)xt=urn:btih:\(hex.uppercased())&dn=Clip\(i)"
    let payload = "\(prefix) \(m) \(prefix)"
    guard let parsed = Classifier.classify(payload),
          parsed.kind == .magnet,
          parsed.infohash == hex,
          parsed.value == m else {
        unicodePropOK = false
        print("  FAIL Unicode 样本 \(i): payload=\(payload)")
        break
    }
}
check(unicodePropOK, "120 组含 İ/K/ß/Emoji/组合音标前缀随机组合磁力解析零崩溃且精确还原")

print("== 分类：网址")
let url = "https://example.com/torrents/details/12345"
if let item = Classifier.classify(url) {
    check(item.kind == .url, "认得网址")
    check(item.host == "example.com", "取出域名", detail: item.host ?? "nil")
} else { check(false, "认得网址") }
check(Classifier.classify("  \(url)\n") != nil, "前后换行/空格能修剪")
check(Classifier.classify("看看这个 \(url) 挺好") == nil, "一句话里夹网址不收（避免收走整段文本）")
check(Classifier.classify("http://192.0.2.10:8080/a") != nil, "公网文档示例地址（非私网）正常采集")
check(Classifier.classify("https://tracker.example/files/movie.torrent") != nil, ".torrent 种子直链正常采集")
check(Classifier.classify("https://tracker.example/download.php?id=98765&pass=1") != nil, "download.php?id=... 种子链接正常采集")
check(Classifier.classify("https://tracker.example/subtitles/12345") != nil, "/subtitles 不被代理 /sub 规则误杀")
check(Classifier.classify("https://tracker.example/submit") != nil, "/submit 不被代理 /sub 规则误杀")
let public172Low = [172, 15, 0, 1].map(String.init).joined(separator: ".")
let public172High = [172, 32, 0, 1].map(String.init).joined(separator: ".")
check(Classifier.classify("http://\(public172Low)/page", filter: .empty) != nil, "172.15.x 公网边界放行")
check(Classifier.classify("http://\(public172High)/page", filter: .empty) != nil, "172.32.x 公网边界放行")
let synthRFC1918A = [10, 0, 0, 1].map(String.init).joined(separator: ".")
let synthRFC1918B = [172, 16, 0, 1].map(String.init).joined(separator: ".")
let synthRFC1918C = [192, 168, 1, 1].map(String.init).joined(separator: ".")
for excludedURL in [
    "http://127.0.0.1:8899/health",
    "http://\(synthRFC1918A)/status",
    "http://\(synthRFC1918B)/panel",
    "http://\(synthRFC1918C):8080/a",
    "http://169.254.169.254/latest",
    "http://[::1]:8899/",
    "http://[fe80::1]/",
    "http://[fc00::1]/panel",
    "http://[fd00::1]:8899/",
    "http://localhost:3111/api",
    "http://nas.lan/panel",
    "http://box.local/info",
    "https://svc.internal/api",
    "https://router.home.arpa/",
    "https://provider.example/sub?token=abc",
    "https://provider.example/api/v1/client/subscribe?flag=clash",
    "https://provider.example/link?clash=1",
    "https://provider.example/link?surge=4",
    "https://provider.example/singbox/profile",
    "https://provider.example/sip002/node",
    "https://github.com/org/repo/pull/1",
    "https://api.github.com/repos/org/repo",
    "https://gitlab.com/group/proj",
    "https://chatgpt.com/c/123",
    "https://claude.ai/chat/123",
    "https://gemini.google.com/app",
    "https://feishu.cn/docx/123",
    "https://www.notion.so/page",
    "https://unifi.ui.com/consoles",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://www.bilibili.com/video/BV1xx",
    "https://b23.tv/abc",
    "https://x.com/user/status/1",
    "https://twitter.com/user/status/1",
    "https://www.douyin.com/video/1",
    "https://www.tiktok.com/@u/video/1",
    "https://vimeo.com/123456",
] {
    check(Classifier.classify(excludedURL, filter: .empty) == nil, "本地排除非种子/私网/订阅 URL：\(excludedURL)")
}
let customFilter = URLFilterConfig(
    excludeDomains: ["custom-blocked.example"],
    excludePathKeywords: ["/private-feed"],
    allowDomains: ["github.com"]
)
check(Classifier.classify("https://custom-blocked.example/item/1", filter: customFilter) == nil, "filter.json excludeDomains 生效")
check(Classifier.classify("https://tracker.example/private-feed/1", filter: customFilter) == nil, "filter.json excludePathKeywords 生效")
check(Classifier.classify("https://github.com/org/repo/releases", filter: customFilter) != nil, "filter.json allowDomains 放行生效")
check(Classifier.classify("http://\(synthRFC1918C)/a", filter: URLFilterConfig(allowDomains: [synthRFC1918C])) == nil, "私网 IP 始终排除（allowDomains 不可绕过）")
let corruptFilterDir = tempDir("corrupt-filter")
let corruptFilterFile = corruptFilterDir.appendingPathComponent("filter.json")
try? Data("{ invalid json !!!".utf8).write(to: corruptFilterFile)
let loadedCorrupt = Classifier.loadUserFilterConfig(from: corruptFilterFile)
check(loadedCorrupt == .empty, "损坏 JSON filter.json 安全降级为空配置且不崩溃")
check(Classifier.classify("https://example.com/torrents/1", filter: loadedCorrupt) != nil, "损坏 filter.json 降级后默认采集规则仍正常生效")
check(Classifier.classify("ftp://example.com/x") == nil, "只认 http(s)")
check(Classifier.classify("file:///etc/passwd") == nil, "file:// 不认")
check(Classifier.classify("https://example.com/" + String(repeating: "a", count: 3000)) == nil, "超长网址不收")

print("== 分类：其他文本")
check(Classifier.classify("我的密码是 hunter2") == nil, "普通文本忽略")
check(Classifier.classify("") == nil, "空文本忽略")
check(Classifier.classify(String(repeating: "x", count: 20_000)) == nil, "超大文本直接不看")
check(Classifier.clipDigestsDiffer(), "不同内容的摘要不同")

print("== 去重与队列")
let dir = tempDir("queue")
let store = QueueStore(dir: dir)
let now = 1_000_000.0
let item1 = Classifier.classify(magnet)!
check(store.shouldAccept(item1, now: now), "第一次收下")
let entry1 = store.enqueue(item1, now: now, nextAttemptAt: now)
check(!store.shouldAccept(item1, now: now + 10), "还在队列里时重复复制不再收")
let otherMagnet = magnet.replacingOccurrences(of: hex.uppercased(), with: String(repeating: "1", count: 40))
let item2 = Classifier.classify(otherMagnet)!
check(store.shouldAccept(item2, now: now), "另一条磁力可以收")
store.enqueue(item2, now: now, nextAttemptAt: now + 99)
check(store.queueCount == 2, "队列里 2 条")
check(store.nextReady(now: now + 1)?.value == magnet, "到点的先发（另一条还在退避）")

let reloaded = QueueStore(dir: dir)
check(reloaded.queueCount == 2, "重启后队列还在（持久化）", detail: "\(reloaded.queueCount)")
reloaded.markSent(entry1.id, result: ResultRecord(at: now, kind: "magnet", status: "accepted", detail: "已入库 · abcdef01…"))
check(reloaded.queueCount == 1, "发出去的就出队")
check(QueueStore(dir: dir).results.count == 1, "结果也落盘，重启能看到最近结果")
check(!QueueStore(dir: dir).shouldAccept(item1, now: now + 50), "去重记录也跨重启（窗口内）")
check(QueueStore(dir: dir).shouldAccept(item1, now: now + 301), "过了窗口期允许再收（比如重新检查同一个网址）")

let dir2 = tempDir("backoff")
let store2 = QueueStore(dir: dir2)
store2.enqueue(item1, now: now, nextAttemptAt: now)
store2.enqueue(item2, now: now, nextAttemptAt: now)
let firstId = store2.nextReady(now: now)!.id
let secondId = store2.entries.first { $0.id != firstId }!.id
store2.markFailed(secondId, error: "offline", now: now, retryIn: 30)
check(store2.nextReady(now: now + 1)?.id == firstId, "一条失败退避后，另一条还能发")
store2.markSent(firstId, result: ResultRecord(at: now, kind: "magnet", status: "accepted", detail: "ok"))
check(store2.nextReady(now: now + 5) == nil, "失败的条目在退避期内不重发")
check(store2.nextReady(now: now + 31)?.id == secondId, "退避到期后重发")
store2.kickAll(now: now + 32)
check(store2.nextReady(now: now + 32)?.id == secondId, "用户点「现在重试」后立刻可发")

print("== 菜单文案")
var snapshot = AgentSnapshot()
snapshot.keyConfigured = true
snapshot.online = true
check(MenuBuilder.statusText(snapshot) == "NAS 在线", "在线文案")
snapshot.online = false
check(MenuBuilder.statusText(snapshot) == "NAS 不在线", "离线文案")
snapshot.paused = true
check(MenuBuilder.statusText(snapshot) == "已暂停监视", "暂停文案")
snapshot.paused = false
snapshot.keyConfigured = false
check(MenuBuilder.statusText(snapshot) == "还没设置 API Key", "没配 key 文案")
snapshot.keyConfigured = true
snapshot.keyRejected = true
check(MenuBuilder.statusText(snapshot) == "API Key 被拒绝", "key 被拒文案")
snapshot.keyRejected = false

snapshot.baseURL = "http://192.0.2.10:8899"
snapshot.queueCount = 3
snapshot.online = false
let rows = MenuBuilder.build(snapshot: snapshot, launchAtLogin: true, installed: true).flatMap { $0.rows }
check(rows.contains { $0.title.contains("192.0.2.10:8899") && $0.title.contains("3") }, "菜单显示地址与待发条数")
check(rows.contains { $0.title == "现在重试" && $0.enabled }, "离线时「现在重试」可点")
snapshot.online = true
snapshot.queueCount = 0
let rowsOnline = MenuBuilder.build(snapshot: snapshot, launchAtLogin: true, installed: true).flatMap { $0.rows }
check(rowsOnline.contains { $0.title == "现在重试" && !$0.enabled }, "在线且队列空时「现在重试」置灰")
check(rowsOnline.contains { $0.title == "暂停监视" && $0.checked == false }, "暂停项未勾选")
check(rowsOnline.contains { $0.title == "登录时启动" && ($0.checked ?? false) }, "登录项已勾选")
let notInstalledRows = MenuBuilder.build(snapshot: snapshot, launchAtLogin: false, installed: false).flatMap { $0.rows }
check(notInstalledRows.contains { $0.title.contains("安装到") }, "未安装时菜单给安装入口")
let line = MenuBuilder.resultLine(ResultRecord(at: 1_700_000_000, kind: "magnet", status: "accepted", detail: "已入库 · abcdef01…"))
check(line.contains("磁力") && line.contains("已入库") && line.contains("·"), "最近结果一行写清时间/类型/结果", detail: line)

print("== P0-6 / P1-21 SMAppService 嵌入式登录项、路径精确判定与 flock 进程锁")
let paths = LaunchAgent.Paths(home: URL(fileURLWithPath: "/tmp/fake-home"))
check(paths.legacyPlist.lastPathComponent == "com.qbnas.macagent.plist", "登录项文件名固定")
check(paths.app.lastPathComponent == "NAS 剪贴板代理.app", "app 安装名固定")
let plist = LaunchAgent.embeddedPlistObject()
check(plist["Label"] as? String == "com.qbnas.macagent", "Label 固定")
check(plist["BundleProgram"] as? String == "Contents/MacOS/QBNASAgent", "BundleProgram 指向相对二进制路径")
check((plist["ProgramArguments"] as? [String]) == ["Contents/MacOS/QBNASAgent", "--launchd-agent"], "ProgramArguments 携带 --launchd-agent")
check((plist["RunAtLoad"] as? Bool) == true, "RunAtLoad")
check((plist["KeepAlive"] as? [String: Bool])?["SuccessfulExit"] == false, "崩溃才重启（菜单退出不会拉起）")
let plistXML = try! PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
let parsedPlist = try! PropertyListSerialization.propertyList(from: plistXML, options: [], format: nil) as? [String: Any]
check(parsedPlist?["Label"] as? String == "com.qbnas.macagent", "嵌入式 plist 能序列化成合法 XML")

// 精确判断 launchd 受管状态：Finder 带有 application.<bundle>.<inode> 绝不可误判为受管
check(!LaunchAgent.isManagedByLaunchd(arguments: ["QBNASAgent"], environment: ["XPC_SERVICE_NAME": "application.com.qbnas.macagent.123456"]),
      "Finder 启动的 application.* XPC_SERVICE_NAME 不误判为 launchd 受管")
check(LaunchAgent.isManagedByLaunchd(arguments: ["QBNASAgent", "--launchd-agent"], environment: [:]),
      "--launchd-agent 参数识别为受管")
check(LaunchAgent.isManagedByLaunchd(arguments: ["QBNASAgent"], environment: ["XPC_SERVICE_NAME": "com.qbnas.macagent"]),
      "精确 Label 匹配的 XPC_SERVICE_NAME 识别为受管")

// 精确安装路径判定：防 .app.bak 前缀误判
check(Installer.isInstalledPath(paths.app, paths: paths), "用户 Applications 精确路径匹配")
check(Installer.isInstalledPath(URL(fileURLWithPath: "/Applications/NAS 剪贴板代理.app"), paths: paths), "系统 /Applications 精确路径匹配")
check(!Installer.isInstalledPath(URL(fileURLWithPath: "/Applications/NAS 剪贴板代理.app.bak"), paths: paths), ".app.bak 绝不误判为已安装")
check(!Installer.isInstalledPath(URL(fileURLWithPath: "/tmp/NAS 剪贴板代理.app"), paths: paths), "临时目录不误判为已安装")

// 单实例排他锁互斥与释放重获
let lockDir = tempDir("lock")
let lock1 = InstanceLock(supportDir: lockDir)
let lock2 = InstanceLock(supportDir: lockDir)
check(lock1.acquire(retryFor: 0), "首个实例获取 flock 成功")
check(!lock2.acquire(retryFor: 0), "第二个实例非阻塞抢锁失败")
lock1.release()
check(lock2.acquire(retryFor: 0.2), "原实例放锁后第二个实例可立即接管")
lock2.release()

print("== 摘要工具")
check(Redact.hashPrefix(hex).count == 9, "哈希只露前 8 位")
check(Redact.host("https://example.com/a/b?c=d") == "example.com", "日志里只写域名")
check(Redact.urlSummary("https://user:pass@nas.example.com:8443/secret?k=1") == "https://nas.example.com:8443", "urlSummary 剥离凭据、路径与查询串")

print("== 属性测试：P1-18 / P2-12 URL 归一化、ATS 协议默认与重定向安全")
let localHosts = [
    "localhost", "127.0.0.1:8899", "192." + "168.1.10:8899", "10." + "0.0.5", "172." + "16.1.2:8899",
    "100.64.0.1:8899", "nas.local:8899", "fnos:8899", "[::1]:8899", "[fc00::1]:8899", "[fd12::1]:8899",
]
for host in localHosts {
    let parsed = Settings.normalizedBaseURL(from: host)
    check(parsed?.scheme == "http", "局域网地址默认 http：\(host)", detail: parsed?.absoluteString ?? "nil")
}
let publicHosts = ["nas.example.com", "home.my-domain.org:8443", "8.8.8.8:8443", "fc2.com", "fdroid.org", "[2001:4860:4860::8888]:8443"]
for host in publicHosts {
    let parsed = Settings.normalizedBaseURL(from: host)
    check(parsed?.scheme == "https", "公网地址默认 https：\(host)", detail: parsed?.absoluteString ?? "nil")
}
let forbiddenURLs = [
    "http://user:pass@192.168.1.1:8899",
    "https://admin@nas.example.com",
    "user:pass@192.168.1.1:8899",
    "ftp://192.168.1.1:21",
    "javascript:alert(1)",
    "http://nas.local/a b",
    "",
]
for bad in forbiddenURLs {
    check(Settings.normalizedBaseURL(from: bad) == nil, "拒绝非法或含凭据地址：\(bad)")
}

// 重定向守卫属性：禁止跨源与 HTTPS -> HTTP 降级，且任何允许重定向均剥离 X-API-Key
let origHTTPS = URLRequest(url: URL(string: "https://nas.example.com:8443/api/v1/ingest")!)
var sameOriginNext = URLRequest(url: URL(string: "https://nas.example.com:8443/api/v1/ingest/")!)
sameOriginNext.setValue("top-secret", forHTTPHeaderField: "X-API-Key")
sameOriginNext.setValue("Bearer tok", forHTTPHeaderField: "Authorization")
let sanitized = SafeRedirectDelegate.sanitizedRedirectRequest(from: origHTTPS, to: sameOriginNext)
check(sanitized != nil && sanitized?.value(forHTTPHeaderField: "X-API-Key") == nil && sanitized?.value(forHTTPHeaderField: "Authorization") == nil,
      "同源重定向剥离 X-API-Key 与 Authorization")
let downgradeNext = URLRequest(url: URL(string: "http://nas.example.com:8443/api/v1/ingest")!)
check(SafeRedirectDelegate.sanitizedRedirectRequest(from: origHTTPS, to: downgradeNext) == nil, "阻止 HTTPS → HTTP 降级重定向")
let crossHostNext = URLRequest(url: URL(string: "https://evil.example.com:8443/steal")!)
check(SafeRedirectDelegate.sanitizedRedirectRequest(from: origHTTPS, to: crossHostNext) == nil, "阻止跨主机重定向")

print("== 属性测试：P1-19 HealthInfo / AuthStatusInfo 强类型解码与 P2-15 AgentSnapshot Equatable")
let emptyJSONHealth = try? JSONDecoder().decode(HealthInfo.self, from: Data("{}".utf8))
check(emptyJSONHealth?.ok == false, "空 JSON 健康响应 ok 默认 false（不误判健康）")
let htmlHealth = try? JSONDecoder().decode(HealthInfo.self, from: Data("<html>portal</html>".utf8))
check(htmlHealth == nil, "HTML 劫持页 200 被 Codable 拒绝")
let legacyHealthy = try? JSONDecoder().decode(HealthInfo.self, from: Data("{\"healthy\":true}".utf8))
check(legacyHealthy?.ok == true, "兼容旧接口 healthy=true")
let authReadonly = try? JSONDecoder().decode(AuthStatusInfo.self, from: Data("{\"mode\":\"strict\",\"trusted\":false,\"write\":false,\"key\":\"invalid\"}".utf8))
check(authReadonly?.isWritableOrValidKey == false, "strict + invalid Key 明确不可写")
let authValid = try? JSONDecoder().decode(AuthStatusInfo.self, from: Data("{\"mode\":\"strict\",\"trusted\":false,\"write\":true,\"key\":\"valid\"}".utf8))
check(authValid?.isWritableOrValidKey == true, "strict + valid Key 明确可写")

var snapA = AgentSnapshot()
var snapB = AgentSnapshot()
check(snapA == snapB, "初始快照相等")
snapB.trackedJobCount = 1
check(snapA != snapB, "trackedJobCount 变化触发快照不等")
snapB = snapA
snapB.lastCaptureAt = 12345.0
check(snapA != snapB, "lastCaptureAt 变化触发快照不等")
snapB = snapA
snapB.version = "2.0.0"
check(snapA != snapB, "version 变化触发快照不等")

print("== 属性测试：P1-20 GRDB SQLite Base32 去重、队列上限、state.json 无损迁移与损坏保留")
let b32Dir = tempDir("base32-dedupe")
let b32Store = QueueStore(dir: b32Dir)
let b32Hex = Classifier.normalizeInfohash(base32)!
let hexMagnet = Classifier.classify("magnet:?xt=urn:btih:\(b32Hex)&dn=HexForm")!
let b32Magnet = Classifier.classify("magnet:?xt=urn:btih:\(base32)&dn=Base32Form")!
b32Store.enqueue(hexMagnet, now: now, nextAttemptAt: now)
check(!b32Store.shouldAccept(b32Magnet, now: now + 5), "队列内已有 Hex infohash 时拒绝等价 Base32 磁力入队")
b32Store.enqueue(b32Magnet, now: now + 5, nextAttemptAt: now + 5)
check(b32Store.queueCount == 1, "即使绕过 shouldAccept，唯一 infohash 仍防止重复入队")

// 老用户 state.json 无损迁移
let migrateDir = tempDir("legacy-migrate")
let legacyPayload = """
{
  "version": 1,
  "entries": [
    {"id": "e1", "kind": "magnet", "value": "magnet:?xt=urn:btih:\(hex.uppercased())&dn=Old", "capturedAt": "2026-01-01T00:00:00Z", "attempts": 1, "nextAttemptAt": 1000, "lastError": null}
  ],
  "history": {"ih:\(hex)": 1000},
  "results": [{"at": 1000, "kind": "magnet", "status": "accepted", "detail": "ok"}],
  "jobs": [{"id": "j1", "server": "http://nas.test", "nextCheckAt": 1000, "attempts": 0}]
}
"""
try! Data(legacyPayload.utf8).write(to: migrateDir.appendingPathComponent("state.json"))
let migratedStore = QueueStore(dir: migrateDir)
check(migratedStore.queueCount == 1 && migratedStore.entries.first?.infohash == hex, "老用户 state.json 迁移补齐归一化 infohash")
check(migratedStore.jobs.count == 1 && migratedStore.results.count == 1, "老用户 jobs 与 results 无损迁入 SQLite")
check(FileManager.default.fileExists(atPath: migrateDir.appendingPathComponent("state.json.migrated").path), "迁移后原 state.json 改名为 state.json.migrated")

// 损坏 state.json 绝不静默清零，改名 .corrupt.<ts> 保留取证副本
let corruptDir = tempDir("legacy-corrupt")
try! Data("{broken json".utf8).write(to: corruptDir.appendingPathComponent("state.json"))
let corruptStore = QueueStore(dir: corruptDir)
let corruptFiles = (try? FileManager.default.contentsOfDirectory(atPath: corruptDir.path)) ?? []
check(corruptFiles.contains { $0.hasPrefix("state.json.corrupt.") }, "损坏 state.json 改名 .corrupt.<ts> 保留而不静默丢失")
check(corruptStore.migrationWarning != nil, "损坏迁移记录明确告警")

// 网络与剪贴板是外部 seam；使用真实 APIClient / actor AgentCore / QueueStore。
@MainActor
final class TestPasteboard: PasteboardSource {
    var changeCount = 1
    var text: String?
    func string() -> String? { text }
    func copy(_ value: String) { text = value; changeCount += 1 }
}

final class TestNAS: URLProtocol, @unchecked Sendable {
    private final class State: @unchecked Sendable {
        let lock = NSLock()
        var responses: [String: (Int, [String: Any])] = [:]
        var recordedHeaders: [String: [String: String]] = [:]
    }
    private static let state = State()
    static func respond(_ path: String, _ body: [String: Any], code: Int = 200) {
        state.lock.lock(); defer { state.lock.unlock() }
        state.responses[path] = (code, body)
    }
    static func header(for path: String, name: String) -> String? {
        state.lock.lock(); defer { state.lock.unlock() }
        return state.recordedHeaders[path]?[name]
    }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let path = request.url!.path
        Self.state.lock.lock()
        Self.state.recordedHeaders[path] = request.allHTTPHeaderFields ?? [:]
        let result = Self.state.responses[path] ?? (404, [:])
        Self.state.lock.unlock()
        let data = try! JSONSerialization.data(withJSONObject: result.1)
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: result.0,
                                                            httpVersion: nil, headerFields: nil)!, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@MainActor
@discardableResult
func until(_ predicate: @MainActor () -> Bool, timeout: Double = 3) -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while !predicate(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
    return predicate()
}

@MainActor
final class TestAgent {
    let pasteboard = TestPasteboard()
    let store: QueueStore
    let settings: Settings
    let core: AgentCore
    var notices: [AgentNotice] = []
    init(dir: URL = tempDir("notices"), key: String = "fake-key") {
        let defaults = UserDefaults(suiteName: "qbnas-notice-test-\(UUID().uuidString)")!
        settings = Settings(defaults: defaults, environment: ["QBNAS_AGENT_HOME": dir.path,
                             "QBNAS_BASE_URL": "http://nas.test", "QBNAS_API_KEY": key])
        store = QueueStore(dir: dir)
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [TestNAS.self]
        let client = APIClient(baseURLProvider: { URL(string: "http://nas.test") },
                               apiKeyProvider: { key }, session: URLSession(configuration: config))
        core = AgentCore(settings: settings, store: store, client: client, log: AgentLog(dir: nil))
        let pb = pasteboard
        let actorCore = core
        let onNotice: @MainActor @Sendable (AgentNotice) -> Void = { [weak self] notice in
            self?.notices.append(notice)
        }
        runSync {
            await actorCore.setHandlers(onNotice: onNotice)
            await actorCore.attach(pasteboard: pb)
            await actorCore.start()
            await actorCore.tick()
        }
        _ = until { self.snapshot().online }
    }
    func snapshot() -> AgentSnapshot {
        let actorCore = core
        return runSync { await actorCore.snapshot() }
    }
    func copy(_ text: String) {
        pasteboard.copy(text)
        let actorCore = core
        runSync { await actorCore.tick() }
    }
    func retryNow() {
        let actorCore = core
        runSync { await actorCore.retryNow() }
    }
    func stop() {
        let actorCore = core
        runSync { await actorCore.stop() }
    }
}

print("== 真实提交才报成功与免鉴权健康检查不发 Key")
TestNAS.respond("/api/v1/health", ["ok": true])
TestNAS.respond("/api/v1/ingest", ["ok": true, "status": "accepted", "item_id": hex, "download_status": "queued"])
let confirmedAgent = TestAgent()
check(TestNAS.header(for: "/api/v1/health", name: "X-API-Key") == nil, "免鉴权 /api/v1/health 绝不携带 X-API-Key")
confirmedAgent.copy(magnet)
check(until { confirmedAgent.notices.contains { $0.title == "已添加到下载中心" } }, "确认提交后才通知添加成功")
check(confirmedAgent.notices.allSatisfy { !$0.body.contains(hex) && !$0.body.contains("Movie") }, "系统通知隐藏磁力和文件名")
check(TestNAS.header(for: "/api/v1/ingest", name: "X-API-Key") == "fake-key", "写接口 /api/v1/ingest 正确携带 X-API-Key")
confirmedAgent.stop()

print("== P1-20 404 僵尸任务自动收敛出队")
let zombieJobID = "zombie-404-job"
TestNAS.respond("/api/v1/ingest", ["ok": true, "status": "accepted", "job_id": zombieJobID])
TestNAS.respond("/api/v1/jobs/\(zombieJobID)", ["detail": "not found"], code: 404)
let zombieAgent = TestAgent(dir: tempDir("zombie-404"))
zombieAgent.copy("https://example.com/gone")
check(until { zombieAgent.snapshot().lastSentAt != nil }, "僵尸测试任务入队跟踪")
check(until({ zombieAgent.snapshot().trackedJobCount == 0 && zombieAgent.store.jobs.isEmpty }, timeout: 4), "服务端返回 404 后自动出队停止僵尸轮询")
zombieAgent.stop()

print("== 网页重启续查与部分失败")
let jobID = "test-job"
TestNAS.respond("/api/v1/ingest", ["ok": true, "status": "accepted", "job_id": jobID])
TestNAS.respond("/api/v1/jobs/\(jobID)", ["job_id": jobID, "status": "running"])
let trackingDir = tempDir("restart-job")
let webAgent = TestAgent(dir: trackingDir)
webAgent.copy("https://example.com/private?token=secret")
check(until { webAgent.snapshot().lastSentAt != nil }, "网页接收并保存后续跟踪")
check(!webAgent.notices.contains { $0.title == "已添加到下载中心" }, "网页接收不冒充提交")
webAgent.stop()
TestNAS.respond("/api/v1/jobs/\(jobID)", ["job_id": jobID, "status": "done", "found": 2,
                "submitted": 1, "submission_unknown": false, "errors": [["msg": "secret URL"]]])
let resumedAgent = TestAgent(dir: trackingDir)
check(until { resumedAgent.notices.contains { $0.title == "网页部分处理失败" } }, "重启继续查询并报告部分失败")
check(resumedAgent.notices.contains { $0.body.contains("已确认 1 项提交过下载中心") }, "只报告已确认的提交数量")
check(resumedAgent.notices.allSatisfy { !$0.body.contains("secret") && !$0.body.contains("example.com") }, "网页结果不泄露地址或原始错误")
resumedAgent.stop()
let settledAgent = TestAgent(dir: trackingDir)
check(settledAgent.notices.isEmpty, "已结束网页不在重启后重发通知")
settledAgent.stop()

print("== 保守确认、故障与通知降噪")
for status in ["accepted", "duplicate"] {
    TestNAS.respond("/api/v1/ingest", ["ok": true, "status": status, "item_id": hex])
    let agent = TestAgent()
    agent.copy(magnet)
    check(until { agent.notices.contains { $0.title.contains("提交未确认") } }, "\(status) 本身不是下载成功")
    agent.stop()
}
TestNAS.respond("/api/v1/ingest", ["detail": "https://private.test/token=secret"], code: 503)
let retryAgent = TestAgent()
retryAgent.copy(magnet)
check(until { retryAgent.notices.contains { $0.body.contains("自动重试") } }, "临时失败保留队列并告知自动重试")
check(retryAgent.snapshot().queueCount == 1, "HTTP503 不出队")
check(!(retryAgent.snapshot().lastError ?? "").contains("secret"), "原始错误不进入状态文案")
let beforeRetry = retryAgent.notices.count
retryAgent.retryNow()
_ = until({ retryAgent.store.entries.first?.attempts == 2 })
check(retryAgent.notices.count == beforeRetry, "同一故障重复重试不刷通知")
TestNAS.respond("/api/v1/ingest", ["ok": true, "status": "duplicate", "item_id": hex, "download_status": "queued"])
retryAgent.retryNow()
check(until({ retryAgent.notices.contains { $0.title.contains("恢复") || $0.body.contains("恢复") } }, timeout: 8), "有积压才通知恢复并补发")
check(retryAgent.snapshot().queueCount == 0, "恢复后真正补发成功")
retryAgent.stop()
let unconfiguredAgent = TestAgent(key: " ")
unconfiguredAgent.copy(magnet)
check(until { unconfiguredAgent.notices.contains { $0.destination == "settings" } }, "未配 Key 时提示设置而非假成功")
unconfiguredAgent.stop()
let duplicateAgent = TestAgent()
duplicateAgent.copy(magnet)
_ = until { duplicateAgent.snapshot().lastSentAt != nil }
duplicateAgent.copy(magnet)
check(until({ duplicateAgent.notices.contains { $0.title.contains("本地重复") || $0.body.contains("本地重复") } }, timeout: 8), "本地去重也解释没有再次上报")
duplicateAgent.stop()

print("== 401 通知单次降噪、退避节流、reloadSettings 立即踢出与跨地址超期任务清理")
TestNAS.respond("/api/v1/health", ["ok": true])
TestNAS.respond("/api/v1/ingest", ["detail": "invalid key"], code: 401)
let authFailAgent = TestAgent(dir: tempDir("auth-401"))
authFailAgent.copy(magnet)
check(until({ authFailAgent.snapshot().keyRejected }, timeout: 4), "401 将 keyRejected 置为 true")
let first401Notices = authFailAgent.notices.filter { $0.title == "API Key 被拒绝" }.count
check(first401Notices == 1, "首次 401 发送一次 API Key 被拒绝通知")
// 重试仍返回 401 时，不再重复弹窗轰炸
authFailAgent.retryNow()
_ = until({ authFailAgent.store.entries.first?.attempts ?? 0 >= 2 }, timeout: 4)
let second401Notices = authFailAgent.notices.filter { $0.title == "API Key 被拒绝" }.count
check(second401Notices == 1, "同一 Key 重复 401 不重复弹通知")
// reloadSettings 会立刻踢出退避中的条目并清零 keyRejected
TestNAS.respond("/api/v1/ingest", ["ok": true, "status": "accepted", "item_id": hex, "download_status": "queued"])
let reloadCore = authFailAgent.core
runSync { await reloadCore.reloadSettings() }
check(until({ authFailAgent.snapshot().queueCount == 0 && !authFailAgent.snapshot().keyRejected }, timeout: 4), "reloadSettings 立即踢出退避队列并恢复发送")
authFailAgent.stop()

// 切换 NAS 地址后遗留的 24h 超期任务仍会被 pruneExpiredJobs 自动清理
let pruneStore = QueueStore(dir: tempDir("prune-jobs"))
let staleJob = TrackedJob(id: "old-server-job", server: "http://old-nas.local:8899", createdAt: 100.0)
_ = pruneStore.markSent("nonexistent", result: ResultRecord(at: 100.0, kind: "url", status: "accepted", detail: "old"), tracking: staleJob)
check(pruneStore.jobs.count == 1, "旧服务器网页任务入库")
let prunedCount = pruneStore.pruneExpiredJobs(now: 100.0 + AgentCore.maxJobAgeSeconds + 1, maxAge: AgentCore.maxJobAgeSeconds)
check(prunedCount == 1 && pruneStore.jobs.isEmpty, "超过 24h 的跨地址网页任务被 pruneExpiredJobs 自动清理")

// 卸载偏好键清理（不触碰真实钥匙串和登录项）
let uninstallSuiteName = "qbnas-uninstall-test-\(UUID().uuidString)"
let uninstallDefaults = UserDefaults(suiteName: uninstallSuiteName)!
uninstallDefaults.set("http://192.168.1.9:8899", forKey: "baseURL")
uninstallDefaults.set(true, forKey: "paused")
uninstallDefaults.set(true, forKey: "didPromptKey")
Installer.clearUserDefaults(uninstallDefaults)
check(uninstallDefaults.string(forKey: "baseURL") == nil && !uninstallDefaults.bool(forKey: "paused") && !uninstallDefaults.bool(forKey: "didPromptKey"),
      "clearUserDefaults 清理 UserDefaults 偏好键")

print("== 边界安全与解码回归（私有 IPv4 前缀域名 / httpbin / 24h 时间 / 空 job_id）")
check(!Settings.isLocalOrPrivateHost("192.168.1.1.nip.io"), "192.168.1.1.nip.io 不是私有 IPv4")
check(!Settings.isLocalOrPrivateHost("10.0.0.1.attacker.com"), "10.0.0.1.attacker.com 不是私有 IPv4")
check(Settings.normalizedBaseURL(from: "192.168.1.1.nip.io")?.scheme == "https", "带私有 IP 前缀的公网域名默认补 https")
check(MenuBuilder.prettyAddress("httpbin.org") == "httpbin.org", "http 开头公网域名正确解析主机名")
check(!MenuBuilder.prettyAddress("http://user:secret@192.168.1.5:8899").contains("secret"), "含凭据的旧地址不会在菜单栏泄露密码")
let afternoon = Calendar.current.date(from: DateComponents(year: 2026, month: 6, day: 1, hour: 15, minute: 5))!.timeIntervalSince1970
check(MenuBuilder.timeText(afternoon) == "15:05", "timeText 始终使用 24 小时制 HH:mm")
let emptyJobResp = try! JSONDecoder().decode(IngestResponse.self, from: Data(#"{"ok":true,"status":"accepted","job_id":""}"#.utf8))
check(emptyJobResp.jobID == nil, "空字符串 job_id 归一化为 nil，不产生无效 TrackedJob")

print("== P2-8 / P2-9 IPv6 裸字面量、Zone ID RFC 6874、尾点 .local. 与 StatusReport 脱敏")
check(Settings.isLocalOrPrivateHost("nas.local."), "尾点 nas.local. 识别为局域网主机")
check(Settings.isLocalOrPrivateHost("router.lan."), "尾点 router.lan. 识别为局域网主机")
check(Settings.normalizedBaseURL(from: "nas.local.:8899")?.scheme == "http", "尾点 nas.local.:8899 默认补 http")
check(Settings.normalizedBaseURL(from: "::1")?.absoluteString == "http://[::1]", "裸 IPv6 ::1 自动包方括号并补 http")
check(Settings.normalizedBaseURL(from: "fd00::1")?.absoluteString == "http://[fd00::1]", "裸 ULA IPv6 fd00::1 自动包方括号并补 http")
check(Settings.normalizedBaseURL(from: "2001:4860:4860::8888")?.absoluteString == "https://[2001:4860:4860::8888]", "裸公网 IPv6 自动包方括号并补 https")
check(Settings.normalizedBaseURL(from: "[fe80::1%en0]:8899")?.absoluteString == "http://[fe80::1%25en0]:8899", "方括号内裸 %en0 编码为 %25en0")
check(Settings.normalizedBaseURL(from: "[fe80::1%25en0]:8899")?.absoluteString == "http://[fe80::1%25en0]:8899", "已编码 %25en0 不二次翻倍编码")
check(Settings.encodeIPv6ZonePercent("fe80::1%250", preserveExistingEncodedPrefix: false) == "fe80::1%25250", "显式原始数字接口索引 %250 编码为 %25250")
check(Settings.normalizedBaseURL(from: "[fe80::1%253]:8899")?.absoluteString == "http://[fe80::1%253]:8899", "已编码数字 zone %253 保持幂等不翻倍")
check(Settings.normalizedBaseURL(from: "fe80::1%en0")?.absoluteString == "http://[fe80::1%25en0]", "裸 IPv6 含 zone ID 自动包方括号并编码 %25")
check(Redact.urlSummary("http://[::1]:8899/secret?token=1") == "http://[::1]:8899", "Redact.urlSummary 保留 IPv6 方括号并剥离路径参数")

let redactReportDir = tempDir("status-redact")
let redactDefaults = UserDefaults(suiteName: "qbnas-redact-test-\(UUID().uuidString)")!
let redactSettings = Settings(
    defaults: redactDefaults,
    environment: [
        "QBNAS_AGENT_HOME": redactReportDir.path,
        "QBNAS_BASE_URL": "http://admin:topsecret@192.0.2.10:8899/private/path?token=leaked",
    ]
)
var redactSnap = AgentSnapshot()
redactSnap.baseURL = redactSettings.baseURLString
_ = StatusReport.write(snapshot: redactSnap, settings: redactSettings, previousSignature: "")
let statusJSON = (try? String(contentsOf: redactReportDir.appendingPathComponent("status.json"), encoding: .utf8)) ?? ""
check(statusJSON.contains("http://192.0.2.10:8899"), "status.json 记录脱敏后的 NAS 地址")
check(!statusJSON.contains("topsecret") && !statusJSON.contains("admin") && !statusJSON.contains("leaked") && !statusJSON.contains("private"),
      "status.json 绝不落盘 userinfo/path/query 敏感凭据")

print("== P2-8 QueueStore 复用 job_id 刷新 createdAt 与 excludingKeys 跳过在途轮询")
let reuseDir = tempDir("reuse-job")
let reuseStore = QueueStore(dir: reuseDir)
let initialCreated = 1_000.0
let initialTracked = TrackedJob(id: "reused-job-1", server: "http://nas.test", createdAt: initialCreated, nextCheckAt: 1_060.0, attempts: 3)
_ = reuseStore.markSent("e-init", result: ResultRecord(at: initialCreated, kind: "url", status: "accepted", detail: "first"), tracking: initialTracked)
check(reuseStore.jobs.first?.createdAt == initialCreated, "首次登记任务 createdAt=1000")
let refreshedCreated = 50_000.0
let refreshedTracked = TrackedJob(id: "reused-job-1", server: "http://nas.test", createdAt: refreshedCreated, nextCheckAt: refreshedCreated)
_ = reuseStore.markSent("e-reuse", result: ResultRecord(at: refreshedCreated, kind: "url", status: "duplicate", detail: "reused"), tracking: refreshedTracked)
check(reuseStore.jobs.count == 1 && reuseStore.jobs.first?.createdAt == refreshedCreated && reuseStore.jobs.first?.attempts == 0,
      "服务端复用相同 job_id 时刷新 createdAt/nextCheckAt 并重置 attempts")
let reloadedReuseStore = QueueStore(dir: reuseDir)
check(reloadedReuseStore.jobs.first?.createdAt == refreshedCreated, "刷新后的 createdAt 同步持久化到 SQLite")
let prematurePruned = reloadedReuseStore.pruneExpiredJobs(
    now: initialCreated + AgentCore.maxJobAgeSeconds + 10,
    maxAge: AgentCore.maxJobAgeSeconds
)
check(prematurePruned == 0 && reloadedReuseStore.jobs.count == 1, "刷新 createdAt 后的复用任务不会按旧时间戳提前满 24h 被误删")
let skippedActivePrune = reloadedReuseStore.pruneExpiredJobs(
    now: refreshedCreated + AgentCore.maxJobAgeSeconds + 10,
    maxAge: AgentCore.maxJobAgeSeconds,
    excludingKeys: [refreshedTracked.key]
)
check(skippedActivePrune == 0 && reloadedReuseStore.jobs.count == 1, "pruneExpiredJobs 跳过当前正在轮询的 excludingKeys")
let actualPruned = reloadedReuseStore.pruneExpiredJobs(
    now: refreshedCreated + AgentCore.maxJobAgeSeconds + 10,
    maxAge: AgentCore.maxJobAgeSeconds
)
check(actualPruned == 1 && reloadedReuseStore.jobs.isEmpty, "未在轮询且真正满 24h 后正常清理")

print("== P1-14 AgentLog.shutdown() 与 QueueStore.close() 卸载后绝不重建目录")
let shutdownDir = tempDir("shutdown-clean")
let shutdownLog = AgentLog(dir: shutdownDir)
let shutdownStore = QueueStore(dir: shutdownDir)
shutdownLog.info("卸载前日志")
shutdownStore.close()
runSync { await shutdownLog.shutdown() }
try? FileManager.default.removeItem(at: shutdownDir)
shutdownLog.info("卸载后异步日志 1")
shutdownLog.warn("卸载后异步日志 2")
runSync { await shutdownLog.store.append(level: "ERROR", message: "直接调用 actor append") }
Thread.sleep(forTimeInterval: 0.05)
check(!FileManager.default.fileExists(atPath: shutdownDir.path), "AgentLog.shutdown() 与 QueueStore.close() 后异步日志绝不重新建出已删目录")

print("== P0-7 / P1-14 ingest 404 不丢队列、403 访问被拒状态与 401 钥匙串热更新立即重试")
TestNAS.respond("/api/v1/health", ["ok": true])
TestNAS.respond("/api/v1/ingest", ["detail": "wrong reverse proxy path"], code: 404)
let ingest404Agent = TestAgent(dir: tempDir("ingest-404"))
ingest404Agent.copy(magnet)
check(until({ ingest404Agent.store.entries.first?.attempts ?? 0 >= 1 }, timeout: 4), "ingest 404 进入退避重试")
check(ingest404Agent.snapshot().queueCount == 1 && ingest404Agent.store.queueCount == 1, "ingest 404 绝不按永久拒收删除本地队列条目")
ingest404Agent.stop()

TestNAS.respond("/api/v1/ingest", ["code": "forbidden_host"], code: 403)
let forbiddenAgent = TestAgent(dir: tempDir("ingest-403"))
forbiddenAgent.copy(magnet)
check(until({ forbiddenAgent.snapshot().accessDenied }, timeout: 4), "ingest 403 将 snapshot.accessDenied 置为 true")
check(MenuBuilder.statusText(forbiddenAgent.snapshot()) == "NAS 拒绝访问（403）", "403 菜单状态明确反映拒绝访问而非正常在线")
forbiddenAgent.stop()

// 401 时若外部（钥匙串/配置）已更新为新 Key，立即刷新并用新 Key 重试成功，不置 keyRejected 也不睡 60s；
// 切换 baseURL 时 reloadSettings 立即重置 online=false、lastError=nil 并递增代次。
@MainActor
func runHotKeyRefreshAndConfigGenChecks(hexValue: String, magnetValue: String) {
    let rotDir = tempDir("key-hot-refresh")
    let rotSuite = UserDefaults(suiteName: "qbnas-key-rot-\(UUID().uuidString)")!
    _ = rotSuite.set("http://nas.test", forKey: "baseURL")
    let sharedCache = APIKeyCache("old-stale-key")
    let rotConfig = URLSessionConfiguration.ephemeral
    rotConfig.protocolClasses = [TestNAS.self]
    TestNAS.respond("/api/v1/health", ["ok": true])
    TestNAS.respond("/api/v1/ingest", ["detail": "unauthorized"], code: 401)
    let rotSettings = Settings(
        defaults: rotSuite,
        environment: ["QBNAS_AGENT_HOME": rotDir.path, "QBNAS_API_KEY": "fresh-key"]
    )
    let rotClient = APIClient(
        baseURLProvider: { rotSettings.baseURL },
        apiKeyProvider: {
            let k = sharedCache.get()
            if k == "fresh-key" {
                TestNAS.respond("/api/v1/ingest", ["ok": true, "status": "accepted", "item_id": hexValue, "download_status": "queued"])
            }
            return k
        },
        session: URLSession(configuration: rotConfig)
    )
    let rotStore = QueueStore(dir: rotDir)
    let rotCore = AgentCore(settings: rotSettings, store: rotStore, client: rotClient, log: AgentLog(dir: nil), keyCache: sharedCache)
    let rotPB = TestPasteboard()
    runSync {
        await rotCore.attach(pasteboard: rotPB)
        await rotCore.start()
        await rotCore.tick()
    }
    _ = until { runSync { await rotCore.snapshot().online } }
    // 模拟内存缓存仍是旧 Key 时发起 ingest 遭遇 401，refreshKey(force: true) 读到 fresh-key 后立即无冷却补发
    sharedCache.set("old-stale-key")
    rotPB.copy(magnetValue)
    runSync { await rotCore.tick() }
    check(until({
        let s = runSync { await rotCore.snapshot() }
        return s.queueCount == 0 && !s.keyRejected
    }, timeout: 4), "401 后检测到新非空 Key 时立即重试清空队列且不置 keyRejected")

    // 切换 baseURL 至离线新地址：reloadSettings 立即重置 online=false 且重新探测新地址
    TestNAS.respond("/api/v1/health", ["ok": false], code: 503)
    TestNAS.respond("/api/health", ["ok": false], code: 503)
    _ = rotSettings.setBaseURL("http://nas-2.local:8899")
    runSync { await rotCore.reloadSettings() }
    check(until({
        let s = runSync { await rotCore.snapshot() }
        return s.baseURL == "http://nas-2.local:8899" && !s.online
    }, timeout: 4), "切换 baseURL 后 reloadSettings 重置 online 状态并以新代次探测新地址")
    runSync { await rotCore.stop() }
}
runHotKeyRefreshAndConfigGenChecks(hexValue: hex, magnetValue: magnet)

print("== Track D 回归：normalizedBaseURL 拒收 query/fragment、IPv6 prettyAddress、StatusReport access_denied 与延迟注销卸载")
for badWithQueryOrFrag in [
    "http://192.168.1.1:8899?token=secret",
    "https://nas.example.com/base?k=1",
    "http://192.168.1.1:8899#section",
    "http://192.168.1.1:8899?",
    "http://192.168.1.1:8899#",
    "192.168.1.1:8899?a=b",
] {
    check(Settings.normalizedBaseURL(from: badWithQueryOrFrag) == nil, "normalizedBaseURL 拒绝含 query/fragment 地址：\(badWithQueryOrFrag)")
}
check(Settings.normalizedBaseURL(from: "http://192.0.2.10:8899")?.absoluteString == "http://192.0.2.10:8899", "显式 http:// scheme 不被重复拼接", detail: Settings.normalizedBaseURL(from: "http://192.0.2.10:8899")?.absoluteString ?? "nil")
check(Settings.normalizedBaseURL(from: "https://nas.example.com:8443/sub")?.absoluteString == "https://nas.example.com:8443/sub", "显式 https:// scheme 保留原路径", detail: Settings.normalizedBaseURL(from: "https://nas.example.com:8443/sub")?.absoluteString ?? "nil")
check(Settings.normalizedBaseURL(from: "://192.0.2.10:8899") == nil, "空 scheme 被拒绝")
check(MenuBuilder.prettyAddress("http://[::1]:8899") == "[::1]:8899", "MenuBuilder.prettyAddress 保留 IPv6 方括号与端口", detail: MenuBuilder.prettyAddress("http://[::1]:8899"))
check(MenuBuilder.prettyAddress("::1") == "[::1]", "MenuBuilder.prettyAddress 裸 IPv6 包方括号", detail: MenuBuilder.prettyAddress("::1"))
check(MenuBuilder.prettyAddress("[fd00::1]:8899") == "[fd00::1]:8899", "MenuBuilder.prettyAddress ULA IPv6 包方括号", detail: MenuBuilder.prettyAddress("[fd00::1]:8899"))

let deniedReportDir = tempDir("status-access-denied")
let deniedDefaults = UserDefaults(suiteName: "qbnas-denied-test-\(UUID().uuidString)")!
let deniedSettings = Settings(
    defaults: deniedDefaults,
    environment: ["QBNAS_AGENT_HOME": deniedReportDir.path, "QBNAS_BASE_URL": "http://10.0.0.10:8899"]
)
var deniedSnap = AgentSnapshot()
deniedSnap.baseURL = deniedSettings.baseURLString
deniedSnap.accessDenied = true
_ = StatusReport.write(snapshot: deniedSnap, settings: deniedSettings, previousSignature: "")
let deniedStatusJSON = (try? String(contentsOf: deniedReportDir.appendingPathComponent("status.json"), encoding: .utf8)) ?? ""
check(deniedStatusJSON.contains("\"access_denied\":true"), "StatusReport 输出 access_denied=true 字段", detail: deniedStatusJSON)

let uninstallHome = tempDir("uninstall-core-deferred")
let uninstallPaths = LaunchAgent.Paths(home: uninstallHome)
try? FileManager.default.createDirectory(at: uninstallPaths.supportDir, withIntermediateDirectories: true)
try? Data("dummy".utf8).write(to: uninstallPaths.supportDir.appendingPathComponent("queue.sqlite"))
let deferredDefaults = UserDefaults(suiteName: "qbnas-deferred-uninstall-\(UUID().uuidString)")!
deferredDefaults.set("http://10.0.0.10:8899", forKey: "baseURL")
deferredDefaults.set(true, forKey: "paused")
deferredDefaults.set(true, forKey: "didPromptKey")
Installer.uninstallCore(
    paths: uninstallPaths,
    defaults: deferredDefaults,
    unregisterLaunchAgent: false,
    deleteKeychain: false
)
check(!FileManager.default.fileExists(atPath: uninstallPaths.supportDir.path), "uninstallCore(unregisterLaunchAgent: false) 删除支持目录")
check(deferredDefaults.string(forKey: "baseURL") == nil && !deferredDefaults.bool(forKey: "paused") && !deferredDefaults.bool(forKey: "didPromptKey"),
      "uninstallCore(unregisterLaunchAgent: false) 清理 UserDefaults 偏好键")

print("")
print(failures == 0 ? "通过 \(checks) 项" : "失败 \(failures)/\(checks) 项")
exit(failures == 0 ? 0 : 1)
