import BackgroundTasks
import Foundation
import IvritTurbo
import Network
import UIKit
import UserNotifications

/// Recordings the phone transcribes itself with the Turbo model, into My files, as
/// Android's LocalTranscribeWorker does: a file handed over by the page
/// (transcribeStaged) or shared into the app (transcribeShared), one at a time,
/// reported as "localTranscription" events, the transcript saved through the app
/// server (/appdata/local). On iOS 26 each goes on after the app leaves the screen
/// (a continued processing task, with iOS's own progress), on the CPU there.
final class TurboJob {
    let key: String
    let name: String
    let folder: String
    let saveAudio: Bool
    let origin: String
    let file: URL
    let type: String
    /// A shared file's id: let go once its transcript is saved.
    let shareId: String?
    /// The file is the app's copy (staged), removed when done.
    let owned: Bool

    fileprivate var event: [String: Any] = [:]
    fileprivate var run: TurboRun?
    fileprivate var cancelled = false
    fileprivate var finished = false
    fileprivate var succeeded = false
    fileprivate var task: AnyObject?  // BGContinuedProcessingTask
    fileprivate var throttle: Throttle!

    init(key: String, name: String, folder: String, saveAudio: Bool, origin: String, file: URL, type: String,
         shareId: String?, owned: Bool) {
        self.key = key
        self.name = name
        self.folder = folder
        self.saveAudio = saveAudio
        self.origin = origin
        self.file = file
        self.type = type
        self.shareId = shareId
        self.owned = owned
    }
}

enum TurboJobs {
    private static let lock = NSLock()
    private static var jobs: [TurboJob] = []
    private static var working = false

    /// Where handed-over files wait (Application Support: not purged as temporary
    /// files may be).
    static var dir: URL {
        let url = Turbo.dir.appendingPathComponent("jobs", isDirectory: true)
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    /// The recordings still on their way, as their last events.
    static func items() -> [[String: Any]] {
        lock.lock()
        defer { lock.unlock() }
        return jobs.filter { !$0.finished }.map { $0.event }
    }

    /// Queues one; from the page, on the main thread (a person's action: iOS lets a
    /// continued task start only then).
    static func add(_ job: TurboJob) {
        job.throttle = Throttle { data in IvritNativePlugin.emit("localTranscription", data) }
        lock.lock()
        jobs.append(job)
        lock.unlock()
        tell(job, "queued", 0, force: true)
        if #available(iOS 26.0, *) { continueInBackground(job) }
        startWorking()
    }

    private static func startWorking() {
        lock.lock()
        let start = !working
        working = true
        lock.unlock()
        guard start else { return }
        let thread = Thread { work() }
        thread.stackSize = 16 << 20
        thread.qualityOfService = .userInitiated
        thread.start()
    }

    private static func work() {
        while true {
            lock.lock()
            guard let job = jobs.first(where: { !$0.finished }) else {
                working = false
                jobs.removeAll { $0.finished }
                lock.unlock()
                return
            }
            lock.unlock()
            Turbo.turn.wait()
            let grace = beginGrace(job)
            do {
                let resultsId = try transcribe(job)
                finish(job, ["phase": "done", "fraction": 1, "resultsId": resultsId], succeeded: true)
            } catch {
                let why: String
                switch error {
                case TurboError.stopped: why = job.cancelled ? "cancelled" : "stopped"
                case let failure as SaveError: why = failure.key
                default: why = String(String(describing: error).prefix(200))
                }
                finish(job, ["phase": "failed", "fraction": 0, "error": why], succeeded: false)
            }
            Turbo.turn.signal()
            endGrace(grace)
        }
    }

    private static func transcribe(_ job: TurboJob) throws -> String {
        let model = try TurboFile.turbo()
        // The model's first download waits for Wi-Fi (Android's "wifi"), the speaker
        // model's with it.
        let files = [model, TurboFile.speakers].filter { !$0.ready }
        if !files.isEmpty {
            while !Wifi.unmetered {
                tell(job, "wifi", 0)
                if job.cancelled { throw TurboError.stopped }
                Thread.sleep(forTimeInterval: 5)
            }
            for file in files {
                try file.fetch { tell(job, "downloading", $0) }
            }
        }
        if job.cancelled { throw TurboError.stopped }
        var options = TurboRun.Options()
        options.gpu = Store.turboProcessor != "cpu"
        options.beams = Store.turboDecoding == "fast" ? 1 : Turbo.beams
        let run = TurboRun(options: options) { phase, fraction, left in
            tell(job, phase == "prints" ? "speakers" : phase, fraction, left: left)
        }
        lock.lock()
        job.run = run
        let cancelled = job.cancelled
        lock.unlock()
        if cancelled { throw TurboError.stopped }
        let json = try run.transcribe(job.file, model: model.path, speakers: TurboFile.speakers.path)
        NSLog("Turbo: %@ on the GPU %d pieces, the CPU %d, moved %d times", job.key, run.gpuPieces, run.cpuPieces, run.moves)
        tell(job, "saving", 0, force: true)
        return try save(job, json: json, duration: TurboSound.duration(job.file))
    }

    private static func finish(_ job: TurboJob, _ data: [String: Any], succeeded: Bool) {
        lock.lock()
        job.finished = true
        job.succeeded = succeeded
        job.run = nil
        let task = job.task
        job.task = nil
        lock.unlock()
        tell(job, data["phase"] as? String ?? "failed", data["fraction"] as? Double ?? 0, extra: data, force: true)
        if job.owned { try? FileManager.default.removeItem(at: job.file) }
        if succeeded, let shareId = job.shareId { Shares.discard(shareId) }
        if #available(iOS 26.0, *), let task = task as? BGContinuedProcessingTask {
            task.progress.completedUnitCount = task.progress.totalUnitCount
            task.setTaskCompleted(success: succeeded)
        }
        if !Turbo.onScreen { notify(job, succeeded: succeeded) }
    }

    /// The event, and iOS's progress for the task (the whole job's share, by phase).
    private static func tell(_ job: TurboJob, _ phase: String, _ fraction: Double, left: Double? = nil,
                             extra: [String: Any] = [:], force: Bool = false) {
        var data: [String: Any] = ["key": job.key, "name": job.name, "folder": job.folder, "phase": phase, "fraction": fraction]
        if let left { data["secondsLeft"] = String(Int(left.rounded())) }
        data.merge(extra) { _, new in new }
        lock.lock()
        job.event = data
        let task = job.task
        lock.unlock()
        job.throttle.send(data, force: force)
        if #available(iOS 26.0, *), let task = task as? BGContinuedProcessingTask {
            let spans: [String: (Double, Double)] = [
                "downloading": (0, 0.1), "preparing": (0.1, 0.15), "transcribing": (0.15, 0.95),
                "speakers": (0.95, 0.98), "saving": (0.98, 1),
            ]
            if let (from, to) = spans[phase] {
                task.progress.completedUnitCount = Int64((from + (to - from) * min(1, max(0, fraction))) * 1000)
            }
            task.updateTitle(job.name, subtitle: words(phase, fraction))
        }
    }

    /// Stops one for good (iOS took its time back, or the person stopped it there).
    private static func cancel(_ job: TurboJob) {
        lock.lock()
        job.cancelled = true
        let run = job.run
        lock.unlock()
        run?.stop()
    }

    // MARK: going on behind the screen

    @available(iOS 26.0, *)
    private static func continueInBackground(_ job: TurboJob) {
        let id = "ai.ivrit.turbo." + job.key.filter { $0.isLetter || $0.isNumber }
        let registered = BGTaskScheduler.shared.register(forTaskWithIdentifier: id, using: nil) { task in
            guard let task = task as? BGContinuedProcessingTask else {
                task.setTaskCompleted(success: false)
                return
            }
            task.progress.totalUnitCount = 1000
            task.expirationHandler = { cancel(job) }
            lock.lock()
            let done = job.finished
            let succeeded = job.succeeded
            if !done { job.task = task }
            lock.unlock()
            if done {
                task.progress.completedUnitCount = 1000
                task.setTaskCompleted(success: succeeded)
            }
        }
        guard registered else { return NSLog("Turbo: could not register %@", id) }
        let request = BGContinuedProcessingTaskRequest(identifier: id, title: job.name, subtitle: words("queued", 0))
        request.strategy = .queue
        do {
            try BGTaskScheduler.shared.submit(request)
        } catch {
            NSLog("Turbo: no continued task for %@: %@", job.key, String(describing: error))
        }
    }

    /// Before iOS 26: the half minute iOS gives an app leaving the screen (the save,
    /// at least, if it was close to done).
    private static func beginGrace(_ job: TurboJob) -> UIBackgroundTaskIdentifier {
        var id = UIBackgroundTaskIdentifier.invalid
        DispatchQueue.main.sync {
            id = UIApplication.shared.beginBackgroundTask(withName: "turbo") {
                UIApplication.shared.endBackgroundTask(id)
                id = .invalid
            }
        }
        return id
    }

    private static func endGrace(_ id: UIBackgroundTaskIdentifier) {
        guard id != .invalid else { return }
        DispatchQueue.main.async { UIApplication.shared.endBackgroundTask(id) }
    }

    /// What iOS shows under the recording's name.
    private static func words(_ phase: String, _ fraction: Double) -> String {
        let percent = Int((fraction * 100).rounded())
        let he = Store.locale == "he" || Store.locale == "yi"
        switch phase {
        case "queued": return he ? "ממתין לתמלול בטלפון" : "Waiting to transcribe on the phone"
        case "wifi": return he ? "ממתין ל-Wi-Fi להורדת המודל" : "Waiting for Wi-Fi to download the model"
        case "downloading": return he ? "מוריד את המודל (\(percent)%)" : "Downloading the model (\(percent)%)"
        case "preparing": return he ? "קורא את ההקלטה" : "Reading the recording"
        case "transcribing": return he ? "מתמלל בטלפון (\(percent)%)" : "Transcribing on the phone (\(percent)%)"
        case "speakers": return he ? "מזהה דוברים" : "Telling the speakers apart"
        case "saving": return he ? "שומר בקבצים שלי" : "Saving to My files"
        default: return ""
        }
    }

    private static func notify(_ job: TurboJob, succeeded: Bool) {
        let he = Store.locale == "he" || Store.locale == "yi"
        let content = UNMutableNotificationContent()
        content.title = job.name
        content.body = succeeded ? (he ? "התמלול מוכן בקבצים שלי" : "The transcript is in My files")
            : (he ? "התמלול בטלפון לא הצליח" : "Transcribing on the phone did not work")
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: "turbo-" + job.key, content: content, trigger: nil))
    }

    // MARK: saving

    struct SaveError: Error {
        let key: String  // the page's word for it ("signin", "errorDriveStorageFull", …)
    }

    /// The transcript (gzip'd JSON) and, if asked, the recording itself, to My files:
    /// POST /appdata/local with the app's session; the results' id.
    private static func save(_ job: TurboJob, json: String, duration: Double) throws -> String {
        let token = Store.appToken
        guard !token.isEmpty else { throw SaveError(key: "signin") }
        var length = 0
        let utf8 = Array(json.utf8)
        guard let packed = utf8.withUnsafeBufferPointer({ buffer in
            buffer.baseAddress!.withMemoryRebound(to: CChar.self, capacity: buffer.count) { rc_gzip($0, buffer.count, &length) }
        }) else { throw TurboError.failed("out of memory") }
        let results = Data(bytes: packed, count: length)
        free(packed)
        let meta: [String: Any] = [
            "filename": job.name, "language": "he", "duration_seconds": duration, "folder": job.folder,
            "origin": job.origin, "engine": Turbo.engine,
        ]
        let audio = job.saveAudio && (job.type.hasPrefix("audio/") || job.type.isEmpty) ? job.file : nil
        do {
            return try post(meta: meta, results: results, audio: audio)
        } catch let failure as SaveError where failure.key == "errorDriveStorageFull" && audio != nil {
            return try post(meta: meta, results: results, audio: nil)  // the transcript alone fits
        }
    }

    private static func post(meta: [String: Any], results: Data, audio: URL?) throws -> String {
        let boundary = "ivrit-" + UUID().uuidString
        let body = FileManager.default.temporaryDirectory.appendingPathComponent(boundary)
        FileManager.default.createFile(atPath: body.path, contents: nil)
        defer { try? FileManager.default.removeItem(at: body) }
        let out = try FileHandle(forWritingTo: body)
        func part(_ name: String, filename: String?, type: String, _ data: Data) throws {
            var head = "--\(boundary)\r\nContent-Disposition: form-data; name=\"\(name)\""
            if let filename { head += "; filename=\"\(filename)\"" }
            head += "\r\nContent-Type: \(type)\r\n\r\n"
            try out.write(contentsOf: Data(head.utf8))
            try out.write(contentsOf: data)
            try out.write(contentsOf: Data("\r\n".utf8))
        }
        try part("meta", filename: nil, type: "application/json", JSONSerialization.data(withJSONObject: meta))
        try part("results", filename: "results.json.gz", type: "application/gzip", results)
        if let audio {
            let ext = audio.pathExtension.isEmpty ? "m4a" : audio.pathExtension
            let head = "--\(boundary)\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"audio.\(ext)\"\r\n"
                + "Content-Type: application/octet-stream\r\n\r\n"
            try out.write(contentsOf: Data(head.utf8))
            let input = try FileHandle(forReadingFrom: audio)
            while let chunk = try input.read(upToCount: 4 << 20), !chunk.isEmpty { try out.write(contentsOf: chunk) }
            try? input.close()
            try out.write(contentsOf: Data("\r\n".utf8))
        }
        try out.write(contentsOf: Data("--\(boundary)--\r\n".utf8))
        try out.close()

        var request = URLRequest(url: URL(string: Store.site + "/appdata/local")!)
        request.httpMethod = "POST"
        request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        request.setValue("Bearer " + Store.appToken, forHTTPHeaderField: "Authorization")
        request.setValue(Store.site, forHTTPHeaderField: "Origin")
        request.timeoutInterval = 600
        var answer: (Data?, URLResponse?, Error?) = (nil, nil, nil)
        let done = DispatchSemaphore(value: 0)
        URLSession.shared.uploadTask(with: request, fromFile: body) { data, response, error in
            answer = (data, response, error)
            done.signal()
        }.resume()
        done.wait()
        if let error = answer.2 { throw error }
        let status = (answer.1 as? HTTPURLResponse)?.statusCode ?? 0
        let reply = answer.0.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
        switch status {
        case 200:
            guard let id = reply["results_id"] as? String else { throw SaveError(key: "errorLocalSaveFailed") }
            return id
        case 401: throw SaveError(key: "signin")
        case 507: throw SaveError(key: "errorDriveStorageFull")
        default: throw SaveError(key: reply["i18n_key"] as? String ?? "errorLocalSaveFailed")
        }
    }
}

/// Whether the phone is on a network that costs nothing to download on (Wi-Fi).
enum Wifi {
    private static let monitor: NWPathMonitor = {
        let monitor = NWPathMonitor()
        monitor.start(queue: DispatchQueue(label: "ai.ivrit.network"))
        return monitor
    }()

    static func start() {
        _ = monitor
    }

    static var unmetered: Bool {
        let path = monitor.currentPath
        return path.status == .satisfied && !path.isExpensive && !path.isConstrained
    }
}
