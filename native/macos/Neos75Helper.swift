import Foundation
import AppKit
import IOKit
import CoreAudio
import CoreGraphics
import ApplicationServices

// stdin is the parent's lifetime pipe. Polling also bounds shutdown when stdout is full.
func shouldStop(_ milliseconds: Int32 = 0) -> Bool {
    var input = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
    if stopRequested() != 0 { return true }
    if poll(&input, 1, milliseconds) > 0 {
        var byte: UInt8 = 0
        if read(STDIN_FILENO, &byte, 1) <= 0 { return true }
    }
    return stopRequested() != 0
}

struct OutputClosed: Error {}
func writeData(_ data: Data) throws {
    try data.withUnsafeBytes { bytes in
        var offset = 0
        while offset < bytes.count {
            let n = write(STDOUT_FILENO, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
            if n > 0 { offset += n; continue }
            if errno == EINTR { continue }
            if errno == EAGAIN && !shouldStop(10) { continue }
            throw OutputClosed()
        }
    }
}

func jsonLine(_ value: JSON) throws {
    var bytes = try JSONSerialization.data(withJSONObject: value)
    bytes.append(10)
    try writeData(bytes)
}

func frame(_ magic: String, _ payload: Data) throws {
    var header = Data(magic.utf8)
    var length = UInt32(payload.count).littleEndian
    withUnsafeBytes(of: &length) { header.append(contentsOf: $0) }
    try writeData(header)
    try writeData(payload)
}

func control(_ value: JSON) throws {
    try frame("N75J", JSONSerialization.data(withJSONObject: value))
}

func thermalState() -> String {
    switch ProcessInfo.processInfo.thermalState {
    case .nominal: return "nominal"
    case .fair: return "fair"
    case .serious: return "serious"
    case .critical: return "critical"
    @unknown default: return "unknown"
    }
}

func registry(_ serviceClass: String, visit: (NSDictionary) -> Void) {
    var iterator: io_iterator_t = 0
    guard IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching(serviceClass), &iterator) == 0 else { return }
    defer { IOObjectRelease(iterator) }
    while true {
        let service = IOIteratorNext(iterator)
        if service == 0 { break }
        defer { IOObjectRelease(service) }
        var props: Unmanaged<CFMutableDictionary>?
        if IORegistryEntryCreateCFProperties(service, &props, kCFAllocatorDefault, 0) == 0,
           let dict = props?.takeRetainedValue() { visit(dict as NSDictionary) }
    }
}

func reading(_ value: Any?, _ range: ClosedRange<Double>) -> Int? {
    guard let n = value as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
          range.contains(n.doubleValue) else { return nil }
    return Int(n.doubleValue.rounded())
}

func sensors() -> JSON {
    var gpu: Int?, gpuTemp: Int?, socTemp: Int?
    registry("IOAccelerator") { properties in
        guard let stats = properties["PerformanceStatistics"] as? NSDictionary else { return }
        if let u = reading(stats["Device Utilization %"], 0...100) { gpu = max(gpu ?? 0, u) }
        // Only keys with explicit Celsius units. Many Apple GPUs expose neither.
        gpuTemp = gpuTemp ?? reading(stats["Temperature(C)"], 10...115)
        socTemp = socTemp ?? reading(stats["SoC Temperature(C)"], 10...115)
    }
    registry("IOHWSensor") { properties in
        guard properties["type"] as? String == "temperature",
              let location = (properties["location"] as? String)?.lowercased(),
              let raw = properties["current-value"] as? NSNumber,
              let celsius = reading(raw.doubleValue / 65536, 10...115) else { return }
        if ["gpu", "gpu diode", "gpu die"].contains(location) { gpuTemp = gpuTemp ?? celsius }
        if ["soc", "soc die"].contains(location) { socTemp = socTemp ?? celsius }
    }
    let source: String? = gpuTemp != nil ? "gpu" : (socTemp != nil ? "soc" : nil)
    return ["gpu": gpu as Any, "gpu_temp_c": gpuTemp as Any, "soc_temp_c": socTemp as Any,
            "temp_source": source as Any, "thermal_state": thermalState()]
}

func capabilities() -> JSON {
    let v = ProcessInfo.processInfo.operatingSystemVersion
    #if arch(arm64)
    let arch = "arm64"
    #else
    let arch = "x86_64"
    #endif
    let supported: Bool
    if #available(macOS 14.2, *) { supported = true } else { supported = false }
    return ["platform": "darwin", "macos_version": "\(v.majorVersion).\(v.minorVersion).\(v.patchVersion)",
            "arch": arch, "knob_helper": true, "core_audio_tap_supported": supported, "sensors": sensors(),
            "permissions": ["accessibility": AXIsProcessTrusted(), "input_monitoring": CGPreflightListenEventAccess(),
                            "post_events": CGPreflightPostEventAccess(), "audio_capture": "prompt_on_use"] as JSON]
}

struct TapError: Error {
    let code: String
    let message: String
    init(_ message: String, _ code: String = "device_error") { self.code = code; self.message = message }
}

func check(_ status: OSStatus, _ operation: String) throws {
    if status != noErr {
        let denied = status == kAudioDevicePermissionsError || status == -54
        throw TapError("\(operation): OSStatus \(status)", denied ? "permission_denied" : "device_error")
    }
}

func address(_ selector: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                               mElement: kAudioObjectPropertyElementMain)
}

func property<T>(_ id: AudioObjectID, _ selector: AudioObjectPropertySelector, _ value: inout T) throws {
    var addr = address(selector), size = UInt32(MemoryLayout<T>.size)
    try withUnsafeMutablePointer(to: &value) { p in
        try check(AudioObjectGetPropertyData(id, &addr, 0, nil, &size, p), "read property \(selector)")
    }
}

@available(macOS 14.2, *)
func capture(untilChange changed: DispatchSemaphore) throws {
    let system = AudioObjectID(kAudioObjectSystemObject)
    var device: AudioDeviceID = 0
    try property(system, kAudioHardwarePropertyDefaultOutputDevice, &device)
    guard device != 0 else { throw TapError("No default output device") }
    let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
    desc.isPrivate = true
    desc.muteBehavior = .unmuted
    var tap: AudioObjectID = 0
    try check(AudioHardwareCreateProcessTap(desc, &tap), "create process tap")
    defer { AudioHardwareDestroyProcessTap(tap) }
    var format = AudioStreamBasicDescription()
    try property(tap, kAudioTapPropertyFormat, &format)
    guard format.mFormatID == kAudioFormatLinearPCM, format.mFormatFlags & kAudioFormatFlagIsFloat != 0,
          format.mBitsPerChannel == 32, format.mChannelsPerFrame == 2, format.mSampleRate > 0
    else { throw TapError("Tap did not negotiate stereo float32") }

    let config: JSON = [kAudioAggregateDeviceNameKey: "Neos75 Audio", kAudioAggregateDeviceUIDKey: UUID().uuidString,
                        kAudioAggregateDeviceIsPrivateKey: true, kAudioAggregateDeviceTapAutoStartKey: true,
                        kAudioAggregateDeviceTapListKey: [[kAudioSubTapUIDKey: desc.uuid.uuidString,
                                                           kAudioSubTapDriftCompensationKey: true] as JSON]]
    var aggregate: AudioDeviceID = 0
    try check(AudioHardwareCreateAggregateDevice(config as CFDictionary, &aggregate), "create aggregate")
    defer { AudioHardwareDestroyAggregateDevice(aggregate) }
    guard let ring = ringCreate() else { throw TapError("Cannot allocate audio ring") }
    defer { free(UnsafeMutableRawPointer(ring)) }
    var proc: AudioDeviceIOProcID?
    try check(AudioDeviceCreateIOProcID(aggregate, ringIO, UnsafeMutableRawPointer(ring), &proc), "create IOProc")
    guard let proc else { throw TapError("Missing IOProc") }
    defer { AudioDeviceDestroyIOProcID(aggregate, proc) }
    try check(AudioDeviceStart(aggregate, proc), "start IOProc")
    defer { AudioDeviceStop(aggregate, proc) }
    try control(["type": "format", "channels": 2, "sample_fmt": "f32",
                 "sample_rate": format.mSampleRate, "device_id": device])
    var samples = [Float](repeating: 0, count: 8192)
    while !shouldStop() && changed.wait(timeout: .now()) == .timedOut {
        let count = ringRead(ring, &samples, 4096)
        if count > 0 {
            try samples.withUnsafeBytes { try frame("N75A", Data($0.prefix(Int(count) * 8))) }
        } else if shouldStop(8) { return }
    }
}

@available(macOS 14.2, *)
func audioTap() throws {
    var addr = address(kAudioHardwarePropertyDefaultOutputDevice)
    let system = AudioObjectID(kAudioObjectSystemObject), changed = DispatchSemaphore(value: 0)
    let queue = DispatchQueue(label: "Neos75Helper.output")
    let listener: AudioObjectPropertyListenerBlock = { _, _ in changed.signal() }
    try check(AudioObjectAddPropertyListenerBlock(system, &addr, queue, listener), "watch output device")
    defer { AudioObjectRemovePropertyListenerBlock(system, &addr, queue, listener) }
    while !shouldStop() { try capture(untilChange: changed) }
}

func periodic(_ seconds: Double, _ snapshot: () -> JSON) throws {
    while !shouldStop() {
        try autoreleasepool { try jsonLine(snapshot()) }
        let until = ProcessInfo.processInfo.systemUptime + seconds
        repeat {
            if shouldStop(Int32(min(0.1, max(0, until - ProcessInfo.processInfo.systemUptime)) * 1000)) { return }
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.001))
        } while ProcessInfo.processInfo.systemUptime < until
    }
}

func requestPermission(_ pane: String) -> JSON {
    switch pane {
    case "accessibility":
        let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        let ax = AXIsProcessTrustedWithOptions([promptKey: true] as CFDictionary)
        let post = CGPreflightPostEventAccess() || CGRequestPostEventAccess()
        return ["ok": true, "pane": pane, "granted": ax, "post_events": post, "prompted": true]
    case "input_monitoring":
        let granted = CGPreflightListenEventAccess() || CGRequestListenEventAccess()
        return ["ok": true, "pane": pane, "granted": granted, "prompted": true]
    case "audio_capture":
        if #available(macOS 14.2, *) {
            let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
            desc.isPrivate = true
            desc.muteBehavior = .unmuted
            var tap: AudioObjectID = 0
            let status = AudioHardwareCreateProcessTap(desc, &tap)
            if status == noErr && tap != 0 {
                AudioHardwareDestroyProcessTap(tap)
                return ["ok": true, "pane": pane, "granted": true, "prompted": true]
            }
            return ["ok": true, "pane": pane, "granted": false, "prompted": true, "os_status": Int(status)]
        }
        return ["ok": false, "pane": pane, "granted": false, "error": "需要 macOS 14.2 或更高版本"]
    case "automation":
        for id in ["com.apple.Music", "com.spotify.client"] {
            guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: id).first else { continue }
            let event = AE(eventClass: fourCC("core"), eventID: fourCC("getd"),
                           targetDescriptor: AE(processIdentifier: app.processIdentifier),
                           returnID: -1, transactionID: 0)
            event.setParam(propertySpec("pnam"), forKeyword: fourCC("----"))
            do {
                let reply = try event.sendEvent(options: [.waitForReply, .canInteract], timeout: 3)
                let err = reply.paramDescriptor(forKeyword: fourCC("errn"))?.int32Value ?? 0
                return ["ok": true, "pane": pane, "granted": err == 0, "target": id, "prompted": true]
            } catch let e as NSError {
                return ["ok": true, "pane": pane, "granted": false, "target": id, "prompted": true, "code": e.code]
            }
        }
        return ["ok": true, "pane": pane, "granted": false, "prompted": false]
    default:
        return ["ok": false, "pane": pane, "error": "未知权限项"]
    }
}

// The display can sleep while the computer is still running. No input tap is required.
func watchDisplays() throws {
    let center = NSWorkspace.shared.notificationCenter
    let sleep = center.addObserver(forName: NSWorkspace.screensDidSleepNotification,
                                   object: nil, queue: .main) { _ in
        try? jsonLine(["off": true])
    }
    let wake = center.addObserver(forName: NSWorkspace.screensDidWakeNotification,
                                  object: nil, queue: .main) { _ in
        try? jsonLine(["off": false])
    }
    defer {
        center.removeObserver(sleep)
        center.removeObserver(wake)
    }
    try jsonLine(["off": CGDisplayIsAsleep(CGMainDisplayID()) != 0])
    while !shouldStop() {
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.4))
    }
}

func usage() -> Never {
    fputs("Usage: Neos75Helper capabilities | request-permission PANE | calendar [--start SEC] [--end SEC] | sensors [--interval SEC] | media-watch [--once | --interval SEC] [--system-media DIR] | display-watch | audio-tap | knob-listen [options] | action-send\n", stderr)
    exit(2)
}

@main
enum Neos75Helper {
    static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        let reqPerm = args.first == "request-permission"
        if reqPerm && args.count != 2 { usage() }
        var once = false
        var interval: Double?
        var systemMedia: String?
        var calStart: Double?
        var calEnd: Double?
        if args.first == "media-watch" {
            var index = 1
            while index < args.count {
                switch args[index] {
                case "--once":
                    once = true
                    index += 1
                case "--interval":
                    guard index + 1 < args.count, let value = Double(args[index + 1]),
                          value.isFinite, value > 0 else { usage() }
                    interval = value
                    index += 2
                case "--system-media":
                    guard index + 1 < args.count, args[index + 1].hasPrefix("/") else { usage() }
                    systemMedia = args[index + 1]
                    index += 2
                default:
                    usage()
                }
            }
        } else if args.first == "calendar" {
            var index = 1
            while index < args.count {
                switch args[index] {
                case "--start":
                    guard index + 1 < args.count, let value = Double(args[index + 1]),
                          value.isFinite else { usage() }
                    calStart = value
                    index += 2
                case "--end":
                    guard index + 1 < args.count, let value = Double(args[index + 1]),
                          value.isFinite else { usage() }
                    calEnd = value
                    index += 2
                default:
                    usage()
                }
            }
        } else if args.count == 3, args[0] == "sensors", args[1] == "--interval",
                  let value = Double(args[2]), value.isFinite, value > 0 {
            interval = value
        } else if args.count == 1 || args.first == "knob-listen" || reqPerm {
            interval = nil
        } else {
            usage()
        }

        // One-shot permission commands must honor the parent's SIGTERM timeout during native calls.
        if !reqPerm && args.first != "capabilities" && args.first != "calendar" { watchSignals() }
        // Only change pipe flags on streaming commands; an interactive shell shares its tty flags.
        var outputStat = stat()
        if (!once && (args[0] == "knob-listen" || args[0] == "audio-tap" || args[0] == "media-watch" || interval != nil)),
           fstat(STDOUT_FILENO, &outputStat) == 0, (outputStat.st_mode & S_IFMT) == S_IFIFO {
            _ = fcntl(STDOUT_FILENO, F_SETFL, fcntl(STDOUT_FILENO, F_GETFL) | O_NONBLOCK)
        }
        do {
            switch args[0] {
            case "action-send": try actionWorker()
            case "display-watch": try watchDisplays()
            case "knob-listen": try listenKnobs(Array(args.dropFirst()))
            case "capabilities": try jsonLine(capabilities())
            case "request-permission": try jsonLine(requestPermission(args[1]))
            case "calendar": try jsonLine(calendarSnapshot(start: calStart, end: calEnd))
            case "sensors":
                if let interval { try periodic(interval, sensors) } else { try jsonLine(sensors()) }
            case "media-watch":
                if once { try jsonLine(mediaOnceSnapshot(systemMedia)) }
                else { try mediaWatch(interval ?? 1, systemMedia) }
            case "audio-tap":
                if #available(macOS 14.2, *) { try audioTap() }
                else { throw TapError("Core Audio process taps require macOS 14.2", "unsupported") }
            default: usage()
            }
        } catch let e as TapError {
            let message: JSON = ["type": "error", "code": e.code, "message": e.message]
            if args[0] == "knob-listen" { try? jsonLine(message) } else { try? control(message) }
            exit(1)
        } catch is OutputClosed {
            exit(0)
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }
}
