// 「微信监控转发」：菜单栏常驻，后台起本机控制台（we-exporter web），窗口里嵌着控制台页面。
// 这里只管起停和显示状态，逻辑都在项目的 Python 里：改项目代码不用重编这个 app。
// 重编会让 macOS 把它当成新程序，要在「完全磁盘访问权限」里删掉旧的再加一次，通知也可能要重新允许。
import AppKit
import ServiceManagement
import UserNotifications
import WebKit

let port = Int(ProcessInfo.processInfo.environment["WECHAT_MONITOR_PORT"] ?? "") ?? 8765  // 换端口只给测试用
let base = URL(string: "http://127.0.0.1:\(port)")!

/// 控制台钥匙：控制台的每个请求都要带（同一台 Mac 上别的用户、容器、沙盒里的 app 能连上 127.0.0.1，但拿不到它）。
/// 和控制台（weexporter_web.console_key）存同一把：终端里起的控制台也连得上。读写不了就这次用一把临时的，经环境变量交给自己起的控制台
let consoleKey: String = {
    let dir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/WeExporter", isDirectory: true)
    let file = dir.appendingPathComponent("console.key")
    func valid(_ s: String) -> Bool {
        (32...128).contains(s.count) && s.unicodeScalars.allSatisfy { $0.isASCII && (CharacterSet.alphanumerics.contains($0) || $0 == "-" || $0 == "_") }
    }
    func saved() -> String {
        ((try? String(contentsOf: file, encoding: .ascii)) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    }
    let missing = !FileManager.default.fileExists(atPath: file.path)
    let old = saved()
    if valid(old) { return old }
    let key = Data((0..<32).map { _ in UInt8.random(in: 0...255) }).base64EncodedString()
        .replacingOccurrences(of: "+", with: "-").replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
    var isDir: ObjCBool = false
    if !missing && FileManager.default.fileExists(atPath: file.path, isDirectory: &isDir) && isDir.boolValue { return key }
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    let tmp = dir.appendingPathComponent(".console.key.\(getpid()).tmp").path
    let fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0o600)
    guard fd >= 0 else { return key }
    defer { unlink(tmp) }
    let line = Array((key + "\n").utf8)
    let wrote = write(fd, line, line.count) == line.count
    close(fd)
    guard wrote else { return key }
    if missing {  // 只在还没有时放进去：和控制台同时新建，以先放进去的那把为准
        if link(tmp, file.path) != 0 { let other = saved(); return valid(other) ? other : key }
    } else {
        _ = rename(tmp, file.path)  // 文件在、里面不是一把像样的钥匙：换掉
    }
    return key
}()

/// 窗口打开控制台的地址：带上钥匙，控制台种好 cookie 后 303 回 /（hash 浏览器自己留着）
func consoleEntry(fragment: String? = nil) -> URL {
    var parts = URLComponents(url: base, resolvingAgainstBaseURL: false)
    parts?.path = "/"
    parts?.queryItems = [URLQueryItem(name: "key", value: consoleKey)]
    parts?.fragment = fragment
    return parts?.url ?? base
}
let logURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/微信监控转发.log")
let fullDiskSettings = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles")!
let releasesPrefix = "https://github.com/Ray-hola/WeExporter/releases/"  // 新版本的链接只认这个开头
let weChatBundleID = "com.tencent.xinWeChat"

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

/// 字符串变成能直接拼进 JS 的字面量（带引号、转义好）
func jsLiteral(_ text: String) -> String {
    let data = try? JSONSerialization.data(withJSONObject: text, options: .fragmentsAllowed)
    return data.flatMap { String(data: $0, encoding: .utf8) } ?? "\"\""
}

/// 日志超过 5 MB 就换个新的，旧的留一份 .old
func rotateLog() {
    let size = (try? FileManager.default.attributesOfItem(atPath: logURL.path)[.size] as? Int) ?? 0
    guard size > 5_000_000 else { return }
    let old = logURL.appendingPathExtension("old")
    try? FileManager.default.removeItem(at: old)
    try? FileManager.default.moveItem(at: logURL, to: old)
}

/// 发行版（下载的 app）：Python 和项目文件都在 app 自己的 Resources 里；开发版没有这个目录，靠 Info.plist 的 WCProjectDir
func releaseProject() -> URL? {
    guard let dir = Bundle.main.resourceURL?.appendingPathComponent("project", isDirectory: true),
          FileManager.default.fileExists(atPath: dir.appendingPathComponent("we-exporter").path) else { return nil }
    return dir
}

/// 这个 app 起的控制台进程。终端里已经开着控制台的话就直接连那个，不另起。
final class Server {
    let project: URL
    let release: Bool  // 发行版：project 是 Resources/project，Python 在 Resources/python
    private(set) var process: Process?
    var onExit: ((Int32) -> Void)?

    init(project: URL, release: Bool = false) {
        self.project = project
        self.release = release
    }

    var owned: Bool { process?.isRunning ?? false }

    func start() throws {
        let p = Process()
        var env = ProcessInfo.processInfo.environment
        let python: String
        var extra = ["/opt/homebrew/bin", "/usr/local/bin"]
        if release {
            // 控制台的配置和数据放在 Application Support（权限 700，只有自己能读），app 包里只读不写
            let bin = project.deletingLastPathComponent().appendingPathComponent("python/bin", isDirectory: true)
            let data = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/WeExporter", isDirectory: true)
            try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            guard try FileManager.default.attributesOfItem(atPath: data.path)[.type] as? FileAttributeType != .typeSymbolicLink else {
                throw NSError(domain: NSCocoaErrorDomain, code: NSFileWriteNoPermissionError,
                              userInfo: [NSLocalizedDescriptionKey: "\(data.path) 不能是符号链接"])
            }
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: data.path)
            python = bin.appendingPathComponent("python3").path
            p.arguments = [project.appendingPathComponent("we-exporter").path, "--config", data.appendingPathComponent("config.json").path,
                           "web", "--port", String(port)]
            for key in ["PYTHONHOME", "PYTHONPATH", "__PYVENV_LAUNCHER__"] { env.removeValue(forKey: key) }
            env["WEEXPORTER_APP"] = Bundle.main.bundlePath  // 控制台靠它认出自己是发行版
            env["WEEXPORTER_APP_PID"] = String(ProcessInfo.processInfo.processIdentifier)
            env["PYTHONDONTWRITEBYTECODE"] = "1"  // 别往签过名的 app 包里写 .pyc
            env["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"  // python.org 的 Python 不读系统钥匙串，不指过去所有 HTTPS 都验不过证书
            extra.insert(bin.path, at: 0)
        } else {
            env.removeValue(forKey: "WEEXPORTER_APP")
            env.removeValue(forKey: "WEEXPORTER_APP_PID")
            let venv = project.appendingPathComponent(".venv/bin/python").path
            let fallback = Bundle.main.object(forInfoDictionaryKey: "WCPython") as? String ?? "/usr/bin/python3"
            python = FileManager.default.isExecutableFile(atPath: venv) ? venv : fallback
            p.arguments = [project.appendingPathComponent("we-exporter").path, "web", "--port", String(port)]
            extra.insert(URL(fileURLWithPath: fallback).deletingLastPathComponent().path, at: 0)
        }
        p.executableURL = URL(fileURLWithPath: python)
        p.currentDirectoryURL = project
        // 从 Finder 打开的 app 只有系统默认的 PATH，补上 Homebrew 和 python 所在目录
        env["PATH"] = (extra + [env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"]).joined(separator: ":")
        env["PYTHONUNBUFFERED"] = "1"
        env["WEEXPORTER_CONSOLE_KEY"] = consoleKey  // 控制台读到就从自己的环境里拿掉，不传给它再起的子进程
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
    var unread = 0
    var badge = true  // 菜单栏图标旁显示未读数
    var notifyErrors = true
    var launchAtLogin: Bool?  // 控制台没给（旧版）就是 nil，不去动开机启动
    var groupNames: [String: String] = [:]  // 组 id → 组名，通知标题用
    var setupDone: Bool? = true  // 设置向导走完没有；首次检查未完（null）是 nil，控制台没给（旧版）就当走完
    var attention = false  // 设置里有要处理的地方
    var version = ""  // 当前运行的版本号
    var latest = ""  // 有新版本时的版本号，和下面只认官方发行页的链接一起有（或发行版自更新开启）才算
    var updateURL: URL?
    var canUpdate = false
    var updateState = ""
    var updatePercent: Int?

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
        let setup = obj["setup"] as? [String: Any] ?? [:]
        initialized = (setup["state"] as? String) == "ready"
        setupDone = setup.keys.contains("done") ? (setup["done"] as? Bool) : true
        attention = setup["attention"] as? Bool ?? false
        let app = obj["app"] as? [String: Any] ?? [:]
        version = app["version"] as? String ?? ""
        canUpdate = app["can_update"] as? Bool ?? false
        let upd = app["update"] as? [String: Any] ?? [:]
        updateState = upd["state"] as? String ?? ""
        if let progress = upd["progress"] as? [String: Any],
           let done = (progress["done"] as? NSNumber)?.doubleValue,
           let total = (progress["total"] as? NSNumber)?.doubleValue, total > 0 {
            updatePercent = min(100, max(0, Int((done / total * 100).rounded())))
        }
        if let ver = app["latest"] as? String, !ver.isEmpty {
            if let link = app["url"] as? String, link.hasPrefix(releasesPrefix), let url = URL(string: link) {
                latest = ver
                updateURL = url
            } else if canUpdate {
                latest = ver
            }
        }
        error = obj["error"] as? String ?? ""
        csrf = obj["csrf"] as? String ?? ""
        unread = obj["unread"] as? Int ?? 0
        let settings = obj["settings"] as? [String: Any] ?? [:]
        badge = settings["badge"] as? Bool ?? true
        notifyErrors = settings["notify_errors"] as? Bool ?? true
        launchAtLogin = settings["launch_at_login"] as? Bool
        for g in monitor["groups"] as? [[String: Any]] ?? [] {
            if let id = g["id"] as? String, let name = g["name"] as? String { groupNames[id] = name }
        }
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

/// /api/events 里的一条新事件
struct ConsoleEvent {
    var seq = 0
    var kind = ""  // message / error
    var group = ""
    var msg = ""
    var text = ""
    var quiet = false  // 免打扰时段内的，不弹

    /// 这条事件代表几条新消息：后端每组每轮最多逐条提醒 3 条，其余合成一条没有 msg_id 的「另有 N 条新消息」，算 N 条
    var count: Int {
        guard kind == "message", msg.isEmpty, text.hasPrefix("另有"), let n = Int(text.filter(\.isNumber)) else { return 1 }
        return n
    }

    init?(json o: [String: Any]) {
        guard let seq = o["seq"] as? Int else { return nil }
        self.seq = seq
        kind = o["kind"] as? String ?? ""
        group = Self.idText(o["group_id"])
        msg = Self.idText(o["msg_id"])
        text = o["text"] as? String ?? ""
        quiet = o["quiet"] as? Bool ?? false
    }

    private static func idText(_ v: Any?) -> String {
        if let s = v as? String { return s }
        if let n = v as? Int { return String(n) }
        return ""
    }
}

/// 要弹的一条通知；hash 是点开后控制台页面要跳到的地址
struct Banner {
    var title: String
    var body: String
    var hash: String
}

@main
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate, UNUserNotificationCenterDelegate {
    private static var shared: AppDelegate!

    static func main() {
        let app = NSApplication.shared
        shared = AppDelegate()
        app.delegate = shared
        app.run()
    }

    let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.httpAdditionalHeaders = ["X-Console-Key": consoleKey]  // 发给控制台的每个请求都带钥匙
        return URLSession(configuration: config)
    }()
    var server: Server?
    var status = Status()
    var readError = ""  // 权限不够这类问题只在真去读微信数据时才暴露，所以就绪后读一次会话列表
    var probed = false
    var triedStart = false
    var quitting = false
    var updating = false  // 自更新替换完成、准备重启退出：不弹「退出后监控会停止」确认框
    var checkingUpdate = false
    var sigtermSource: DispatchSourceSignal?
    var atLogin = false
    var eventCursor: Int?  // /api/events 读到哪了；nil = 还没拿过游标（第一次只记游标不弹）
    var fetchingEvents = false
    var eventsFailing = false
    var authPending = false  // 正在等用户点「允许通知」
    var waitingBanners: [Banner] = []  // 等授权期间攒着的通知
    var loginSyncFailed: Bool?  // 开机启动对表失败过的目标值，同一个值不反复试
    var adoptingLogin = false
    var adoptRetryAt = Date.distantPast
    var picking = false  // 选文件夹的面板开着
    var setupSeen = false  // 第一次读到状态时看过设置向导走完没有了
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
    lazy var updateItem = item("", #selector(openUpdate))
    lazy var checkUpdateItem = item("检查更新…", #selector(checkUpdate))
    lazy var loginItem = item("登录时自动打开", #selector(toggleLogin))
    lazy var logItem = item("查看日志", #selector(openLog))
    lazy var console: ConsoleWindow = {
        let window = ConsoleWindow()
        window.onMessage = { [weak self] body in
            switch body["action"] as? String {
            case "yuanbao-login": self?.openYuanbaoLogin()
            case "pick-folder": self?.pickFolder(key: body["key"] as? String ?? "")
            case "quit-wechat": self?.quitWeChat()
            case "window-drag":
                if let event = NSApp.currentEvent { self?.console.window.performDrag(with: event) }
            case "window-zoom":
                self?.console.window.performZoom(nil)
            case "app-updating":
                self?.updating = true
            default: break
            }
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
        // 代理要在启动完成前设好：点通知把 app 冷启动时，那次点击才送得到 didReceive
        UNUserNotificationCenter.current().delegate = self
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        rotateLog()
        note("启动" + (atLogin ? "（登录时自动打开）" : ""))
        signal(SIGTERM, SIG_IGN)
        let sig = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        sig.setEventHandler { [weak self] in
            note("收到 SIGTERM，进入更新重启退出")
            self?.updating = true
            NSApp.terminate(nil)
        }
        sig.resume()
        sigtermSource = sig
        buildMainMenu()
        lineItem.isEnabled = false
        let quit = NSMenuItem(title: "退出微信监控转发", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        quit.target = NSApp
        for i in [lineItem, .separator(), openItem, toggleItem, startItem, diskItem, recheckItem, updateItem, .separator(),
                  loginItem, checkUpdateItem, logItem, .separator(), quit] {
            menu.addItem(i)
        }
        menu.delegate = self
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.menu = menu
        statusItem.button?.imagePosition = .imageLeading
        if let project = releaseProject() {
            server = Server(project: project, release: true)
        } else if let dir = Bundle.main.object(forInfoDictionaryKey: "WCProjectDir") as? String,
                  FileManager.default.fileExists(atPath: dir + "/we-exporter") {
            server = Server(project: URL(fileURLWithPath: dir, isDirectory: true))
        }
        server?.onExit = { [weak self] code in self?.serverExited(code) }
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
            DispatchQueue.main.async { self.handle(parsed, answered: response != nil, locked: code == 401) }
        }.resume()
    }

    func handle(_ parsed: Status?, answered: Bool, locked: Bool = false) {
        let was = status.phase
        if let fresh = parsed {
            status = fresh
            if fresh.updateState == "relaunching" { updating = true }
            syncLogin()
            pollEvents()
            if !probed { probeSessions() }
            let jumpSetup = !setupSeen && fresh.setupDone == false
            if was != .ready {
                if !jumpSetup { console.reloadIfWaiting() }
                // 自测：对没在跑的监控发一次「停止」，看控制台认不认 app 带的 Origin 和令牌
                if ProcessInfo.processInfo.environment["WECHAT_MONITOR_SELFTEST"] != nil {
                    if !fresh.running { post("monitor-stop") { _ in } }
                    openYuanbaoLogin()
                }
            }
            // 还没走完设置向导：窗口打开就在向导页（页面自己也会拦；只在第一次拿到布尔值时带，之后不拦着用户去别处）
            if !setupSeen, let setupDone = fresh.setupDone {
                setupSeen = true
                if !setupDone { console.jump(to: "#setup") }
            }
        } else if locked {
            status = Status(.down, error: "\(port) 端口上的控制台不认这个 app 的钥匙：退出别处开着的控制台（比如终端里的）再试")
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

    // MARK: 事件和通知

    /// 状态读到之后顺手拉新事件。第一次不带 after，只记游标不弹；之后只处理比游标新的
    func pollEvents() {
        guard !fetchingEvents else { return }
        var parts = URLComponents(url: base.appendingPathComponent("api/events"), resolvingAgainstBaseURL: false)
        if let cursor = eventCursor { parts?.queryItems = [URLQueryItem(name: "after", value: String(cursor))] }
        guard let url = parts?.url else { return }
        fetchingEvents = true
        let request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 4)
        session.dataTask(with: request) { data, response, _ in
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            let body = code == 200 ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            DispatchQueue.main.async {
                self.fetchingEvents = false
                if let body {
                    self.eventsFailing = false
                    self.handleEvents(body)
                } else if !self.eventsFailing {
                    self.eventsFailing = true
                    note("读事件失败：" + (code == 0 ? "控制台没有响应" : "HTTP \(code)"))
                }
            }
        }.resume()
    }

    func handleEvents(_ body: [String: Any]) {
        guard let seq = body["seq"] as? Int else { return }
        guard let cursor = eventCursor else {
            eventCursor = seq
            note("事件游标 \(seq)")
            return
        }
        if seq < cursor {  // 控制台那边的事件库被重置了：从头对齐，不弹
            eventCursor = seq
            note("事件游标 \(seq)（比之前的 \(cursor) 小，重新对齐）")
            return
        }
        let events = (body["events"] as? [[String: Any]] ?? []).compactMap(ConsoleEvent.init(json:))
            .filter { $0.seq > cursor }.sorted { $0.seq < $1.seq }
        let next = events.last?.seq ?? seq  // 一次没给全就从最新一条往后接着拉
        if next != cursor {
            eventCursor = next
            note("事件游标 \(next)")
        }
        notify(events)
    }

    /// 免打扰的不弹；error 要看设置；同一轮超过 3 条合成一条
    func notify(_ events: [ConsoleEvent]) {
        var banners: [Banner] = []
        var messages = 0  // 新消息条数（汇总事件按它写的 N 算）
        var errors = 0
        for e in events where !e.quiet {
            let name = status.groupNames[e.group] ?? ""
            let text = String(e.text.prefix(200))
            switch e.kind {
            case "message":
                messages += e.count
                banners.append(Banner(title: name.isEmpty ? "微信新消息" : name, body: text.isEmpty ? "有一条新消息" : text,
                                      hash: e.msg.isEmpty ? "#inbox" : "#inbox/msg/" + e.msg))
            case "error" where status.notifyErrors:
                errors += 1
                banners.append(Banner(title: name.isEmpty ? "监控出错" : "监控出错 · " + name, body: text.isEmpty ? "看看控制台" : text,
                                      hash: e.group.isEmpty ? "#inbox" : "#inbox/" + e.group))
            default: break
            }
        }
        guard !banners.isEmpty else { return }
        if banners.count > 3 {
            let parts = [messages > 0 ? "\(messages) 条新消息" : "", errors > 0 ? "\(errors) 个监控出错" : ""].filter { !$0.isEmpty }
            banners = [Banner(title: "微信监控转发", body: parts.joined(separator: "，"), hash: "#inbox")]
        }
        deliver(banners)
    }

    /// 第一次要弹时才向系统要通知权限；等用户点的时候新来的先攒着
    func deliver(_ banners: [Banner]) {
        let center = UNUserNotificationCenter.current()
        center.getNotificationSettings { settings in
            let state = settings.authorizationStatus
            DispatchQueue.main.async {
                switch state {
                case .notDetermined:
                    self.waitingBanners = Array((self.waitingBanners + banners).suffix(10))
                    guard !self.authPending else { return }
                    self.authPending = true
                    center.requestAuthorization(options: [.alert, .sound]) { granted, error in
                        DispatchQueue.main.async {
                            self.authPending = false
                            let queued = self.waitingBanners
                            self.waitingBanners = []
                            note("通知授权：" + (granted ? "允许" : "不允许" + (error.map { "（\($0.localizedDescription)）" } ?? "")))
                            if granted { self.show(queued) }
                        }
                    }
                case .denied:
                    note("通知没有授权，丢掉 \(banners.count) 条（系统设置 → 通知 里打开）")
                default:
                    self.show(banners)
                }
            }
        }
    }

    func show(_ banners: [Banner]) {
        let center = UNUserNotificationCenter.current()
        for b in banners {
            let content = UNMutableNotificationContent()
            content.title = b.title
            content.body = b.body
            content.sound = .default
            content.userInfo = ["hash": b.hash]
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)) { error in
                if let error { DispatchQueue.main.async { note("发通知失败：\(error.localizedDescription)") } }
            }
        }
        note("弹通知 \(banners.count) 条")
    }

    /// 点通知：打开窗口，页面跳到 #inbox/msg/<id>
    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let hash = response.notification.request.content.userInfo["hash"] as? String
        let isClick = response.actionIdentifier == UNNotificationDefaultActionIdentifier
        DispatchQueue.main.async {
            if isClick { self.console.open(hash: hash) }
            completionHandler()
        }
    }

    // MARK: 选文件夹

    /// 页面发来 pick-folder：弹文件夹选择面板，选好把绝对路径用 folder-picked 事件交回页面；取消就什么都不发
    func pickFolder(key: String) {
        guard ["archive_dir", "channels_dir"].contains(key), !picking else { return }
        picking = true
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "选择"
        panel.message = key == "archive_dir" ? "选一个文件夹，存微信消息的 JSON 文件" : "选一个文件夹，存下载的视频号文件"
        let finished: (NSApplication.ModalResponse) -> Void = { [weak self] response in
            self?.picking = false
            guard response == .OK, let path = panel.url?.path else {
                note("选文件夹：取消")
                return
            }
            note("选文件夹 \(key)：\(path)")
            self?.console.web.evaluateJavaScript("""
                window.dispatchEvent(new CustomEvent('folder-picked', {detail: {key: \(jsLiteral(key)), path: \(jsLiteral(path))}}))
                """) { _, error in
                if let error { note("交回文件夹路径失败：\(error.localizedDescription)") }
            }
        }
        NSApp.activate(ignoringOtherApps: true)
        if console.window.isVisible {
            panel.beginSheetModal(for: console.window, completionHandler: finished)
        } else {
            panel.begin(completionHandler: finished)
        }
    }

    func render() {
        let problem = [status.error, readError, status.monitorError].first { !$0.isEmpty } ?? ""
        let needsDisk = problem.contains("磁盘访问") || problem.contains("PermissionError")
        let attention = status.phase == .ready && status.attention
        var line = "", symbol = "exclamationmark.bubble"
        switch status.phase {
        case .starting:
            (line, symbol) = ("控制台启动中…", "ellipsis.bubble")
        case .down:
            line = problem.isEmpty ? "控制台没在运行" : problem
        case .ready:
            if attention {
                line = "设置需要处理"
            } else if needsDisk {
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
        // 图标旁的数字是未读数：badge 关了或没有未读就什么都不显示；设置需要处理时不管 badge 开没开都显示「!」
        statusItem.button?.title = attention ? " !" : status.phase == .ready && status.badge && status.unread > 0 ? " \(status.unread)" : ""
        statusItem.button?.toolTip = "微信监控转发：" + line
        toggleItem.title = status.running ? "停止监控" : "开始监控"
        toggleItem.isHidden = status.phase != .ready || !status.initialized
        startItem.isHidden = status.phase != .down || server == nil
        diskItem.isHidden = !needsDisk
        recheckItem.isHidden = status.phase != .ready || problem.isEmpty
        let ver = String(status.latest.prefix(20))
        switch status.updateState {
        case "downloading" where status.canUpdate:
            if let pct = status.updatePercent {
                updateItem.title = "正在下载新版本 \(ver) (\(pct)%)…"
            } else {
                updateItem.title = "正在下载新版本 \(ver)…"
            }
        case "verifying" where status.canUpdate:
            updateItem.title = "正在校验新版本 \(ver)…"
        case "installing", "relaunching":
            updateItem.title = "正在更新到 \(ver)…"
        case "ready" where status.canUpdate:
            updateItem.title = "重启并更新到 \(ver)…"
        default:
            updateItem.title = "有新版本 \(ver)…"
        }
        let hasUpdate = !status.latest.isEmpty && (status.canUpdate || status.updateURL != nil)
        updateItem.isHidden = status.phase != .ready || !hasUpdate
        checkUpdateItem.isEnabled = !checkingUpdate
        loginItem.state = SMAppService.mainApp.status == .enabled ? .on : .off
        if line != lastLine {
            note("状态：" + line)
            lastLine = line
        }
    }

    func menuWillOpen(_ menu: NSMenu) { poll() }

    // MARK: 菜单动作

    /// 设置需要处理时直接带到向导页
    @objc func openConsole() { console.open(hash: status.attention ? "#setup" : nil) }

    @objc func openUpdate() {
        if status.canUpdate {
            if status.updateState == "ready" {
                let a = NSAlert()
                a.messageText = "重启并更新到 \(status.latest)？"
                a.informativeText = "新版本已下载并校验就绪。替换并重启后你的密钥、监控记录和监控组都会保留；重启后若提示需要磁盘权限，在向导第 1 步重新勾选一次即可。"
                a.addButton(withTitle: "立即重启并更新")
                a.addButton(withTitle: "查看更新设置")
                a.addButton(withTitle: "取消")
                NSApp.activate(ignoringOtherApps: true)
                let choice = a.runModal()
                if choice == .alertFirstButtonReturn {
                    updating = true
                    post("app-update-apply") { [weak self] error in
                        if let error {
                            self?.updating = false
                            self?.console.open(hash: "#settings/general")
                            self?.alert("更新没能完成", error)
                        }
                        self?.poll()
                    }
                } else if choice == .alertSecondButtonReturn {
                    console.open(hash: "#settings/general")
                }
                return
            }
            console.open(hash: "#settings/general")
            return
        }
        guard let url = status.updateURL else { return }
        NSWorkspace.shared.open(url)
    }

    @objc func checkUpdate() {
        guard status.phase == .ready else {
            alert("没能检查更新", "控制台还没连上，等启动好再试。")
            return
        }
        guard !checkingUpdate else { return }
        checkingUpdate = true
        render()
        postJSON("app-update-check") { [weak self] body, error in
            guard let self else { return }
            self.checkingUpdate = false
            self.render()
            self.poll()
            if let error {
                self.alert("检查更新失败", error)
                return
            }
            let appObj = (body?["app"] as? [String: Any]) ?? body ?? [:]
            let curVer = appObj["version"] as? String ?? self.status.version
            let latest = appObj["latest"] as? String ?? ""
            let canUpdate = appObj["can_update"] as? Bool ?? self.status.canUpdate
            let upd = appObj["update"] as? [String: Any] ?? [:]
            let updState = upd["state"] as? String ?? ""
            let updErr = upd["error"] as? String ?? ""
            let link = appObj["url"] as? String ?? ""
            let releaseURL = link.hasPrefix(releasesPrefix) ? URL(string: link) : self.status.updateURL
            if updState == "failed", !updErr.isEmpty {
                self.alert("检查更新失败", updErr)
                return
            }
            if !latest.isEmpty {
                if canUpdate {
                    self.console.open(hash: "#settings/general")
                } else {
                    let a = NSAlert()
                    a.messageText = "发现新版本 \(latest)"
                    a.informativeText = (curVer.isEmpty ? "" : "当前版本 \(curVer)。")
                        + "当前从源码目录或开发版外壳运行，不自动替换文件；请在终端用 git pull 更新源码，或打开 GitHub Release 页查看发行版。"
                    if releaseURL != nil { a.addButton(withTitle: "打开 Release 页") }
                    a.addButton(withTitle: "好")
                    NSApp.activate(ignoringOtherApps: true)
                    if a.runModal() == .alertFirstButtonReturn, let url = releaseURL {
                        NSWorkspace.shared.open(url)
                    }
                }
                return
            }
            self.alert("已是最新版本", curVer.isEmpty ? "当前运行的已是最新版本。" : "当前版本 \(curVer) 已是最新。")
        }
    }

    /// 页面「退出微信」：按正常退出来（terminate，不是强杀），微信有没存的东西会自己问
    func quitWeChat() {
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: weChatBundleID)
        note("退出微信：\(running.count) 个进程")
        for app in running { app.terminate() }
    }

    @objc func reloadConsole() {
        console.show(reload: true)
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
        guard !quitting && !updating else { return }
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
        postJSON(action, payload) { _, error in done(error) }
    }

    func postJSON(_ action: String, _ payload: [String: Any] = [:], done: @escaping ([String: Any]?, String?) -> Void) {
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
                done(body, message)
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

    /// 开关存在控制台的设置里（settings.launch_at_login），存好后再由 syncLogin 去改系统的登录项
    @objc func toggleLogin() {
        guard status.launchAtLogin != nil else {
            alert("没能修改登录时自动打开", "控制台还没连上：这个开关存在控制台的设置里，等控制台启动好再试。")
            return
        }
        let want = SMAppService.mainApp.status != .enabled
        // 只发这一项：控制台把它合并进当前设置，不会盖掉刚在页面上改的别的项
        post("settings-save", ["launch_at_login": want]) { error in
            if let error {
                self.alert("没能修改登录时自动打开", error)
                return
            }
            self.status.launchAtLogin = want
            self.syncLogin(userInitiated: true)
            self.render()
            self.poll()
        }
    }

    /// 系统的登录项跟着设置走：不一致才注册 / 注销，改不成写日志（同一个目标值不在每次轮询里反复试）
    func syncLogin(userInitiated: Bool = false) {
        guard let want = status.launchAtLogin, !adoptingLogin else { return }
        let service = SMAppService.mainApp
        // 升级前登录项是 app 自己直接开关的，设置里还是默认的「关」：第一次对表以系统里已有的为准写回设置，不悄悄关掉
        let defaults = UserDefaults.standard
        if !defaults.bool(forKey: "loginItemAdopted") && !userInitiated {
            if !want && service.status == .enabled {
                if Date() >= adoptRetryAt { adoptLoginItem() }
                return
            }
            defaults.set(true, forKey: "loginItemAdopted")
        }
        defer {
            if userInitiated && want && service.status == .requiresApproval { SMAppService.openSystemSettingsLoginItems() }
        }
        let isOn = service.status == .enabled || service.status == .requiresApproval
        guard isOn != want else {
            loginSyncFailed = nil
            return
        }
        guard loginSyncFailed != want || userInitiated else { return }
        do {
            if want { try service.register() } else { try service.unregister() }
            loginSyncFailed = nil
            note("登录时自动打开：跟着设置\(want ? "开" : "关")")
        } catch {
            loginSyncFailed = want
            note("登录时自动打开：跟着设置\(want ? "开" : "关")失败：\(error.localizedDescription)")
            if userInitiated {
                alert("没能修改登录时自动打开", error.localizedDescription)
            } else if want {
                revertLogin()  // 页面上开了、系统却开不上：只回写这一次（上面的 loginSyncFailed 让之后的轮询不再进到这里）
            }
        }
    }

    /// 页面把开机自动启动开成了「开」、系统注册不上：把设置改回「关」，别让页面一直显示开着
    func revertLogin() {
        post("settings-save", ["launch_at_login": false]) { error in
            if let error {
                note("登录时自动打开：注册不上，想把设置改回关也没存进去：\(error)")
            } else {
                self.status.launchAtLogin = false
                note("登录时自动打开：注册不上，把设置改回关")
                self.render()
            }
        }
    }

    /// 系统里登录项已经开着、设置里却是「关」：把「开」写回设置
    func adoptLoginItem() {
        adoptingLogin = true
        post("settings-save", ["launch_at_login": true]) { error in
            self.adoptingLogin = false
            if error != nil {
                self.adoptRetryAt = Date().addingTimeInterval(60)  // 存不进去就一分钟后再试，别每 3 秒一次
            } else {
                UserDefaults.standard.set(true, forKey: "loginItemAdopted")
                self.status.launchAtLogin = true
                note("登录时自动打开：系统里已经开着，把设置也改成开")
            }
        }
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
        if !updating && server?.owned == true && status.running {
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
    private let lightSize: NSSize  // 红绿灯的系统原尺寸（现在是 14pt）：缩小时仍按它画，见 tuckWindowButtons
    private var showingConsole = false
    private var destinations: [ObjectIdentifier: URL] = [:]

    var onMessage: (([String: Any]) -> Void)?

    override init() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        let bridge = Bridge()
        config.userContentController.add(bridge, name: "wechatMonitor")
        web = WKWebView(frame: .zero, configuration: config)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1080, height: 740),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        lightSize = NSWindow.standardWindowButton(.closeButton, for: window.styleMask)?.frame.size
            ?? NSSize(width: 14, height: 14)
        super.init()
        window.title = "微信监控转发"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isMovableByWindowBackground = false
        window.appearance = NSAppearance(named: .aqua)
        window.backgroundColor = NSColor(srgbRed: 0.961, green: 0.961, blue: 0.961, alpha: 1.0)
        window.minSize = NSSize(width: 820, height: 560)
        window.isReleasedWhenClosed = false
        window.contentView = web
        window.center()
        window.setFrameAutosaveName("ConsoleWindow")
        web.navigationDelegate = self
        web.uiDelegate = self
        bridge.handle = { [weak self] body in self?.onMessage?(body) }
        // 系统重排标题栏（第一次显示、改大小、退出全屏）会把红绿灯摆回原位，每次都再收一遍；进全屏时还原大小
        for name in [NSWindow.didBecomeKeyNotification, NSWindow.didResizeNotification,
                     NSWindow.didEndLiveResizeNotification, NSWindow.willEnterFullScreenNotification,
                     NSWindow.didExitFullScreenNotification] {
            _ = NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] n in
                self?.tuckWindowButtons(restore: n.name == NSWindow.willEnterFullScreenNotification)
            }
        }
    }

    /// 红绿灯整排放进页面 54pt 宽的窄栏（style.css 的 --wx-rail-w）：系统是 14pt 的灯、间距 9pt，
    /// 整排 60pt 放不下，所以间距照系统的，灯缩到 10pt（框缩小、画法仍按原尺寸，整颗按比例缩），
    /// 在标题栏里竖直居中。全屏时标题栏归系统管，只把大小还原
    private func tuckWindowButtons(restore: Bool = false) {
        let kinds: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]
        let buttons = kinds.compactMap { window.standardWindowButton($0) }
        guard buttons.count == 3, let bar = buttons[0].superview else { return }
        if restore || window.styleMask.contains(.fullScreen) {
            for button in buttons { button.setFrameSize(lightSize); button.setBoundsSize(lightSize) }
            return
        }
        let rail: CGFloat = 54, size: CGFloat = 10, gap: CGFloat = 9
        var x = ((rail - 3 * size - 2 * gap) / 2).rounded()
        let y = ((bar.bounds.height - size) / 2).rounded()
        for button in buttons {
            button.frame = NSRect(x: x, y: y, width: size, height: size)
            button.setBoundsSize(lightSize)  // 框改了大小，画的坐标仍是原尺寸 → 缩小着画
            x += size + gap
        }
    }

    func show(reload: Bool = false) {
        if reload || !showingConsole { load() }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func load() { web.load(URLRequest(url: consoleEntry())) }

    /// 通知点开：窗口带到前面，页面跳到 hash；页面还没载入控制台就带着 hash 直接载入
    func open(hash: String?) {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        jump(to: hash)
    }

    /// 只让页面跳到 hash，不动窗口：窗口现在没开也行，下次打开就在那里
    func jump(to hash: String?) {
        guard let hash, hash.hasPrefix("#") else {
            if !showingConsole { load() }
            return
        }
        if showingConsole {
            web.evaluateJavaScript("location.hash = \(jsLiteral(hash))") { _, error in
                if let error { note("跳到 \(hash) 失败：\(error.localizedDescription)") }
            }
        } else {
            web.load(URLRequest(url: consoleEntry(fragment: String(hash.dropFirst()))))
        }
    }

    func reloadIfWaiting() { if !showingConsole { load() } }

    private func isConsole(_ url: URL) -> Bool { url.host == "127.0.0.1" && url.port == port }

    private func placeholder() {
        web.loadHTMLString("""
            <meta charset="utf-8"><style>:root{color-scheme:light}body{font:14px -apple-system,sans-serif;display:grid;
            place-items:center;height:90vh;margin:0;background:#F5F5F5;color:#999999}</style><p>控制台启动中…稍等几秒会自动打开。</p>
            """, baseURL: nil)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if action.shouldPerformDownload { return decisionHandler(.download) }
        if isConsole(url) || ["blob", "about", "data"].contains(url.scheme ?? "") { return decisionHandler(.allow) }
        openExternal(url)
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
        let err = error as NSError
        if (err.domain == NSURLErrorDomain && err.code == NSURLErrorCancelled)
            || (err.domain == "WebKitErrorDomain" && err.code == 102) {
            return
        }
        showingConsole = false
        placeholder()
    }

    // 页面外的链接只放 http(s) 给默认浏览器：链接来自聊天内容，file://、自定义协议会打开本机程序
    private func openExternal(_ url: URL) {
        if ["http", "https"].contains(url.scheme?.lowercased() ?? "") { NSWorkspace.shared.open(url) }
    }

    // 链接是 target=_blank：控制台自己的页面留在窗口里，别的交给默认浏览器
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            if isConsole(url) { webView.load(action.request) } else { openExternal(url) }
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
