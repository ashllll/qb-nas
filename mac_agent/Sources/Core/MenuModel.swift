import Foundation

public enum MenuAction: String, Sendable {
    case togglePause, retryNow, openNAS, openSettings, toggleLoginItem, selfCheck, install, about, uninstall, quit
}

public struct MenuRow: Equatable, Sendable {
    public enum Kind: Equatable, Sendable { case header, info, item, separator }
    public var kind: Kind
    public var title: String
    public var enabled: Bool = true
    public var checked: Bool? = nil
    public var action: MenuAction? = nil

    public static func header(_ title: String) -> MenuRow { MenuRow(kind: .header, title: title, enabled: false) }
    public static func info(_ title: String) -> MenuRow { MenuRow(kind: .info, title: title, enabled: false) }
    public static func item(_ title: String, _ action: MenuAction, enabled: Bool = true) -> MenuRow {
        MenuRow(kind: .item, title: title, enabled: enabled, action: action)
    }
    public static func toggle(_ title: String, _ action: MenuAction, on: Bool) -> MenuRow {
        MenuRow(kind: .item, title: title, enabled: true, checked: on, action: action)
    }
    public static var separator: MenuRow { MenuRow(kind: .separator, title: "") }
}

public struct MenuSection: Equatable, Sendable {
    public var rows: [MenuRow]
}

/// 菜单文案是这一块对用户最直接的部分，单独做成纯函数，便于测试各种状态。
public enum MenuBuilder {
    public static func build(snapshot: AgentSnapshot,
                             launchAtLogin: Bool,
                             installed: Bool,
                             maxResults: Int = 4) -> [MenuSection] {
        var sections: [MenuSection] = []
        sections.append(MenuSection(rows: statusRows(snapshot: snapshot)))
        sections.append(MenuSection(rows: resultRows(snapshot: snapshot, maxResults: maxResults)))
        sections.append(MenuSection(rows: actionRows(snapshot: snapshot)))
        sections.append(MenuSection(rows: launchRows(launchAtLogin: launchAtLogin, installed: installed)))
        sections.append(MenuSection(rows: footerRows()))
        return sections
    }

    public static func statusText(_ s: AgentSnapshot) -> String {
        if s.keyRejected { return "API Key 被拒绝" }
        if s.accessDenied { return "NAS 拒绝访问（403）" }
        if !s.keyConfigured { return "还没设置 API Key" }
        if s.paused { return "已暂停监视" }
        return s.online ? "NAS 在线" : "NAS 不在线"
    }

    private static func statusRows(snapshot s: AgentSnapshot) -> [MenuRow] {
        var rows: [MenuRow] = [.header(statusText(s))]
        let address = prettyAddress(s.baseURL)
        if s.paused {
            rows.append(.info("\(address) · 待发 \(s.queueCount) 条"))
        } else if s.online && !s.keyRejected && !s.accessDenied {
            rows.append(.info("\(address) · 队列 \(s.queueCount) 条"))
        } else {
            rows.append(.info("\(address) · 待发 \(s.queueCount) 条"))
            if !s.online {
                rows.append(.info("连上以后自动补发，先复制不影响"))
            }
        }
        if s.trackedJobCount > 0 { rows.append(.info("跟踪网页任务 \(s.trackedJobCount) 个（重启后继续）")) }
        if s.keyRejected || !s.keyConfigured {
            rows.append(.item("设置 API Key…", .openSettings))
        } else if s.accessDenied {
            rows.append(.item("检查 NAS 地址设置…", .openSettings))
        }
        return rows
    }

    private static func resultRows(snapshot s: AgentSnapshot, maxResults: Int) -> [MenuRow] {
        var rows: [MenuRow] = [.separator, .header("最近结果")]
        if s.results.isEmpty {
            rows.append(.info("还没有记录"))
            return rows
        }
        for record in s.results.prefix(maxResults) {
            rows.append(.info(resultLine(record)))
        }
        return rows
    }

    public static func resultLine(_ record: ResultRecord) -> String {
        let time = timeText(record.at)
        let kind = record.kind == ClipKind.magnet.rawValue ? "磁力" : "网址"
        return "\(time) · \(kind) · \(truncate(record.detail, 30))"
    }

    private static func actionRows(snapshot s: AgentSnapshot) -> [MenuRow] {
        [.separator,
         .toggle(s.paused ? "继续监视" : "暂停监视", .togglePause, on: s.paused),
         .item("现在重试", .retryNow, enabled: !s.online || s.queueCount > 0 || s.keyRejected || s.accessDenied),
         .item("打开 NAS 页面", .openNAS, enabled: Settings.normalizedBaseURL(from: s.baseURL) != nil),
         .item("设置…", .openSettings)]
    }

    private static func launchRows(launchAtLogin: Bool, installed: Bool) -> [MenuRow] {
        var rows: [MenuRow] = [.separator]
        if installed {
            rows.append(.toggle("登录时启动", .toggleLoginItem, on: launchAtLogin))
        } else {
            rows.append(.item("安装到「应用程序」…", .install))
        }
        rows.append(.item("自检与日志…", .selfCheck))
        return rows
    }

    private static func footerRows() -> [MenuRow] {
        [.separator,
         .item("卸载…", .uninstall),
         .item("关于 QBNAS 剪贴板代理", .about),
         .item("退出", .quit)]
    }

    // MARK: - 小工具

    public static func prettyAddress(_ raw: String) -> String {
        if let url = Settings.normalizedBaseURL(from: raw), let host = url.host, !host.isEmpty {
            let formattedHost = (host.contains(":") && !host.hasPrefix("[")) ? "[\(host)]" : host
            let port = url.port.map { ":\($0)" } ?? ""
            return formattedHost + port
        }
        return Redact.urlSummary(raw)
    }

    public static func timeText(_ epoch: Double) -> String {
        let comps = Calendar.current.dateComponents([.hour, .minute], from: Date(timeIntervalSince1970: epoch))
        return String(format: "%02d:%02d", comps.hour ?? 0, comps.minute ?? 0)
    }

    public static func truncate(_ text: String, _ limit: Int) -> String {
        if text.count <= limit { return text }
        return String(text.prefix(limit - 1)) + "…"
    }
}
