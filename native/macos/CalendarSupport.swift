import Foundation
import EventKit

private func isCalendarAuthorized(_ status: EKAuthorizationStatus) -> Bool {
    if #available(macOS 14.0, *) {
        return status == .fullAccess
    }
    return status == .authorized
}

func calendarSnapshot(start: Double?, end: Double?) -> JSON {
    let auth = EKEventStore.authorizationStatus(for: .event)
    guard isCalendarAuthorized(auth) else {
        return ["status": "permission_required", "events": [] as [JSON]]
    }
    let now = Date().timeIntervalSince1970
    let startDate = Date(timeIntervalSince1970: start ?? (now - 35 * 86400))
    let endDate = Date(timeIntervalSince1970: end ?? (now + 65 * 86400))
    if endDate <= startDate {
        return ["status": "ok", "events": [] as [JSON]]
    }
    let store = EKEventStore()
    let predicate = store.predicateForEvents(withStart: startDate, end: endDate, calendars: nil)
    let rawEvents = store.events(matching: predicate)
    var rows: [JSON] = []
    rows.reserveCapacity(rawEvents.count)
    for event in rawEvents {
        if event.status == .canceled { continue }
        guard let evStart = event.startDate else { continue }
        let evEnd = event.endDate ?? evStart
        let startMs = Int64((evStart.timeIntervalSince1970 * 1000.0).rounded())
        let endMs = Int64((evEnd.timeIntervalSince1970 * 1000.0).rounded())
        rows.append([
            "start_ms": startMs,
            "end_ms": max(startMs, endMs),
            "title": event.title ?? "",
            "place": event.location ?? "",
            "all_day": event.isAllDay,
        ])
    }
    return ["status": "ok", "events": rows]
}
