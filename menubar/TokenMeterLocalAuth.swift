import Cocoa

// Loopback is shared by every local account. The server answers data and settings
// requests only with the owner's 0600 API token, and the menu bar sends that token
// only to a Token Meter listener that runs under this account.

let tokenMeterServerPort = 8722

/// The owner's API token, or nil when the file is missing or malformed.
func tokenMeterAPIToken() -> String? {
    let path = ProcessInfo.processInfo.environment["TOKEN_METER_API_TOKEN"] ?? "~/.token-meter/api-token"
    let raw = (try? String(contentsOfFile: (path as NSString).expandingTildeInPath, encoding: .ascii)) ?? ""
    let token = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    return token.range(of: "^[A-Za-z0-9_-]{32,128}$", options: .regularExpression) == nil ? nil : token
}

/// PIDs of this account's processes listening on 127.0.0.1:<port>. lsof filtered by our
/// UID cannot list other accounts' sockets, so any result is ours.
func tokenMeterOwnListenerPIDs(port: Int) -> [pid_t] {
    let process = Process()
    let output = Pipe()
    process.executableURL = URL(fileURLWithPath: "/usr/sbin/lsof")
    process.arguments = ["-nP", "-a", "-u", String(getuid()), "-iTCP@127.0.0.1:\(port)", "-sTCP:LISTEN", "-t"]
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    process.arguments?.insert("-b", at: 0)  // never block on a stalled file system
    do { try process.run() } catch { return [] }
    // Stop a hung lsof after 3 s so the menu never freezes; a stopped probe means "not verified".
    let deadline = DispatchWorkItem { if process.isRunning { process.terminate() } }
    DispatchQueue.global().asyncAfter(deadline: .now() + 3, execute: deadline)
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    deadline.cancel()
    guard process.terminationReason == .exit else { return [] }
    return String(decoding: data, as: UTF8.self).split(separator: "\n").compactMap { pid_t($0) }
}

/// Remembers which of our processes owns the server port. A cheap kill(pid, 0) per
/// request confirms it is still alive; lsof runs again after it exits or every minute.
final class TokenMeterServerOwner {
    static let shared = TokenMeterServerOwner()
    private let lock = NSLock()
    private var pid: pid_t = 0
    private var checkedAt = Date.distantPast

    func verified() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        let age = Date().timeIntervalSince(checkedAt)
        if pid > 0, kill(pid, 0) == 0, age < 60 {
            return true
        }
        // While the server is down, probe at most every 10 s instead of on every poll.
        if pid == 0, age < 10 {
            return false
        }
        pid = tokenMeterOwnListenerPIDs(port: tokenMeterServerPort).first ?? 0
        checkedAt = Date()
        return pid > 0
    }
}

/// The token, only when the listener on the server port runs under this account.
func tokenMeterVerifiedToken() -> String? {
    guard let token = tokenMeterAPIToken(), TokenMeterServerOwner.shared.verified() else { return nil }
    return token
}

func tokenMeterRequest(_ url: URL, action: String? = nil, body: Data? = nil) -> URLRequest {
    var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 5.0)
    request.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
    if let token = tokenMeterVerifiedToken() {
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
    }
    if let action = action {
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(action, forHTTPHeaderField: "X-Token-Meter-Action")
        request.httpBody = body
    }
    return request
}

/// Synchronous authenticated GET for the smoke checks. Throws on a transport error or non-200.
func tokenMeterFetch(_ url: URL) throws -> Data {
    let done = DispatchSemaphore(value: 0)
    var result: Data?
    var status = 0
    URLSession.shared.dataTask(with: tokenMeterRequest(url)) { data, response, _ in
        status = (response as? HTTPURLResponse)?.statusCode ?? 0
        result = data
        done.signal()
    }.resume()
    done.wait()
    guard status == 200, let data = result else {
        throw NSError(domain: "TokenMeterMenuBar", code: 40,
                      userInfo: [NSLocalizedDescriptionKey: "Menu endpoint returned HTTP \(status)."])
    }
    return data
}

/// The /auth link that trades the token for the browser's HttpOnly session cookie, then
/// opens the requested path and hash. Keeps the path percent-encoded so session IDs survive.
func tokenMeterSignInURL(_ url: URL, token: String) -> URL? {
    guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return nil }
    var next = components.percentEncodedPath.isEmpty ? "/" : components.percentEncodedPath
    if let fragment = components.percentEncodedFragment { next += "#" + fragment }
    let unreserved = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
    guard let encoded = next.addingPercentEncoding(withAllowedCharacters: unreserved) else { return nil }
    return URL(string: "http://127.0.0.1:\(tokenMeterServerPort)/auth#t=\(token)&next=\(encoded)")
}

func openTokenMeterDashboard(_ url: URL) {
    NSWorkspace.shared.open(tokenMeterVerifiedToken().flatMap { tokenMeterSignInURL(url, token: $0) } ?? url)
}
