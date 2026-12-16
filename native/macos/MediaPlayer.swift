import AppKit
import CryptoKit
import Foundation
import ImageIO
import UniformTypeIdentifiers

typealias JSON = [String: Any]
typealias AE = NSAppleEventDescriptor
func fourCC(_ string: String) -> UInt32 {
    string.utf8.reduce(0) { ($0 << 8) | UInt32($1) }
}

private let maxArtworkRawBytes = 4 * 1024 * 1024
private let maxArtworkDim = 480

// Downscale and JPEG-compress arbitrary cover art into a compact base64 payload + short hash ID.
func compressArtwork(_ raw: Data, maxSize: Int = maxArtworkDim) -> (id: String, b64: String)? {
    guard !raw.isEmpty, raw.count <= maxArtworkRawBytes else { return nil }
    guard let source = CGImageSourceCreateWithData(raw as CFData, nil) else { return nil }
    let thumbOpts: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceThumbnailMaxPixelSize: maxSize,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceShouldCacheImmediately: true,
    ]
    guard let cgImage = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbOpts as CFDictionary) else { return nil }
    let w = cgImage.width, h = cgImage.height
    guard w > 0, h > 0 else { return nil }
    // Composite onto pure black RGB so transparent PNGs encode cleanly as JPEG.
    guard let ctx = CGContext(
        data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
        space: CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
    ) else { return nil }
    ctx.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
    ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
    ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: w, height: h))
    guard let flat = ctx.makeImage() else { return nil }

    let out = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(out, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
    let encodeOpts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: 0.92]
    CGImageDestinationAddImage(dest, flat, encodeOpts as CFDictionary)
    guard CGImageDestinationFinalize(dest), out.length > 0 else { return nil }
    let jpeg = out as Data
    let digest = SHA256.hash(data: jpeg)
    let id = digest.prefix(6).map { String(format: "%02x", $0) }.joined()
    return (id: id, b64: jpeg.base64EncodedString())
}

// Both players publish these property codes in their scripting dictionaries. Target the PID,
// so a quit between enumeration and send cannot relaunch the app.
func propertySpec(_ key: String, of parent: AE = .null()) -> AE {
    let record = AE.record()
    record.setDescriptor(AE(typeCode: fourCC("prop")), forKeyword: fourCC("want"))
    record.setDescriptor(AE(enumCode: fourCC("prop")), forKeyword: fourCC("form"))
    record.setDescriptor(AE(typeCode: fourCC(key)), forKeyword: fourCC("seld"))
    record.setDescriptor(parent, forKeyword: fourCC("from"))
    return record.coerce(toDescriptorType: fourCC("obj "))!
}

private func indexSpec(_ kind: String, index: Int32, of parent: AE) -> AE {
    let record = AE.record()
    record.setDescriptor(AE(typeCode: fourCC(kind)), forKeyword: fourCC("want"))
    record.setDescriptor(AE(enumCode: fourCC("indx")), forKeyword: fourCC("form"))
    record.setDescriptor(AE(int32: index), forKeyword: fourCC("seld"))
    record.setDescriptor(parent, forKeyword: fourCC("from"))
    return record.coerce(toDescriptorType: fourCC("obj "))!
}

private struct AppleEventsArtworkCache {
    var trackKey: String = ""
    var artworkId: String = ""
    var emittedId: String = ""
    var attempts: Int = 0
}

private let appleEventsMaxArtworkAttempts = 8
private let appleEventsFastRetryAttempts = 4
private var appleEventsArtworkCache = AppleEventsArtworkCache()

func appleEventsNeedsFastArtworkRetry() -> Bool {
    !appleEventsArtworkCache.trackKey.isEmpty
        && appleEventsArtworkCache.artworkId.isEmpty
        && appleEventsArtworkCache.attempts > 0
        && appleEventsArtworkCache.attempts < appleEventsFastRetryAttempts
}

private func readAppleMusicArtwork(_ target: AE) -> Data? {
    let art1 = indexSpec("cArt", index: 1, of: propertySpec("pTrk"))
    for prop in ["pRaw", "pDTa"] {
        let event = AE(eventClass: fourCC("core"), eventID: fourCC("getd"), targetDescriptor: target,
                       returnID: -1, transactionID: 0)
        event.setParam(propertySpec(prop, of: art1), forKeyword: fourCC("----"))
        guard let reply = try? event.sendEvent(options: [.waitForReply, .neverInteract], timeout: 1) else { continue }
        let err = reply.paramDescriptor(forKeyword: fourCC("errn"))?.int32Value ?? 0
        guard err == 0, let direct = reply.paramDescriptor(forKeyword: fourCC("----")) else { continue }
        let data = direct.data
        if !data.isEmpty { return data }
    }
    return nil
}

func player(_ app: NSRunningApplication, spotify: Bool) throws -> JSON {
    let target = AE(processIdentifier: app.processIdentifier)
    func get(_ key: String, of parent: AE = .null()) throws -> AE {
        let event = AE(eventClass: fourCC("core"), eventID: fourCC("getd"), targetDescriptor: target,
                       returnID: -1, transactionID: 0)
        event.setParam(propertySpec(key, of: parent), forKeyword: fourCC("----"))
        let reply = try event.sendEvent(options: [.waitForReply, .neverInteract], timeout: 1)
        let error = reply.paramDescriptor(forKeyword: fourCC("errn"))?.int32Value ?? 0
        if error != 0 { throw NSError(domain: NSOSStatusErrorDomain, code: Int(error)) }
        return reply.paramDescriptor(forKeyword: fourCC("----")) ?? .null()
    }
    var data = try trackSnapshot(spotify: spotify, read: get)
    guard data["has_media"] as? Bool == true else {
        appleEventsArtworkCache = AppleEventsArtworkCache()
        return data
    }
    let key = [data["source"] as? String ?? "", data["title"] as? String ?? "",
               data["artist"] as? String ?? "", data["album"] as? String ?? ""].joined(separator: "\u{1f}")
    if key != appleEventsArtworkCache.trackKey {
        appleEventsArtworkCache = AppleEventsArtworkCache(trackKey: key)
    }
    if !spotify && appleEventsArtworkCache.artworkId.isEmpty && appleEventsArtworkCache.attempts < appleEventsMaxArtworkAttempts {
        appleEventsArtworkCache.attempts += 1
        if let raw = readAppleMusicArtwork(target), let compressed = compressArtwork(raw) {
            appleEventsArtworkCache.artworkId = compressed.id
            appleEventsArtworkCache.emittedId = compressed.id
            data["artwork_id"] = compressed.id
            data["artwork_b64"] = compressed.b64
            return data
        }
    }
    data["artwork_id"] = appleEventsArtworkCache.artworkId
    if appleEventsArtworkCache.artworkId.isEmpty && !appleEventsArtworkCache.emittedId.isEmpty {
        data["artwork_b64"] = ""
        appleEventsArtworkCache.emittedId = ""
    }
    return data
}

// The two dictionaries use the same property codes, but only Spotify reports duration in ms.
func trackSnapshot(spotify: Bool, read: (String, AE) throws -> AE) throws -> JSON {
    let state = try read("pPlS", .null()).enumCodeValue
    var data: JSON = ["status": "ok", "app": spotify ? "Spotify" : "Apple Music",
                      "source": spotify ? "com.spotify.client" : "com.apple.Music", "has_media": false]
    guard state != fourCC("kPSS") else { return data }
    let track = propertySpec("pTrk")
    let title = try read("pnam", track).stringValue ?? ""
    guard !title.isEmpty else { return data }
    data["title"] = title
    data["artist"] = try read("pArt", track).stringValue ?? ""
    data["album"] = try read("pAlb", track).stringValue ?? ""
    data["playing"] = state == fourCC("kPSP")
    data["pos"] = try read("pPos", .null()).doubleValue
    data["dur"] = try read("pDur", track).doubleValue / (spotify ? 1000 : 1)
    data["has_media"] = true
    return data
}

func mediaSnapshot() -> JSON {
    var paused: JSON?, idle: JSON?, failure: JSON?
    for id in ["com.apple.Music", "com.spotify.client"] {
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: id).first else { continue }
        do {
            let row = try player(app, spotify: id == "com.spotify.client")
            if row["playing"] as? Bool == true { return row }
            if row["has_media"] as? Bool == true { paused = row } else { idle = row }
        } catch let e as NSError {
            failure = ["status": e.code == -1743 ? "permission_denied" : "device_error",
                       "source": id, "message": e.localizedDescription]
        }
    }
    return paused ?? failure ?? idle ?? ["status": "not_running"]
}
