import Foundation

let tokenMeterServerLaunchLabel = "com.token-meter.server"

/// `launchctl kickstart -k` stops a running server and starts it again, or
/// starts it when it is loaded but not running. Returns the exit status.
func restartTokenMeterServer() -> Int32? {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
    process.arguments = ["kickstart", "-k", "gui/\(getuid())/\(tokenMeterServerLaunchLabel)"]
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice
    let finished = DispatchSemaphore(value: 0)
    process.terminationHandler = { _ in finished.signal() }
    do {
        try process.run()
    } catch {
        return nil
    }
    if finished.wait(timeout: .now() + 15) == .timedOut {
        process.terminate()
        return nil
    }
    return process.terminationStatus
}
