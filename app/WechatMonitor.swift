// 「微信监控转发」：菜单栏常驻，后台起本机控制台（wechat-cli-upload web），窗口里嵌着控制台页面。
// 这里只管起停和显示状态，逻辑都在项目的 Python 里：改项目代码不用重编这个 app。
// 重编会让 macOS 把它当成新程序，「完全磁盘访问权限」要重新勾选一次。
import AppKit
import ServiceManagement
import WebKit

let port = Int(ProcessInfo.processInfo.environment["WECHAT_MONITOR_PORT"] ?? "") ?? 8765  // 换端口只给测试用
let base = URL(string: "http://127.0.0.1:\(port)")!
let logURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/微信监控转发.log")
let fullDiskSettings = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles")!

/// app 自己和它起的控制台进程写同一个日志，都用 O_APPEND，互不覆盖
func appendHandle() -> FileHandle? {
    try? FileManager.default.createDirectory(at: logURL.deletingLastPathComponent(), withIntermediateDirectories: true)
    let fd = open(logURL.path, O_WRONLY | O_APPEND | O_CREAT, 0o644)
    return fd >= 0 ? FileHandle(fileDescriptor: fd, closeOnDealloc: true) : nil
}

let appLog = appendHandle()
let stampFormat: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    return f
}()

func note(_ text: String) {
    appLog?.write(Data("[app \(stampFormat.string(from: Date()))] \(text)\n".utf8))
}

/// 日志超过 5 MB 就换个新的，旧的留一份 .old
func rotateLog() {
    let size = (try? FileManager.default.attributesOfItem(atPath: logURL.path)[.size] as? Int) ?? 0
    guard size > 5_000_000 else { return }
    let old = logURL.appendingPathExtension("old")
    try? FileManager.default.removeItem(at: old)
    try? FileManager.default.moveItem(at: logURL, to: old)
}

/// 这个 app 起的控制台进程。终端里已经开着控制台的话就直接连那个，不另起。
final class Server {
    let project: URL
    private(set) var process: Process?
    var onExit: ((Int32) -> Void)?

    init(project: URL) { self.project = project }

    var owned: Bool { process?.isRunning ?? false }

    func start() throws {
        let venv = project.appendingPathComponent(".venv/bin/python").path
        let fallback = Bundle.main.object(forInfoDictionaryKey: "WCPython") as? String ?? "/usr/bin/python3"
        let python = FileManager.default.isExecutableFile(atPath: venv) ? venv : fallback
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = [project.appendingPathComponent("wechat-cli-upload").path, "web", "--port", String(port)]
        p.currentDirectoryURL = project
        var env = ProcessInfo.processInfo.environment
        // 从 Finder 打开的 app 只有系统默认的 PATH，补上 Homebrew 和 python 所在目录
        let extra = [URL(fileURLWithPath: fallback).deletingLastPathComponent().path, "/opt/homebrew/bin", "/usr/local/bin"]
        env["PATH"] = (extra + [env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"]).joined(separator: ":")
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if env["LANG"] == nil { env["LANG"] = "zh_CN.UTF-8" }
        p.environment = env
        let out = appendHandle()
        p.standardOutput = out
        p.standardError = out
        p.standardInput = FileHandle.nullDevice
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async { self?.onExit?(proc.terminationStatus) }
        }
        try p.run()
        process = p
        note("起了控制台进程 pid \(p.processIdentifier)（\(python)）")
    }

    /// 像在终端里按 Ctrl+C：控制台先停监控再退出；5 秒还没退就强制结束
    func stop() {
        guard let p = process, p.isRunning else { return }
        p.interrupt()
        let deadline = Date().addingTimeInterval(5)
        while p.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.1) }
        if p.isRunning { p.terminate() }
        note("停了控制台进程")
    }
}

/// 每 3 秒从 /api/state 读一次
struct Status {
    enum Phase { case starting, down, ready }
    var phase = Phase.starting
    var running = false
    var watched = 0
    var forwarded = 0
    var initialized = true
    var error = ""
    var monitorError = ""  // 监控在跑但最近一轮读不到或发不出去
    var csrf = ""

    init(_ phase: Phase = .starting, error: String = "") {
        self.phase = phase
        self.error = error
    }

    init?(json data: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let monitor = obj["monitor"] as? [String: Any] else { return nil }
        phase = .ready
        running = monitor["running"] as? Bool ?? false
        watched = (monitor["watched"] as? [Any])?.count ?? 0
        let stats = monitor["stats"] as? [String: Any] ?? [:]
        forwarded = stats.values.reduce(0) { $0 + ((($1 as? [String: Any])?["forwarded"] as? Int) ?? 0) }
        initialized = ((obj["setup"] as? [String: Any])?["state"] as? String) == "ready"
        error = obj["error"] as? String ?? ""
        csrf = obj["csrf"] as? String ?? ""
        // 活动记录最新在前。读不到微信数据时整轮失败、last_check 不更新，所以比它新的错误就是当前的；
        // 投递失败带会话名，下一轮重发成功会记一条「已发送」盖过它
        let activity = monitor["activity"] as? [[String: Any]] ?? []
        let lastCheck = monitor["last_check"] as? String ?? ""
        if running, let newest = activity.first, newest["kind"] as? String == "error" {
            let time = newest["time"] as? String ?? ""
            if !(newest["chat"] as? String ?? "").isEmpty || time >= lastCheck {
                monitorError = newest["detail"] as? String ?? "监控出错"
            }
        }
    }
}

@main
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private static var shared: AppDelegate!

    static func main() {
        let app = NSApplication.shared
        shared = AppDelegate()
        app.delegate = shared
        app.run()
    }

    let session = URLSession(configuration: .ephemeral)
    var server: Server?
    var status = Status()
    var readError = ""  // 权限不够这类问题只在真去读微信数据时才暴露，所以就绪后读一次会话列表
    var probed = false
    var triedStart = false
    var quitting = false
    var atLogin = false
    var lastLine = ""
    var timer: Timer?
    var statusItem: NSStatusItem!
    let menu = NSMenu()
    let lineItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    lazy var openItem = item("打开控制台", #selector(openConsole))
    lazy var toggleItem = item("开始监控", #selector(toggleMonitor))
    lazy var startItem = item("启动控制台", #selector(startServer))
    lazy var diskItem = item("授予完全磁盘访问权限…", #selector(openFullDisk))
    lazy var recheckItem = item("重新检查", #selector(recheck))
    lazy var loginItem = item("登录时自动打开", #selector(toggleLogin))
    lazy var logItem = item("查看日志", #selector(openLog))
    lazy var console: ConsoleWindow = {
        let window = ConsoleWindow()
        window.onMessage = { [weak self] body in
            if body["action"] as? String == "yuanbao-login" { self?.openYuanbaoLogin() }
        }
        return window
    }()
    var yuanbao: YuanbaoLogin?

    func item(_ title: String, _ action: Selector, _ key: String = "") -> NSMenuItem {
        let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
        i.target = self
        return i
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        // 登录时自动打开的不弹窗口，只在菜单栏待着
        let event = NSAppleEventManager.shared().currentAppleEvent
        atLogin = event?.eventID == kAEOpenApplication
            && event?.paramDescriptor(forKeyword: keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        rotateLog()
        note("启动" + (atLogin ? "（登录时自动打开）" : ""))
        buildMainMenu()
        lineItem.isEnabled = false
        let quit = NSMenuItem(title: "退出微信监控转发", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        quit.target = NSApp
        for i in [lineItem, .separator(), openItem, toggleItem, startItem, diskItem, recheckItem, .separator(),
                  loginItem, logItem, .separator(), quit] {
            menu.addItem(i)
        }
        menu.delegate = self
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.menu = menu
        statusItem.button?.imagePosition = .imageLeading
        if let dir = Bundle.main.object(forInfoDictionaryKey: "WCProjectDir") as? String,
           FileManager.default.fileExists(atPath: dir + "/wechat-cli-upload") {
            server = Server(project: URL(fileURLWithPath: dir, isDirectory: true))
            server?.onExit = { [weak self] code in self?.serverExited(code) }
        }
        render()
        poll()
        timer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in self?.poll() }
        if !atLogin { openConsole() }
    }

    func buildMainMenu() {
        let main = NSMenu()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于微信监控转发", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏微信监控转发", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出微信监控转发", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        // 网页里的输入框要靠「编辑」菜单才有拷贝、粘贴的快捷键
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        let view = NSMenu(title: "显示")
        view.addItem(item("重新载入", #selector(reloadConsole), "r"))
        let window = NSMenu(title: "窗口")
        window.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        window.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        window.addItem(.separator())
        window.addItem(item("打开控制台", #selector(openConsole), "o"))
        for sub in [appMenu, edit, view, window] {
            let holder = NSMenuItem()
            holder.submenu = sub
            main.addItem(holder)
        }
        NSApp.mainMenu = main
        NSApp.windowsMenu = window
    }

    // MARK: 状态

    func poll() {
        let request = URLRequest(url: base.appendingPathComponent("api/state"), cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 4)
        session.dataTask(with: request) { data, response, _ in
            let code = (response as? HTTPURLResponse)?.statusCode
            let parsed = code == 200 ? data.flatMap(Status.init(json:)) : nil
            DispatchQueue.main.async { self.handle(parsed, answered: response != nil) }
        }.resume()
    }

    func handle(_ parsed: Status?, answered: Bool) {
        let was = status.phase
        if let fresh = parsed {
            status = fresh
            if !probed { probeSessions() }
            if was != .ready {
                console.reloadIfWaiting()
                // 自测：对没在跑的监控发一次「停止」，看控制台认不认 app 带的 Origin 和令牌
                if ProcessInfo.processInfo.environment["WECHAT_MONITOR_SELFTEST"] != nil {
                    if !fresh.running { post("monitor-stop") { _ in } }
                    openYuanbaoLogin()
                }
            }
        } else if answered {
            status = Status(.down, error: "\(port) 端口被别的程序占用")
        } else if server?.owned == true {
            status = Status(.starting)
        } else if !triedStart && server != nil {
            triedStart = true
            startServer()
            return
        } else {
            status = Status(.down, error: server == nil ? "找不到项目目录：重新运行 app/build.sh" : "")
            probed = false
        }
        render()
    }

    /// 读一次会话列表：读不到微信数据（多半是没给完全磁盘访问权限）只有这时才知道
    func probeSessions() {
        probed = true
        let request = URLRequest(url: base.appendingPathComponent("api/sessions"), cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 180)
        session.dataTask(with: request) { data, response, _ in
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            let body = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            DispatchQueue.main.async {
                self.readError = code == 200 ? "" : (body?["error"] as? String ?? "读不到会话列表")
                if !self.readError.isEmpty { note("读会话列表失败：\(self.readError)") }
                self.render()
            }
        }.resume()
    }

    func render() {
        let problem = [status.error, readError, status.monitorError].first { !$0.isEmpty } ?? ""
        let needsDisk = problem.contains("磁盘访问") || problem.contains("PermissionError")
        var line = "", symbol = "exclamationmark.bubble"
        switch status.phase {
        case .starting:
            (line, symbol) = ("控制台启动中…", "ellipsis.bubble")
        case .down:
            line = problem.isEmpty ? "控制台没在运行" : problem
        case .ready:
            if needsDisk {
                line = "读不到微信数据：要给这个 app 完全磁盘访问权限"
            } else if !problem.isEmpty {
                line = (problem == status.monitorError ? "监控出错：" : "") + String(problem.prefix(60))
            } else if !status.initialized {
                line = "还没初始化：打开控制台按提示完成"
            } else if status.running {
                (line, symbol) = ("监控中 · \(status.watched) 个会话 · 本次已转发 \(status.forwarded) 条", "bubble.right.fill")
            } else {
                (line, symbol) = (status.watched > 0 ? "未在监控 · 已选 \(status.watched) 个会话" : "未在监控", "bubble.right")
            }
        }
        lineItem.title = line
        let image = NSImage(systemSymbolName: symbol, accessibilityDescription: line)
        image?.isTemplate = true
        statusItem.button?.image = image
        statusItem.button?.title = status.running && status.forwarded > 0 ? " \(status.forwarded)" : ""
        statusItem.button?.toolTip = "微信监控转发：" + line
        toggleItem.title = status.running ? "停止监控" : "开始监控"
        toggleItem.isHidden = status.phase != .ready || !status.initialized
        startItem.isHidden = status.phase != .down || server == nil
        diskItem.isHidden = !needsDisk
        recheckItem.isHidden = status.phase != .ready || problem.isEmpty
        loginItem.state = SMAppService.mainApp.status == .enabled ? .on : .off
        if line != lastLine {
            note("状态：" + line)
            lastLine = line
        }
    }

    func menuWillOpen(_ menu: NSMenu) { poll() }

    // MARK: 菜单动作

    @objc func openConsole() { console.show() }

    @objc func reloadConsole() {
        console.load()
        console.show()
    }

    @objc func startServer() {
        guard let server, !server.owned else { return }
        do {
            try server.start()
            status = Status(.starting)
            probed = false
            readError = ""
        } catch {
            note("起不了控制台：\(error)")
            status = Status(.down, error: "起不了控制台：\(error.localizedDescription)")
        }
        render()
    }

    func serverExited(_ code: Int32) {
        note("控制台进程退出，退出码 \(code)")
        guard !quitting else { return }
        status = Status(.down, error: code == 0 ? "" : "控制台退出了，看日志找原因")
        probed = false
        render()
    }

    @objc func toggleMonitor() {
        let stopping = status.running
        post(stopping ? "monitor-stop" : "monitor-start") { error in
            if let error {
                self.alert(stopping ? "没能停止监控" : "没能开始监控", error, offerConsole: true)
            }
            self.poll()
        }
    }

    /// 和页面一样带 Origin 和令牌，控制台才认
    func post(_ action: String, _ payload: [String: Any] = [:], done: @escaping (String?) -> Void) {
        var request = URLRequest(url: base.appendingPathComponent("api/" + action), timeoutInterval: 30)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(base.absoluteString, forHTTPHeaderField: "Origin")
        request.setValue(status.csrf, forHTTPHeaderField: "X-Console-Token")
        request.httpBody = try? JSONSerialization.data(withJSONObject: payload)
        session.dataTask(with: request) { data, response, error in
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            let body = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let message = code == 200 ? nil : (body?["error"] as? String ?? error?.localizedDescription ?? "控制台没有响应")
            DispatchQueue.main.async {
                note("\(action)：" + (message ?? "成功"))
                done(message)
            }
        }.resume()
    }

    @objc func openFullDisk() {
        let a = NSAlert()
        a.messageText = "给「微信监控转发」完全磁盘访问权限"
        a.informativeText = "微信的数据在受保护的目录里。接下来会打开系统设置，并在 Finder 里选中这个 app：把它拖进列表（或点「+」选它），打开开关，再按提示退出并重新打开这个 app。"
        a.addButton(withTitle: "打开设置")
        a.addButton(withTitle: "取消")
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        NSWorkspace.shared.activateFileViewerSelecting([Bundle.main.bundleURL])
        NSWorkspace.shared.open(fullDiskSettings)
    }

    @objc func recheck() {
        readError = ""
        probeSessions()
        poll()
    }

    @objc func toggleLogin() {
        let service = SMAppService.mainApp
        do {
            if service.status == .enabled {
                try service.unregister()
            } else {
                try service.register()
            }
        } catch {
            alert("没能修改登录时自动打开", error.localizedDescription)
        }
        if service.status == .requiresApproval { SMAppService.openSystemSettingsLoginItems() }
        note("登录时自动打开：\(service.status == .enabled ? "开" : "关")")
        render()
    }

    @objc func openLog() { NSWorkspace.shared.open(logURL) }

    /// 控制台「登录元宝」：每次都开一个新窗口（Cookie 不落盘），登录好由控制台后端存起来
    func openYuanbaoLogin() {
        if let open = yuanbao, open.window.isVisible {
            open.window.makeKeyAndOrderFront(nil)
            return
        }
        let login = YuanbaoLogin { [weak self] cookie, done in
            self?.post("yuanbao-cookie", ["cookie": cookie]) { error in
                if error == nil {
                    note("元宝登录信息已保存")
                    self?.console.web.evaluateJavaScript("window.dispatchEvent(new Event('yuanbao-login'))")
                }
                done(error)
            }
        }
        yuanbao = login
        login.show()
    }

    func alert(_ title: String, _ text: String, offerConsole: Bool = false) {
        let a = NSAlert()
        a.messageText = title
        a.informativeText = text
        a.addButton(withTitle: "好")
        if offerConsole { a.addButton(withTitle: "打开控制台") }
        NSApp.activate(ignoringOtherApps: true)
        if a.runModal() == .alertSecondButtonReturn { openConsole() }
    }

    // MARK: 生命周期

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if !hasVisibleWindows { openConsole() }
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if server?.owned == true && status.running {
            let a = NSAlert()
            a.messageText = "退出后监控会停止"
            a.informativeText = "控制台是这个 app 开的，退出会一起关掉，新消息不再转发。"
            a.addButton(withTitle: "退出")
            a.addButton(withTitle: "取消")
            NSApp.activate(ignoringOtherApps: true)
            if a.runModal() != .alertFirstButtonReturn { return .terminateCancel }
        }
        quitting = true
        server?.stop()
        note("退出")
        return .terminateNow
    }
}

/// 控制台窗口：嵌着 http://127.0.0.1:8765。外部链接交给默认浏览器，导出和下载的文件存到「下载」。
final class ConsoleWindow: NSObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    let window: NSWindow
    let web: WKWebView
    private var showingConsole = false
    private var destinations: [ObjectIdentifier: URL] = [:]

    var onMessage: (([String: Any]) -> Void)?

    override init() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        let bridge = Bridge()
        config.userContentController.add(bridge, name: "wechatMonitor")
        web = WKWebView(frame: .zero, configuration: config)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        super.init()
        window.title = "微信监控转发"
        window.minSize = NSSize(width: 720, height: 520)
        window.isReleasedWhenClosed = false
        window.contentView = web
        window.center()
        window.setFrameAutosaveName("ConsoleWindow")
        web.navigationDelegate = self
        web.uiDelegate = self
        bridge.handle = { [weak self] body in self?.onMessage?(body) }
        load()
    }

    func show() {
        if !showingConsole { load() }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func load() { web.load(URLRequest(url: base)) }

    func reloadIfWaiting() { if !showingConsole { load() } }

    private func isConsole(_ url: URL) -> Bool { url.host == "127.0.0.1" && url.port == port }

    private func placeholder() {
        web.loadHTMLString("""
            <meta charset="utf-8"><style>:root{color-scheme:light dark}body{font:15px -apple-system,sans-serif;display:grid;
            place-items:center;height:90vh;margin:0;color:#888}</style><p>控制台启动中…稍等几秒会自动打开。</p>
            """, baseURL: nil)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if action.shouldPerformDownload { return decisionHandler(.download) }
        if isConsole(url) || ["blob", "about", "data"].contains(url.scheme ?? "") { return decisionHandler(.allow) }
        NSWorkspace.shared.open(url)
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        decisionHandler(response.canShowMIMEType ? .allow : .download)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        showingConsole = webView.url.map(isConsole) ?? false
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        showingConsole = false
        placeholder()
    }

    // 链接是 target=_blank：控制台自己的页面留在窗口里，别的交给默认浏览器
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            if isConsole(url) { webView.load(action.request) } else { NSWorkspace.shared.open(url) }
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.beginSheetModal(for: window) { _ in completionHandler() }
    }

    // 删除目的地前的确认框；不接的话 WKWebView 一律当「取消」
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "确定")
        a.addButton(withTitle: "取消")
        a.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let dir = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        let name = suggestedFilename.isEmpty ? "下载" : suggestedFilename.replacingOccurrences(of: "/", with: "_")
        var url = dir.appendingPathComponent(name)
        let stem = url.deletingPathExtension().lastPathComponent, ext = url.pathExtension
        var n = 1
        while FileManager.default.fileExists(atPath: url.path) {
            url = dir.appendingPathComponent(ext.isEmpty ? "\(stem) (\(n))" : "\(stem) (\(n)).\(ext)")
            n += 1
        }
        destinations[ObjectIdentifier(download)] = url
        completionHandler(url)
    }

    // 和浏览器一样让程序坞里的「下载」跳一下
    func downloadDidFinish(_ download: WKDownload) {
        guard let url = destinations.removeValue(forKey: ObjectIdentifier(download)) else { return }
        note("已下载 \(url.lastPathComponent)")
        DistributedNotificationCenter.default().post(name: .init("com.apple.DownloadFileFinished"), object: url.path)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        destinations.removeValue(forKey: ObjectIdentifier(download))
        note("下载失败：\(error.localizedDescription)")
    }
}

/// 控制台页面发给 app 的消息（window.webkit.messageHandlers.wechatMonitor）。只认 127.0.0.1 上控制台自己的页面。
final class Bridge: NSObject, WKScriptMessageHandler {
    var handle: (([String: Any]) -> Void)?

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        let origin = message.frameInfo.securityOrigin
        guard message.frameInfo.isMainFrame, origin.host == "127.0.0.1", origin.port == port,
              let body = message.body as? [String: Any] else { return }
        handle?(body)
    }
}

/// 元宝登录窗口：你在里面登录，一看到登录后的 Cookie（hy_user 不以 a_ 开头、有 hy_token）就交给控制台存起来，然后关掉。
/// 用不落盘的 Cookie 存储，每次都是干净的登录页，不会把过期的旧登录又存一遍。
final class YuanbaoLogin: NSObject, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    static let host = "yuanbao.tencent.com"
    let window: NSWindow
    let web: WKWebView
    let save: (String, @escaping (String?) -> Void) -> Void
    private var timer: Timer?
    private var saving = false
    private var sawPage = false

    init(save: @escaping (String, @escaping (String?) -> Void) -> Void) {
        self.save = save
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: .zero, configuration: config)
        // 不带 Safari 字样的 UA 有的网站会当成不支持的浏览器
        web.customUserAgent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 760),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        super.init()
        window.title = "登录元宝（登录好会自动保存并关掉这个窗口）"
        window.isReleasedWhenClosed = false
        window.contentView = web
        window.center()
        window.delegate = self
        web.navigationDelegate = self
        web.uiDelegate = self
    }

    func show() {
        web.load(URLRequest(url: URL(string: "https://\(Self.host)/")!))
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        timer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) { [weak self] _ in self?.check() }
        note("元宝登录窗口：打开")
    }

    private func check() {
        guard !saving else { return }
        web.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] cookies in
            guard let self, !self.saving else { return }
            // 浏览器访问 yuanbao.tencent.com 时会带上的那些（域名相同或是它的上级域）
            let mine = cookies.filter { c in
                let domain = c.domain.hasPrefix(".") ? String(c.domain.dropFirst()) : c.domain
                return Self.host == domain || Self.host.hasSuffix("." + domain)
            }
            let map = Dictionary(mine.map { ($0.name, $0.value) }, uniquingKeysWith: { first, _ in first })
            let user = map["hy_user"] ?? ""
            if !self.sawPage && !user.isEmpty {
                self.sawPage = true
                note("元宝登录窗口：页面打开了，" + (user.hasPrefix("a_") ? "现在是访客，等你登录" : "已经是登录状态"))
            }
            guard !user.isEmpty, !user.hasPrefix("a_"), !(map["hy_token"] ?? "").isEmpty else { return }
            self.saving = true
            self.save(mine.map { "\($0.name)=\($0.value)" }.joined(separator: "; ")) { error in
                if let error {
                    self.timer?.invalidate()
                    let a = NSAlert()
                    a.messageText = "没能保存元宝登录"
                    a.informativeText = error
                    a.beginSheetModal(for: self.window) { _ in }
                } else {
                    self.window.close()
                }
            }
        }
    }

    func windowWillClose(_ notification: Notification) {
        timer?.invalidate()
        timer = nil
    }

    // 登录页可能新开窗口（扫码、第三方登录），都留在这个窗口里
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        webView.load(action.request)
        return nil
    }
}
