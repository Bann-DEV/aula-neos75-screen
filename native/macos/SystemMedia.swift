import AppKit
import Foundation

// Optional system-wide now playing (macOS 15.4+ needs the Apple-signed perl host, see native/macos/media-remote).
// Everything here reads that adapter's JSON; nothing controls a player.

private let perlExecutable = "/usr/bin/perl"

struct SystemMediaAdapter {
    let directory: String

    var script: String { directory + "/mediaremote-adapter.pl" }
    var framework: String { directory + "/MediaRemoteAdapter.framework" }
    var testClient: String { directory + "/MediaRemoteAdapterTestClient" }

    static func resolve(_ path: String?) -> SystemMediaAdapter? {
        guard let path, path.hasPrefix("/") else { return nil }
        let adapter = SystemMediaAdapter(directory: path)
        guard FileManager.default.fileExists(atPath: adapter.script),
              FileManager.default.fileExists(atPath: adapter.framework),
              FileManager.default.fileExists(atPath: adapter.testClient) else { return nil }
        return adapter
    }

    // The adapter's own probe: only the entitled host can read another app's session.
    func isEntitled() -> Bool {
        guard let result = runTool(perlExecutable,
                                   [script, framework, testClient, "test"], timeout: 15) else { return false }
        return result.status == 0
    }

    func snapshot() -> JSON? {
        guard let result = runTool(perlExecutable, [script, framework, "get", "--micros"],
                                   timeout: 10), result.status == 0 else { return nil }
        guard let payload = try? JSONSerialization.jsonObject(with: result.stdout) else { return nil }
        guard let dictionary = payload as? JSON else { return [:] }  // "null": no session at all
        return dictionary
    }
}

struct ToolResult {
    let status: Int32
    let stdout: Data
}

func runTool(_ executable: String, _ arguments: [String], timeout: Double) -> ToolResult? {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: executable)
    process.arguments = arguments
    let output = Pipe()
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    let finished = DispatchSemaphore(value: 0)
    process.terminationHandler = { _ in finished.signal() }
    do {
        try process.run()
    } catch {
        return nil
    }
    // The initial snapshot can contain megabytes of artwork. Drain stdout while the
    // adapter runs so it cannot block on a full pipe before signalling termination.
    let deadline = DispatchTime.now() + timeout
    let handle = output.fileHandleForReading
    var descriptor = pollfd(fd: handle.fileDescriptor, events: Int16(POLLIN), revents: 0)
    var data = Data()
    while DispatchTime.now() < deadline {
        guard poll(&descriptor, 1, 50) > 0 else { continue }
        let chunk = handle.availableData
        if chunk.isEmpty {
            if finished.wait(timeout: deadline) == .success {
                return ToolResult(status: process.terminationStatus, stdout: data)
            }
            break
        }
        data.append(chunk)
    }
    if process.isRunning { process.terminate() }
    return nil
}

// Turns adapter payloads (microseconds, epoch timestamp, diff artwork) into the row the service consumes.
final class SystemMediaReader {
    private var payload: JSON?
    private var names: [String: String] = [:]
    private var lastRawArtwork: String = ""
    private var artworkId: String = ""
    private var artworkB64: String = ""
    private var lastEmittedArtworkId: String = ""
    private var lastEmittedTrackKey: String = ""

    func row(_ payload: JSON, diff: Bool = false, at now: Date = Date()) -> JSON {
        if !diff && payload.isEmpty {
            reset()
            return mediaEmptyRow("not_running")
        }
        if diff, var current = self.payload {
            for (key, value) in payload {
                if value is NSNull {
                    current.removeValue(forKey: key)
                } else {
                    current[key] = value
                }
            }
            self.payload = current
        } else {
            self.payload = payload
        }
        syncArtwork()
        guard var out = currentRow(at: now) else { return mediaEmptyRow("not_running") }
        let trackKey = [out["source"] as? String ?? "", out["title"] as? String ?? "",
                        out["artist"] as? String ?? "", out["album"] as? String ?? ""].joined(separator: "\u{1f}")
        let trackChanged = trackKey != lastEmittedTrackKey
        if artworkId != lastEmittedArtworkId || (trackChanged && !artworkId.isEmpty) {
            out["artwork_b64"] = artworkB64
            lastEmittedArtworkId = artworkId
        }
        lastEmittedTrackKey = trackKey
        return out
    }

    private func reset() {
        self.payload = nil
        self.lastRawArtwork = ""
        self.artworkId = ""
        self.artworkB64 = ""
        self.lastEmittedArtworkId = ""
        self.lastEmittedTrackKey = ""
    }

    private func syncArtwork() {
        let raw = (payload?["artworkData"] as? String) ?? ""
        if raw == lastRawArtwork { return }
        lastRawArtwork = raw
        if raw.isEmpty {
            artworkId = ""
            artworkB64 = ""
            return
        }
        if let decoded = Data(base64Encoded: raw, options: [.ignoreUnknownCharacters]),
           let compressed = compressArtwork(decoded) {
            artworkId = compressed.id
            artworkB64 = compressed.b64
        } else {
            artworkId = ""
            artworkB64 = ""
        }
    }

    func currentRow(at now: Date = Date()) -> JSON? {
        guard let payload else { return nil }
        func text(_ key: String) -> String { payload[key] as? String ?? "" }
        let title = text("title"), artist = text("artist"), album = text("album")
        let playing = payload["playing"] as? Bool ?? false
        let duration = number(payload["durationMicros"])
        let elapsed = number(payload["elapsedTimeMicros"])
        let rate = number(payload["playbackRate"])
        let bundle = text("parentApplicationBundleIdentifier").isEmpty
            ? text("bundleIdentifier") : text("parentApplicationBundleIdentifier")
        let dur = max(duration / 1_000_000, 0)
        // MediaRemote reports a position pair: the elapsed time and the moment when it was true, so the
        // live position is that value extrapolated at the playback rate until the next update. 网易云
        // keeps elapsedTime at 0 while it plays and only stamps the moment playback started (it sends a
        // real position when paused or seeked), so the extrapolation has to span the whole track. A
        // 60-second ceiling snapped the bar back to zero about a minute into every song.
        var pos = elapsed / 1_000_000
        if playing, let stamp = payload["timestampEpochMicros"].flatMap(number(_:)), stamp > 0 {
            let delta = now.timeIntervalSince1970 - stamp / 1_000_000
            if delta > 0 { pos += delta * (rate > 0 ? rate : 1) }
        }
        pos = max(pos, 0)
        if dur > 0 { pos = min(pos, dur) }
        return ["status": "ok", "has_media": !title.isEmpty || !artist.isEmpty,
                "title": title, "artist": artist, "album": album, "playing": playing,
                "pos": pos, "dur": dur, "app": appName(bundle), "source": bundle,
                "artwork_id": artworkId]
    }

    private func number(_ value: Any?) -> Double {
        guard let value = value as? NSNumber else { return 0 }
        return value.doubleValue
    }

    private func appName(_ bundle: String) -> String {
        guard !bundle.isEmpty else { return "" }
        if let cached = names[bundle] { return cached }
        var name = bundle
        if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle),
           let info = Bundle(url: url)?.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String {
            name = info
        } else if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle),
                  let info = Bundle(url: url)?.object(forInfoDictionaryKey: "CFBundleName") as? String {
            name = info
        }
        names[bundle] = name
        return name
    }
}

func mediaEmptyRow(_ status: String) -> JSON {
    ["status": status, "has_media": false, "title": "", "artist": "", "album": "",
     "playing": false, "pos": 0.0, "dur": 0.0, "app": "", "source": "", "artwork_id": ""]
}

func mediaOnceSnapshot(_ systemDirectory: String?) -> JSON {
    if let adapter = SystemMediaAdapter.resolve(systemDirectory), adapter.isEntitled(),
       let payload = adapter.snapshot() {
        if payload.isEmpty { return mediaEmptyRow("not_running") }
        return SystemMediaReader().row(payload)
    }
    return mediaSnapshot()
}

func mediaWatch(_ interval: Double, _ systemDirectory: String?) throws {
    let adapter = SystemMediaAdapter.resolve(systemDirectory)
    var nextProbe = Date()
    while !shouldStop() {
        if let adapter, Date() >= nextProbe {
            let started = Date()
            if adapter.isEntitled() {
                try streamSystemMedia(adapter, interval: interval)
                // A stream that ran for a while ended because mediaremoted restarted or the session went
                // away; reconnect right away instead of leaving the Apple Events fallback in place for a
                // whole minute. A stream that dies at once is a real failure, so keep backing off.
                nextProbe = Date().addingTimeInterval(Date().timeIntervalSince(started) > 30 ? 1 : 60)
                continue
            }
            nextProbe = Date().addingTimeInterval(60)
        }
        let waitSeconds = appleEventsNeedsFastArtworkRetry() ? min(max(interval, 0.1), 0.25) : max(interval, 0.1)
        if shouldStop(Int32(waitSeconds * 1000)) { return }
        try jsonLine(mediaSnapshot())
    }
}

// Streams adapter updates; returns when the helper stops or the adapter exits on its own.
func streamSystemMedia(_ adapter: SystemMediaAdapter, interval: Double) throws {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: perlExecutable)
    // Diff mode omits unchanged artworkData on play/pause/seek updates while still delivering artwork on track changes.
    process.arguments = [adapter.script, adapter.framework, "stream", "--micros"]
    let output = Pipe()
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    do {
        try process.run()
    } catch {
        return
    }
    defer { if process.isRunning { process.terminate() } }

    let reader = SystemMediaReader()
    // The adapter only reports changes, so seed the reader with the current session right away;
    // otherwise the screen would stay empty until the next track change.
    if let seed = adapter.snapshot() {
        try jsonLine(seed.isEmpty ? mediaEmptyRow("not_running") : reader.row(seed))
    }
    var buffer = Data()
    var nextRefresh = Date().addingTimeInterval(max(interval, 0.1))
    while true {
        if shouldStop(20) { return }
        let handle = output.fileHandleForReading
        var descriptor = pollfd(fd: handle.fileDescriptor, events: Int16(POLLIN), revents: 0)
        if poll(&descriptor, 1, 0) > 0 {
            let chunk = handle.availableData
            if chunk.isEmpty { return }
            buffer.append(chunk)
            while let end = buffer.firstIndex(of: 10) {
                let line = Data(buffer[buffer.startIndex..<end])
                buffer.removeSubrange(buffer.startIndex...end)
                try emit(line, reader)
            }
        } else if !process.isRunning {
            return
        }
        if Date() >= nextRefresh {
            if let row = reader.currentRow() { try jsonLine(row) }
            nextRefresh = Date().addingTimeInterval(max(interval, 0.1))
        }
    }
}

private func emit(_ line: Data, _ reader: SystemMediaReader) throws {
    guard let message = try? JSONSerialization.jsonObject(with: line) as? JSON,
          let payload = message["payload"] as? JSON else { return }
    let isDiff = message["diff"] as? Bool ?? false
    try jsonLine(reader.row(payload, diff: isDiff))
}
