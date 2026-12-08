// Retra's calendar reader. macOS only lets a program read calendars if it
// carries a usage description, which Python's own app bundle lacks, so
// capture/calendar.py runs this instead.
//
//   retra-calendar access                 ask for access once; prints the state
//   retra-calendar status                 prints the state without asking
//   retra-calendar events <start> <end>   events overlapping [start, end) (Unix
//                                         seconds) as a JSON array
//   retra-calendar calendars              every event calendar and its account
//   retra-calendar add                    add an event from JSON on stdin
//                                         ({calendar, title, start, end, alarm_minutes,
//                                         notes}); prints {"id": ...}
//   retra-calendar move                   move one ({id, start, end} on stdin)
//   retra-calendar remove <id>            delete one
import EventKit
import Foundation

// macOS asks the "responsible" app for permission: the one that launched this
// (Python, a terminal, Claude). Re-launch once disclaiming that, so the
// permission belongs to this helper whoever runs it.
@_silgen_name("responsibility_spawnattrs_setdisclaim")
func responsibility_spawnattrs_setdisclaim(_ attr: UnsafeMutablePointer<posix_spawnattr_t?>, _ disclaim: Int32) -> Int32

func runDisclaimed() -> Never {
    var attr: posix_spawnattr_t?
    posix_spawnattr_init(&attr)
    _ = responsibility_spawnattrs_setdisclaim(&attr, 1)
    setenv("RETRA_CALENDAR_DISCLAIMED", "1", 1)
    let argv = CommandLine.arguments.map { strdup($0) } + [nil]
    var pid: pid_t = 0
    guard posix_spawn(&pid, CommandLine.arguments[0], nil, &attr, argv, environ) == 0 else {
        FileHandle.standardError.write("couldn't relaunch\n".data(using: .utf8)!)
        exit(70)
    }
    var status: Int32 = 0
    waitpid(pid, &status, 0)
    exit((status >> 8) & 0xff)
}

if ProcessInfo.processInfo.environment["RETRA_CALENDAR_DISCLAIMED"] == nil {
    runDisclaimed()
}

let store = EKEventStore()

func state() -> String {
    switch EKEventStore.authorizationStatus(for: .event) {
    case .fullAccess: return "granted"
    case .notDetermined: return "not_asked"
    default: return "denied"
    }
}

func requestAccess() -> String {
    guard state() == "not_asked" else { return state() }
    let done = DispatchSemaphore(value: 0)
    store.requestFullAccessToEvents { _, _ in done.signal() }
    _ = done.wait(timeout: .now() + 120)
    return state()
}

let statuses: [EKParticipantStatus: String] = [
    .unknown: "unknown", .pending: "pending", .accepted: "accepted", .declined: "declined",
    .tentative: "tentative", .delegated: "delegated", .completed: "completed", .inProcess: "in_process",
]

func person(_ p: EKParticipant) -> [String: Any] {
    let url = p.url.absoluteString
    let email: Any = url.lowercased().hasPrefix("mailto:") ? String(url.dropFirst(7)).lowercased() : NSNull()
    return ["name": p.name ?? NSNull(), "email": email,
            "status": statuses[p.participantStatus] ?? "unknown", "me": p.isCurrentUser]
}

func events(_ start: Double, _ end: Double) -> [[String: Any]] {
    let pred = store.predicateForEvents(withStart: Date(timeIntervalSince1970: start),
                                        end: Date(timeIntervalSince1970: end), calendars: nil)
    return store.events(matching: pred).map { ev in
        [
            "id": ev.calendarItemIdentifier,
            "calendar": ev.calendar?.title ?? NSNull(),
            "title": ev.title ?? NSNull(),
            "start": ev.startDate.timeIntervalSince1970,
            "end": ev.endDate.timeIntervalSince1970,
            "all_day": ev.isAllDay,
            "location": ev.location ?? NSNull(),
            "url": ev.url?.absoluteString ?? NSNull(),
            "notes": ev.notes ?? NSNull(),
            "organizer": ev.organizer.map(person) ?? NSNull(),
            "attendees": (ev.attendees ?? []).map(person),
        ]
    }
}

func fail(_ message: String, _ code: Int32 = 1) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(code)
}

func stdinJSON() -> [String: Any] {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { fail("bad JSON on stdin", 64) }
    return obj
}

func addEvent(_ req: [String: Any]) -> [String: Any] {
    guard let name = req["calendar"] as? String,
          let cal = store.calendars(for: .event).first(where: { $0.title == name }) else {
        fail("no calendar named \(req["calendar"] ?? "")", 3)
    }
    guard cal.allowsContentModifications else { fail("calendar \(name) is read-only", 3) }
    let ev = EKEvent(eventStore: store)
    ev.calendar = cal
    ev.title = req["title"] as? String ?? "Todo"
    ev.startDate = Date(timeIntervalSince1970: req["start"] as? Double ?? 0)
    ev.endDate = Date(timeIntervalSince1970: req["end"] as? Double ?? 0)
    ev.notes = req["notes"] as? String
    if let mins = req["alarm_minutes"] as? Double, mins >= 0 {
        ev.addAlarm(EKAlarm(relativeOffset: -mins * 60))
    }
    do { try store.save(ev, span: .thisEvent, commit: true) } catch { fail("couldn't save: \(error.localizedDescription)") }
    return ["id": ev.calendarItemIdentifier]
}

func found(_ id: String) -> EKEvent {
    guard let ev = store.calendarItem(withIdentifier: id) as? EKEvent else { fail("no event \(id)", 4) }
    return ev
}

func emit(_ value: Any) {
    let data = try! JSONSerialization.data(withJSONObject: value)
    FileHandle.standardOutput.write(data)
    print()
}

let args = CommandLine.arguments
switch args.count > 1 ? args[1] : "" {
case "access": print(requestAccess())
case "status": print(state())
case "calendars":
    guard state() == "granted" else { FileHandle.standardError.write("no calendar access\n".data(using: .utf8)!); exit(2) }
    emit(store.calendars(for: .event).map { c -> [String: Any] in ["title": c.title, "account": c.source?.title ?? "unknown"] })
case "events" where args.count == 4:
    guard state() == "granted" else { FileHandle.standardError.write("no calendar access\n".data(using: .utf8)!); exit(2) }
    emit(events(Double(args[2]) ?? 0, Double(args[3]) ?? 0))
case "add", "move", "remove":
    guard state() == "granted" else { fail("no calendar access", 2) }
    switch args[1] {
    case "add": emit(addEvent(stdinJSON()))
    case "move":
        let req = stdinJSON()
        let ev = found(req["id"] as? String ?? "")
        ev.startDate = Date(timeIntervalSince1970: req["start"] as? Double ?? 0)
        ev.endDate = Date(timeIntervalSince1970: req["end"] as? Double ?? 0)
        do { try store.save(ev, span: .thisEvent, commit: true) } catch { fail("couldn't save: \(error.localizedDescription)") }
        emit(["id": ev.calendarItemIdentifier])
    default:
        guard args.count == 3 else { fail("usage: retra-calendar remove <id>", 64) }
        do { try store.remove(found(args[2]), span: .thisEvent, commit: true) } catch {
            fail("couldn't remove: \(error.localizedDescription)")
        }
        emit(["removed": args[2]])
    }
default:
    fail("usage: retra-calendar access | status | calendars | events <start> <end> | add | move | remove <id>", 64)
}
