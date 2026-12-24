import AppKit
import ApplicationServices
import CoreAudio
import IOKit.hid

private let replayMark: Int64 = 0x4E3735
private let systemDefined = CGEventType(rawValue: UInt32(NSEvent.EventType.systemDefined.rawValue))!
private let mediaCodes = ["volume_up": 0, "volume_down": 1, "mute": 7, "play_pause": 16,
                         "media_next": 17, "media_prev": 18]

// macOS virtual key codes (ANSI positions). F21–F24 only have AppKit function-key characters.
private let keyCodes: [String: CGKeyCode] = {
    var codes: [String: CGKeyCode] = [
        "capslock": 0x39, "insert": 0x72, "help": 0x72, "numlock": 0x47,
        "cmd": 55, "ctrl": 59, "alt": 58, "shift": 56, "enter": 36, "tab": 48,
        "esc": 53, "space": 49, "backspace": 51, "delete": 117, "home": 115, "end": 119,
        "pageup": 116, "pagedown": 121, "left": 123, "up": 126, "right": 124, "down": 125,
        "-": 27, "=": 24, ",": 43, ".": 47, "/": 44, ";": 41, "'": 39,
        "[": 33, "]": 30, "\\": 42, "`": 50
    ]
    for (index, key) in "asdfhgzxcv".enumerated() { codes[String(key)] = CGKeyCode(index) }
    for (key, code) in zip("bqwertyuiopljknm", [11,12,13,14,15,17,16,32,34,31,35,37,38,40,45,46]) {
        codes[String(key)] = CGKeyCode(code)
    }
    for (index, code) in [29,18,19,20,21,23,22,26,28,25].enumerated() { codes[String(index)] = CGKeyCode(code) }
    for (index, code) in [82,83,84,85,86,87,88,89,91,92].enumerated() { codes["num\(index)"] = CGKeyCode(code) }
    let functions = [122,120,99,118,96,97,98,100,101,109,103,111,105,107,113,106,64,79,80,90]
    for (index, code) in functions.enumerated() { codes["f\(index + 1)"] = CGKeyCode(code) }
    return codes
}()

private let modifiers: [String: CGEventFlags] = ["cmd": .maskCommand, "shift": .maskShift,
                                                "ctrl": .maskControl, "alt": .maskAlternate]

private func post(_ event: CGEvent) {
    event.setIntegerValueField(.eventSourceUserData, value: replayMark)
    event.post(tap: .cghidEventTap)
}

private func keySequence(_ keys: [String]) throws -> [CGEvent] {
    guard !keys.isEmpty else { throw TapError("快捷键为空", "invalid_action") }
    var flags = CGEventFlags(), events = [CGEvent]()
    for down in [true, false] {
        for name in down ? keys : Array(keys.reversed()) {
            if let flag = modifiers[name] {
                if down { flags.insert(flag) } else { flags.remove(flag) }
            }
            let extended = ["f21", "f22", "f23", "f24"].firstIndex(of: name)
            guard let code = keyCodes[name] ?? (extended == nil ? nil : CGKeyCode.max),
                  let event = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)
            else { throw TapError("不支持的快捷键 \(name)", "invalid_action") }
            event.flags = flags
            if let extended {
                var character = UniChar(0xF718 + extended)
                event.keyboardSetUnicodeString(stringLength: 1, unicodeString: &character)
                event.flags.insert(.maskSecondaryFn)
            }
            events.append(event)
        }
    }
    return events
}

private func mediaEvent(_ code: Int, down: Bool) throws -> CGEvent {
    let state = (down ? 0xA : 0xB) << 8
    guard let event = NSEvent.otherEvent(with: .systemDefined, location: .zero,
            modifierFlags: NSEvent.ModifierFlags(rawValue: UInt(state)), timestamp: 0, windowNumber: 0,
            context: nil, subtype: 8, data1: (code << 16) | state, data2: -1)?.cgEvent
    else { throw TapError("创建媒体事件失败") }
    return event
}

private func sendAction(_ command: JSON) throws {
    let op = command["op"] as? String
    if op == "calculator" || op == "open" {
        let target = op == "calculator" ? "/System/Applications/Calculator.app" : command["target"] as? String
        guard let target, !target.isEmpty else { throw TapError("缺少打开目标", "invalid_action") }
        let destination: URL
        if let url = URL(string: target), url.scheme != nil { destination = url }
        else { destination = URL(fileURLWithPath: (target as NSString).expandingTildeInPath) }
        guard NSWorkspace.shared.open(destination) else { throw TapError("打开失败", "open_failed") }
        return
    }
    let events: [CGEvent]
    switch op {
    case "keys":
        events = try keySequence(command["keys"] as? [String] ?? [])
    case "media":
        guard let name = command["name"] as? String, let code = mediaCodes[name]
        else { throw TapError("未知媒体动作", "invalid_action") }
        events = try [mediaEvent(code, down: true), mediaEvent(code, down: false)]
    case "wheel":
        guard let n = command["notches"] as? Int32, n == 1 || n == -1
        else { throw TapError("滚动方向应为 ±1", "invalid_action") }
        if command["zoom"] as? Bool == true { events = try keySequence(["cmd", n > 0 ? "=" : "-"]) }
        else {
            let horizontal = command["horizontal"] as? Bool == true
            guard let event = CGEvent(scrollWheelEvent2Source: nil, units: .line, wheelCount: horizontal ? 2 : 1,
                                      wheel1: horizontal ? 0 : n, wheel2: horizontal ? -n : 0, wheel3: 0)
            else { throw TapError("创建滚轮事件失败") }
            events = [event]
        }
    default: throw TapError("未知动作", "invalid_action")
    }
    guard CGPreflightPostEventAccess() else { throw TapError("请授予辅助功能权限", "permission_denied") }
    events.forEach(post)
}

func actionWorker() throws {
    var buffer = Data(), chunk = [UInt8](repeating: 0, count: 4096)
    while stopRequested() == 0 {
        var input = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
        guard poll(&input, 1, 100) > 0 else { continue }
        let n = read(STDIN_FILENO, &chunk, chunk.count)
        if n <= 0 { return }
        buffer.append(contentsOf: chunk.prefix(n))
        while let end = buffer.firstIndex(of: 10) {
            let line = buffer[..<end]
            buffer.removeSubrange(...end)
            let reply: JSON = autoreleasepool {
                do {
                    guard let cmd = try JSONSerialization.jsonObject(with: line) as? JSON
                    else { throw TapError("需要 JSON 对象", "invalid_action") }
                    try sendAction(cmd)
                    return ["ok": true]
                } catch let e as TapError { return ["ok": false, "code": e.code, "error": e.message] }
                catch { return ["ok": false, "code": "invalid_action", "error": error.localizedDescription] }
            }
            try jsonLine(reply)
        }
    }
}

private let screenActionSpecs: [String: (usage: UInt32, trigger: String)] = [
    "primary": (0x6B, "screen:primary"),
    "secondary": (0x6C, "screen:secondary"),
    "prev": (0x6D, "screen:prev"),
    "next": (0x6E, "screen:next"),
    "up": (0x6F, "screen:up"),
    "down": (0x70, "screen:down"),
    "left": (0x71, "screen:left"),
    "right": (0x72, "screen:right"),
]

private struct ListenOptions {
    var devices = [[kIOHIDVendorIDKey: 0x1ea7, kIOHIDProductIDKey: 0x4884],
                   [kIOHIDVendorIDKey: 0x6d66, kIOHIDProductIDKey: 0x8572]]
    var screenPress = false, volumeTurns = false, volumePress = false, suppressMedia = false
    var activity = false  // wired sleep: keyless activity pulses from the wired keyboard
    var tapMS = 25
    var via = [UInt32: String]()
    var screenActions = [UInt32: String]()
    var elements: [[String: UInt32]] {
        var consumer = [UInt32]()
        if screenPress { consumer.append(0x192) }
        if volumeTurns { consumer += [0xE9, 0xEA] }
        if volumePress { consumer.append(0xE2) }
        var keyboard = Set(via.keys)
        keyboard.formUnion(screenActions.keys)
        var matched = consumer.map { [kIOHIDElementUsagePageKey: 12, kIOHIDElementUsageKey: $0] }
             + keyboard.sorted().map { [kIOHIDElementUsagePageKey: 7, kIOHIDElementUsageKey: $0] }
        if activity {
            // Whole keyboard (7) and consumer (12) pages: any element change is activity.
            // The callback below filters to the wired VID/PID and emits no usage or value.
            matched += [[kIOHIDElementUsagePageKey: 7], [kIOHIDElementUsagePageKey: 12]]
        }
        return matched
    }

    init(_ args: [String]) throws {
        let invalid = TapError("旋钮监听参数无效", "hid_error")
        var it = args.makeIterator()
        while let flag = it.next() {
            switch flag {
            case "--screen-press": screenPress = true
            case "--volume-turns": volumeTurns = true
            case "--volume-press": volumePress = true
            case "--suppress-media": suppressMedia = true
            case "--activity": activity = true
            case "--tap-ms":
                guard let text = it.next(), let n = Int(text), (0...60000).contains(n) else { throw invalid }
                tapMS = n
            case "--devices":
                guard let text = it.next() else { throw invalid }
                devices = try text.split(separator: ",").map { pair in
                    let fields = pair.split(separator: ":")
                    guard fields.count == 2, let vid = UInt16(fields[0], radix: 16),
                          let pid = UInt16(fields[1], radix: 16) else { throw invalid }
                    return [kIOHIDVendorIDKey: Int(vid), kIOHIDProductIDKey: Int(pid)]
                }
                guard !devices.isEmpty else { throw invalid }
            case "--via-map":
                guard let text = it.next() else { throw invalid }
                for pair in text.split(separator: ",") {
                    let fields = pair.split(separator: ":").map(String.init)
                    guard fields.count == 2, ["cw", "ccw", "press"].contains(fields[0]),
                          fields[1].first == "f", let n = UInt32(fields[1].dropFirst()), (13...20).contains(n),
                          via[0x68 + n - 13] == nil, !via.values.contains(fields[0]) else { throw invalid }
                    via[0x68 + n - 13] = fields[0]
                }
                guard !via.isEmpty else { throw invalid }
            case "--screen-actions":
                guard let text = it.next() else { throw invalid }
                for item in text.split(separator: ",") {
                    let name = String(item)
                    guard let spec = screenActionSpecs[name], screenActions[spec.usage] == nil else { throw invalid }
                    screenActions[spec.usage] = spec.trigger
                }
                guard !screenActions.isEmpty else { throw invalid }
            default: throw invalid
            }
        }
        for usage in via.keys { screenActions.removeValue(forKey: usage) }
        guard !elements.isEmpty else { throw TapError("请选择要监听的旋钮输入", "hid_error") }
    }
}

private final class KnobListener {
    let options: ListenOptions
    var tap: CFMachPort?
    var failure: Error?
    private var pressed = [IOHIDElement: UInt64]()
    private var activityPressed = Set<IOHIDElement>()  // element identity only, never usages
    private var lastActivityEmit = Date.distantPast
    // Quartz does not expose the keyboard VID/PID. Consume only edges whose HID
    // timestamp and key match a target report. An unattributed event passes through.
    private struct Edge {
        let element: IOHIDElement
        let key: Int
        let down: Bool
        let time: UInt64
        let held: UInt64
    }
    private var edges = [Edge]()
    private var suppressed = [IOHIDElement: UInt64]()
    // The HID and Quartz callbacks can arrive in either order. Wait for HID
    // in this mode without re-entering the default-mode Quartz tap.
    let hidMode = CFRunLoopMode("Neos75KnobHID" as CFString)
    let sentinelCodes: [UInt32: Int]

    init(_ options: ListenOptions) {
        self.options = options
        var codes = [UInt32: Int]()
        for usage in options.via.keys {
            if let code = keyCodes["f\(usage - 0x68 + 13)"] { codes[usage] = Int(code) }
        }
        for usage in options.screenActions.keys where codes[usage] == nil {
            if let code = keyCodes["f\(usage - 0x68 + 13)"] { codes[usage] = Int(code) }
        }
        sentinelCodes = codes
    }

    private func emitActivity() throws {
        let now = Date()
        guard now.timeIntervalSince(lastActivityEmit) >= 0.2 else { return }
        lastActivityEmit = now
        try jsonLine(["type": "activity"])  // keyless: no usage, value, or device detail
    }

    func activityHeartbeat() throws {
        // A held key produces no further IOHID value changes; keep pulsing while held.
        if !activityPressed.isEmpty { try emitActivity() }
    }

    private func noteActivity(_ value: IOHIDValue, page: UInt32) throws {
        guard options.activity, page == 7 || page == 12 else { return }
        let element = IOHIDValueGetElement(value)
        let device = IOHIDElementGetDevice(element)
        let vid = (IOHIDDeviceGetProperty(device, kIOHIDVendorIDKey as CFString) as? NSNumber)?.intValue
        let pid = (IOHIDDeviceGetProperty(device, kIOHIDProductIDKey as CFString) as? NSNumber)?.intValue
        guard vid == 0x1ea7, pid == 0x4884 else { return }  // wired only, not the 2.4G receiver
        if IOHIDValueGetIntegerValue(value) != 0 {
            activityPressed.insert(element)
        } else {
            activityPressed.remove(element)
        }
        try emitActivity()
    }

    func input(_ value: IOHIDValue) throws {
        let element = IOHIDValueGetElement(value), usage = IOHIDElementGetUsage(element)
        let page = IOHIDElementGetUsagePage(element)
        try noteActivity(value, page: page)
        let keyboard = page == 7
        switch (page, usage) {
        case (7, _) where options.via[usage] != nil: break
        case (7, _) where options.screenActions[usage] != nil: break
        case (12, 0x192) where options.screenPress: break
        case (12, 0xE2) where options.volumePress: break
        case (12, 0xE9...0xEA) where options.volumeTurns: break
        default: return
        }
        let down = IOHIDValueGetIntegerValue(value) != 0
        let ticks = IOHIDValueGetTimeStamp(value)
        let now = AudioConvertHostTimeToNanos(ticks)
        let start = pressed[element]
        guard down == (start == nil) else { return }
        if down { pressed[element] = now } else { pressed.removeValue(forKey: element) }
        let held = now &- (start ?? now)
        let media = [0xE9: 0, 0xEA: 1, 0xE2: 7][Int(usage)]
        if let key = keyboard ? sentinelCodes[usage] : (options.suppressMedia ? media : nil) {
            edges.append(Edge(element: element, key: key, down: down, time: now, held: held))
            if edges.count > 64 { edges.removeFirst() }
        }
        if keyboard, options.via[usage] == nil, let trigger = options.screenActions[usage] {
            guard down else { return }
            try jsonLine(["type": "trigger", "trigger": trigger, "source": "hid"])
            return
        }
        let knob: String, event: Int
        if keyboard {
            guard let slot = options.via[usage] else { return }
            knob = "volume"
            if slot == "press" { event = down ? 0 : 2 }
            else if down { event = slot == "cw" ? 1 : -1 } else { return }
        } else if usage == 0xE9 || usage == 0xEA {
            guard !down, held <= UInt64(options.tapMS) * 1_000_000 else { return }
            knob = "volume"
            event = usage == 0xE9 ? 1 : -1
        } else {
            knob = usage == 0x192 ? "screen" : "volume"
            event = down ? 0 : 2
        }
        try jsonLine(["type": "event", "knob": knob, "value": event, "source": keyboard ? "via_key" : "hid"])
    }

    func removed(_ device: IOHIDDevice) {
        activityPressed = activityPressed.filter { IOHIDElementGetDevice($0) != device }
        for element in pressed.keys where IOHIDElementGetDevice(element) == device {
            // No key-up will follow this device. Tell the mapper to discard its held gestures.
            failure = TapError("按下旋钮时键盘已断开", "hid_error")
            return
        }
    }

    func consume(_ type: CGEventType, _ event: CGEvent) -> Bool {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let tap { CGEvent.tapEnable(tap: tap, enable: true) }
            return false
        }
        guard event.getIntegerValueField(.eventSourceUserData) != replayMark else { return false }
        let key: Int, down: Bool
        if type == systemDefined {
            guard options.suppressMedia, let ns = NSEvent(cgEvent: event), ns.subtype.rawValue == 8 else { return false }
            key = ns.data1 >> 16
            guard (options.volumeTurns && (key == 0 || key == 1)) || (options.volumePress && key == 7)
            else { return false }
            down = (ns.data1 >> 8) & 0xFF == 0xA
        } else {
            guard type == .keyDown || type == .keyUp else { return false }
            key = Int(event.getIntegerValueField(.keyboardEventKeycode))
            guard sentinelCodes.values.contains(key) else { return false }
            down = type == .keyDown
        }
        func index() -> Int? {
            edges.firstIndex { $0.key == key && $0.down == down && $0.time == event.timestamp }
        }
        if index() == nil {
            _ = CFRunLoopRunInMode(hidMode, 0.003, true)
        }
        guard let i = index() else { return false }
        let edge = edges.remove(at: i)
        if down {
            suppressed[edge.element] = edge.time
        } else if suppressed.removeValue(forKey: edge.element) != edge.time &- edge.held {
            // The down passed through. Keep its up and never replay another down.
            return false
        }
        if type == systemDefined, !down, (key == 0 || key == 1), edge.held > UInt64(options.tapMS) * 1_000_000 {
            // Replay the held Fn key as an ordered, tagged pair.
            if CGPreflightPostEventAccess(),
               let pair = try? [mediaEvent(key, down: true), mediaEvent(key, down: false)] {
                pair.forEach(post)
            }
        }
        return true
    }
}

func listenKnobs(_ args: [String]) throws {
    let options = try ListenOptions(args), state = KnobListener(options)
    let permissions = ["input_monitoring": CGPreflightListenEventAccess(), "accessibility": AXIsProcessTrusted()]
    guard permissions["input_monitoring"] == true else { throw TapError("请授予输入监控权限", "permission_denied") }
    let manager = IOHIDManagerCreate(kCFAllocatorDefault, IOOptionBits(kIOHIDOptionsTypeNone))
    IOHIDManagerSetDeviceMatchingMultiple(manager, options.devices as CFArray)
    IOHIDManagerSetInputValueMatchingMultiple(manager, options.elements as CFArray)
    let context = Unmanaged.passUnretained(state).toOpaque()
    IOHIDManagerRegisterInputValueCallback(manager, { context, result, _, value in
        let state = Unmanaged<KnobListener>.fromOpaque(context!).takeUnretainedValue()
        do {
            guard result == kIOReturnSuccess else { throw TapError("HID 输入失败 \(result)", "hid_error") }
            try state.input(value)
        } catch { state.failure = error }
    }, context)
    IOHIDManagerRegisterDeviceRemovalCallback(manager, { context, _, _, device in
        Unmanaged<KnobListener>.fromOpaque(context!).takeUnretainedValue().removed(device)
    }, context)
    let loop = CFRunLoopGetCurrent()!
    // Scheduling the same manager twice aborts on macOS 27. Register once
    // for both the default loop and the nested HID wait.
    CFRunLoopAddCommonMode(loop, state.hidMode)
    IOHIDManagerScheduleWithRunLoop(manager, loop, CFRunLoopMode.commonModes.rawValue)
    defer {
        IOHIDManagerUnscheduleFromRunLoop(manager, loop, CFRunLoopMode.commonModes.rawValue)
    }
    let opened = IOHIDManagerOpen(manager, IOOptionBits(kIOHIDOptionsTypeNone))
    guard opened == kIOReturnSuccess else {
        throw TapError("打开 HID 失败 \(opened)", opened == kIOReturnNotPermitted ? "permission_denied" : "hid_error")
    }
    defer { IOHIDManagerClose(manager, IOOptionBits(kIOHIDOptionsTypeNone)) }
    var source: CFRunLoopSource?
    let needKeyTap = !state.sentinelCodes.isEmpty
    if options.suppressMedia || needKeyTap {
        if options.suppressMedia && !CGPreflightPostEventAccess() {
            throw TapError("回放媒体键需要辅助功能权限", "permission_denied")
        }
        var mask: CGEventMask = options.suppressMedia ? 1 << systemDefined.rawValue : 0
        if needKeyTap { mask |= 1 << CGEventType.keyDown.rawValue | 1 << CGEventType.keyUp.rawValue }
        if permissions["accessibility"] == true, let tap = CGEvent.tapCreate(tap: .cghidEventTap,
            place: .headInsertEventTap, options: .defaultTap, eventsOfInterest: mask,
            callback: { _, type, event, context in
                let state = Unmanaged<KnobListener>.fromOpaque(context!).takeUnretainedValue()
                return state.consume(type, event) ? nil : Unmanaged.passUnretained(event)
            }, userInfo: context) {
            state.tap = tap
            source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
            CFRunLoopAddSource(loop, source, .defaultMode)
            CGEvent.tapEnable(tap: tap, enable: true)
        } else if options.suppressMedia || !options.via.isEmpty {
            throw TapError("事件拦截需要辅助功能权限", "permission_denied")
        }
    }
    defer {
        if let source { CFRunLoopRemoveSource(loop, source, .defaultMode) }
        if let tap = state.tap { CFMachPortInvalidate(tap) }
    }
    try jsonLine(["type": "ready", "hid": true, "tap": state.tap != nil, "permissions": permissions])
    while !shouldStop() {
        autoreleasepool { _ = CFRunLoopRunInMode(.defaultMode, 0.05, false) }
        if let error = state.failure { throw error }
        do { try state.activityHeartbeat() } catch { state.failure = error }
    }
}
