import AVFoundation
import CryptoKit
import Foundation
import IvritTurbo
import Metal
import UIKit

/// ivrit.ai's Turbo model on the iPhone, as on Android (Turbo, LocalTranscribeWorker):
/// whisper.cpp with the app's patches on Metal, and the transcript as the server
/// makes it (faster-whisper's loop, stable-ts, the speakers: shell/native, whose
/// recording.h this calls). The models are downloaded once into Application Support;
/// a recording is decoded to 16 kHz mono and goes through ten minutes at a time, on
/// the GPU (Metal) while the app is on the screen and on the CPU behind it (iOS gives
/// an iPhone's app no GPU in the background).
enum Turbo {
    static var site: String { Store.site }
    /// q8_0 on iPhones with 6 GB or more, q4_0 on the rest (as Android below 8 GB).
    static let variant = ProcessInfo.processInfo.physicalMemory >= 5_500_000_000 ? "q8_0" : "q4_0"
    static var engine: String { "whisper-turbo-he-\(variant)" }
    static let beams = 5  // Turbo.GPU_BEAMS: the server's beam size, on the GPU
    static let cpuBeams = 1  // greedy on the CPU, as on Android
    static let rate = Double(RC_RATE)

    /// Every iPhone with a Metal GPU: every one the app runs on (iOS 16).
    static let supported = MTLCreateSystemDefaultDevice() != nil

    /// Whether the app is on the screen, where iOS lets it use the GPU (kept by
    /// watchApp, from the app's own notices).
    private static let screenLock = NSLock()
    private static var _onScreen = true
    static var onScreen: Bool {
        screenLock.lock()
        defer { screenLock.unlock() }
        return _onScreen
    }

    private static var watching = false

    /// From the main thread, once: follows the app on and off the screen, and moves
    /// runs under way to the CPU as it leaves.
    static func watchApp() {
        guard !watching else { return }
        watching = true
        set(UIApplication.shared.applicationState != .background)
        let center = NotificationCenter.default
        center.addObserver(forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: nil) { _ in
            set(false)
            TurboRun.offScreen()
        }
        center.addObserver(forName: UIApplication.willEnterForegroundNotification, object: nil, queue: nil) { _ in set(true) }
    }

    private static func set(_ on: Bool) {
        screenLock.lock()
        _onScreen = on
        screenLock.unlock()
    }

    static var dir: URL {
        let url = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("turbo", isDirectory: true)
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        var excluded = url
        try? excluded.setResourceValues(values)
        return url
    }

    /// One run at a time (Android's TURN): the models take most of the memory.
    static let turn = DispatchSemaphore(value: 1)

    /// The CPU's share: the performance cores and the efficiency cores, at most 6
    /// (ggml's threads wait spinning, so never more than the phone has).
    static var threads: Int {
        var p: Int32 = 0, e: Int32 = 0
        var size = MemoryLayout<Int32>.size
        sysctlbyname("hw.perflevel0.physicalcpu", &p, &size, nil, 0)
        size = MemoryLayout<Int32>.size
        sysctlbyname("hw.perflevel1.physicalcpu", &e, &size, nil, 0)
        let cores = Int(p + e) > 0 ? Int(p + e) : ProcessInfo.processInfo.activeProcessorCount
        return max(1, min(6, cores))
    }

    static var performanceCores: Int {
        var p: Int32 = 0
        var size = MemoryLayout<Int32>.size
        sysctlbyname("hw.perflevel0.physicalcpu", &p, &size, nil, 0)
        return p > 0 ? Int(p) : 2
    }

    /// The phone's model number ("iPhone15,4").
    static var machine: String {
        var info = utsname()
        uname(&info)
        return withUnsafeBytes(of: &info.machine) { raw in String(decoding: raw.prefix(while: { $0 != 0 }), as: UTF8.self) }
    }

    static var appVersion: String {
        let info = Bundle.main.infoDictionary ?? [:]
        return "\(info["CFBundleShortVersionString"] as? String ?? "?") (\(info["CFBundleVersion"] as? String ?? "?"))"
    }
}

enum TurboError: LocalizedError {
    case download(String)
    case noAudio
    case load(String)
    case failed(String)
    case stopped

    var errorDescription: String? {
        switch self {
        case .download(let why): return "download: \(why)"
        case .noAudio: return "no sound in the file"
        case .load(let why): return "load: \(why)"
        case .failed(let why): return why
        case .stopped: return "stopped"
        }
    }
}

// MARK: the models

/// A file the app downloads once: where from, how long, its SHA-256.
struct TurboFile {
    let name: String
    let url: URL
    let bytes: Int64
    let sha256: String

    var path: URL { Turbo.dir.appendingPathComponent(name + ".bin") }
    var manifest: URL { Turbo.dir.appendingPathComponent(name + ".json") }

    /// Ready: the file there, as long as its manifest says (written after the hash matched).
    var ready: Bool {
        guard let data = try? Data(contentsOf: manifest),
              let kept = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (kept["bytes"] as? NSNumber)?.int64Value == bytes, kept["sha256"] as? String == sha256 else { return false }
        let size = (try? FileManager.default.attributesOfItem(atPath: path.path)[.size] as? NSNumber)?.int64Value
        return size == bytes
    }

    static let speakers = TurboFile(
        name: "speakers-ecapa-q8_0",
        url: URL(string: "https://huggingface.co/ivrit-ai/spkrec-ecapa-voxceleb-ggml/resolve/777b3401752d2a87d34fe9a9ec7b9ec5bd4537f2/ecapa-q8_0.bin")!,
        bytes: 22_626_164,
        sha256: "b47ac6e9bf9a21da113e6a45c7a818b770ae886867e0001960d3b91c643aa64b")

    static let benchmark = TurboFile(
        name: "benchmark-he",
        url: URL(string: "https://huggingface.co/datasets/ivrit-ai/turbo-benchmark/resolve/bff424b6022e859d5e67bb9009268b3611fdcaa5/benchmark-he.flac")!,
        bytes: 5_503_554,
        sha256: "701f69e97ef87fd245a9b9309bcddbfa2eed9aeb55d083600095ac533fb1ffc7")

    /// The Turbo model, as the site describes it (/models/turbo/ggml-turbo-<variant>.json:
    /// {bytes, sha256}, built by the server from ivrit.ai's model).
    static func turbo() throws -> TurboFile {
        let name = "ggml-turbo-\(Turbo.variant)"
        let kept = Turbo.dir.appendingPathComponent(name + ".json")
        var described: [String: Any]?
        if let data = try? Data(contentsOf: kept) { described = try? JSONSerialization.jsonObject(with: data) as? [String: Any] }
        if described == nil {
            let url = URL(string: "\(Turbo.site)/models/turbo/\(name).json")!
            let (data, response) = try blockingGet(url)
            guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw TurboError.download("the model is not ready on the site") }
            described = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        }
        guard let bytes = (described?["bytes"] as? NSNumber)?.int64Value, let sha = described?["sha256"] as? String else {
            throw TurboError.download("the model's description")
        }
        return TurboFile(name: name, url: URL(string: "\(Turbo.site)/models/turbo/\(name).bin")!, bytes: bytes, sha256: sha)
    }

    /// Downloads it unless ready: into .part, resumed where it stopped, checked, then
    /// its manifest written. progress: the share done.
    func fetch(_ progress: @escaping (Double) -> Void) throws {
        if ready { return }
        let part = Turbo.dir.appendingPathComponent(name + ".part")
        var have = (try? FileManager.default.attributesOfItem(atPath: part.path)[.size] as? NSNumber)?.int64Value ?? 0
        if have > bytes { try? FileManager.default.removeItem(at: part); have = 0 }
        if have < bytes {
            let free = (try? Turbo.dir.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]))?
                .volumeAvailableCapacityForImportantUsage ?? Int64.max
            guard free > bytes - have + 100_000_000 else { throw TurboError.download("no room") }
            if have == 0 { FileManager.default.createFile(atPath: part.path, contents: nil) }
            try Download(url: url, file: part, from: have, total: bytes, progress: progress).run()
        }
        guard try fileSha256(part) == sha256 else {
            try? FileManager.default.removeItem(at: part)
            throw TurboError.download("the file did not check")
        }
        try? FileManager.default.removeItem(at: path)
        try FileManager.default.moveItem(at: part, to: path)
        let manifest = try JSONSerialization.data(withJSONObject: ["bytes": bytes, "sha256": sha256, "source": url.absoluteString])
        try manifest.write(to: self.manifest)
    }
}

private func blockingGet(_ url: URL) throws -> (Data, URLResponse) {
    var result: Result<(Data, URLResponse), Error> = .failure(TurboError.download("no answer"))
    let done = DispatchSemaphore(value: 0)
    URLSession.shared.dataTask(with: url) { data, response, error in
        if let data, let response { result = .success((data, response)) } else if let error { result = .failure(error) }
        done.signal()
    }.resume()
    done.wait()
    return try result.get()
}

private func fileSha256(_ url: URL) throws -> String {
    let handle = try FileHandle(forReadingFrom: url)
    defer { try? handle.close() }
    var hash = SHA256()
    while let chunk = try handle.read(upToCount: 8 << 20), !chunk.isEmpty { hash.update(data: chunk) }
    return hash.finalize().map { String(format: "%02x", $0) }.joined()
}

/// One file's download, appended to `file` from byte `from` (Range), synchronously.
private final class Download: NSObject, URLSessionDataDelegate {
    let url: URL, file: URL, total: Int64, progress: (Double) -> Void
    var have: Int64
    var handle: FileHandle?
    var failure: Error?
    var lastTold = Date.distantPast
    let done = DispatchSemaphore(value: 0)

    init(url: URL, file: URL, from: Int64, total: Int64, progress: @escaping (Double) -> Void) {
        self.url = url
        self.file = file
        self.have = from
        self.total = total
        self.progress = progress
    }

    func run() throws {
        var request = URLRequest(url: url)
        if have > 0 { request.setValue("bytes=\(have)-", forHTTPHeaderField: "Range") }
        let session = URLSession(configuration: .default, delegate: self, delegateQueue: nil)
        session.dataTask(with: request).resume()
        done.wait()
        session.finishTasksAndInvalidate()
        try? handle?.close()
        if let failure { throw failure }
        guard have == total else { throw TurboError.download("cut short") }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        do {
            guard status == 200 || status == 206 else { throw TurboError.download("HTTP \(status)") }
            let handle = try FileHandle(forWritingTo: file)
            if status == 200 {  // the whole file again: from the start
                try handle.truncate(atOffset: 0)
                have = 0
            }
            try handle.seekToEnd()
            self.handle = handle
            completionHandler(.allow)
        } catch {
            failure = error
            completionHandler(.cancel)
        }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        do {
            try handle?.write(contentsOf: data)
            have += Int64(data.count)
            if Date().timeIntervalSince(lastTold) > 0.5 {
                lastTold = Date()
                progress(total > 0 ? Double(have) / Double(total) : 0)
            }
        } catch {
            failure = error
            dataTask.cancel()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error, failure == nil { failure = error }
        done.signal()
    }
}

// MARK: the sound

/// A recording's sound as 16 kHz mono floats, handed over in blocks as it is
/// decoded (AVFoundation resamples and mixes the channels down). Video files give
/// their sound.
enum TurboSound {
    static func duration(_ url: URL) -> Double {
        let seconds = CMTimeGetSeconds(AVURLAsset(url: url).duration)
        if seconds.isFinite, seconds > 0 { return seconds }
        if let file = try? AVAudioFile(forReading: url) { return Double(file.length) / file.fileFormat.sampleRate }
        return 0
    }

    /// Calls `each` with every block in order; `each` returns false to stop.
    static func read(_ url: URL, _ each: ([Float]) throws -> Bool) throws {
        let asset = AVURLAsset(url: url)
        if let track = asset.tracks(withMediaType: .audio).first, let reader = try? AVAssetReader(asset: asset) {
            let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
                AVFormatIDKey: kAudioFormatLinearPCM,
                AVSampleRateKey: Turbo.rate,
                AVNumberOfChannelsKey: 1,
                AVLinearPCMBitDepthKey: 32,
                AVLinearPCMIsFloatKey: true,
                AVLinearPCMIsBigEndianKey: false,
                AVLinearPCMIsNonInterleaved: false,
            ])
            output.alwaysCopiesSampleData = false
            if reader.canAdd(output) {
                reader.add(output)
                if reader.startReading() {
                    while let buffer = output.copyNextSampleBuffer() {
                        guard let block = CMSampleBufferGetDataBuffer(buffer) else { continue }
                        let length = CMBlockBufferGetDataLength(block)
                        var samples = [Float](repeating: 0, count: length / 4)
                        samples.withUnsafeMutableBytes { raw in
                            _ = CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: raw.baseAddress!)
                        }
                        if !(try each(samples)) {
                            reader.cancelReading()
                            return
                        }
                    }
                    if reader.status == .completed { return }
                }
            }
        }
        try readFile(url, each)
    }

    /// What AVAssetReader would not read (FLAC, for one, on some systems): AVAudioFile
    /// and a converter.
    private static func readFile(_ url: URL, _ each: ([Float]) throws -> Bool) throws {
        let file: AVAudioFile
        do { file = try AVAudioFile(forReading: url) } catch { throw TurboError.noAudio }
        guard let target = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Turbo.rate, channels: 1, interleaved: false),
              let converter = AVAudioConverter(from: file.processingFormat, to: target) else { throw TurboError.noAudio }
        let inFrames: AVAudioFrameCount = 65536
        guard let input = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: inFrames),
              let output = AVAudioPCMBuffer(pcmFormat: target,
                                            frameCapacity: AVAudioFrameCount(Double(inFrames) * Turbo.rate / file.processingFormat.sampleRate) + 1024)
        else { throw TurboError.noAudio }
        var ended = false
        while true {
            var failure: NSError?
            let status = converter.convert(to: output, error: &failure) { _, state in
                if ended {
                    state.pointee = .endOfStream
                    return nil
                }
                do {
                    try file.read(into: input, frameCount: inFrames)
                } catch {
                    ended = true
                    state.pointee = .endOfStream
                    return nil
                }
                if input.frameLength == 0 {
                    ended = true
                    state.pointee = .endOfStream
                    return nil
                }
                state.pointee = .haveData
                return input
            }
            if status == .error { throw failure ?? TurboError.noAudio }
            if output.frameLength > 0, let channel = output.floatChannelData?[0] {
                if !(try each(Array(UnsafeBufferPointer(start: channel, count: Int(output.frameLength))))) { return }
            }
            if status == .endOfStream { return }
        }
    }
}

// MARK: a recording

/// One recording through the model: its phases and timings as it goes, the
/// transcript JSON at the end. On the GPU while the app is on the screen (when
/// options.gpu), on the CPU behind it: leaving the screen stops the piece under way,
/// which the CPU then does again, whole (nothing of a stopped piece is kept); coming
/// back, the next piece is the GPU's again.
final class TurboRun {
    struct Options {
        var gpu = true
        var decoderCpu = false
        var beams = Turbo.beams
        var threads = Turbo.threads
        var decodeThreads = 0
        /// The GPU only on the screen (a recording); false: wherever it is (the benchmark,
        /// which keeps the screen on).
        var followScreen = true
    }

    /// The stages' seconds (Android's benchmark stages).
    var stages: [String: Double] = ["prepare": 0, "load": 0, "transcribe": 0, "prints": 0, "cluster": 0]
    var segments = 0
    var speakersFound = 0
    var system = ""
    /// Pieces done on each, and how often it moved between them.
    var gpuPieces = 0, cpuPieces = 0, moves = 0
    let options: Options
    /// phase, fraction (0-1), seconds left (transcribing).
    let told: (String, Double, Double?) -> Void
    private let lock = NSLock()
    private var engine: OpaquePointer?
    private var onGpu = false
    private var stopped = false
    private var printsFrom: Date?
    private var transcribeFrom = Date()
    private var duration = 0.0

    private static let runsLock = NSLock()
    private static var runs: [ObjectIdentifier: TurboRun] = [:]

    init(options: Options = Options(), told: @escaping (String, Double, Double?) -> Void) {
        self.options = options
        self.told = told
    }

    /// Stops it for good (the user's, or iOS's).
    func stop() {
        lock.lock()
        stopped = true
        if let engine { rc_stop(engine) }
        lock.unlock()
    }

    /// The app left the screen: a run on the GPU stops its piece, for the CPU to take.
    static func offScreen() {
        runsLock.lock()
        let all = Array(runs.values)
        runsLock.unlock()
        for run in all where run.options.followScreen {
            run.lock.lock()
            if run.onGpu, let engine = run.engine { rc_stop(engine) }
            run.lock.unlock()
        }
    }

    private var wantGpu: Bool { options.gpu && (!options.followScreen || Turbo.onScreen) }

    /// The engine for the next piece, loaded (the other let go first: one model's
    /// memory at a time); the recording moved to it.
    private func engineFor(gpu: Bool, model: URL, speakers: URL?, recording: OpaquePointer?) throws -> OpaquePointer {
        lock.lock()
        if let engine, onGpu == gpu {
            lock.unlock()
            return engine
        }
        let old = engine
        engine = nil
        lock.unlock()
        if let old {
            rc_timings(old)
            rc_free(old)
            moves += 1
        }
        let loading = Date()
        var error = [CChar](repeating: 0, count: 512)
        var loaded = rc_load(model.path, gpu, gpu && options.decoderCpu, &error, error.count)
        var usedGpu = gpu
        if loaded == nil && gpu {  // Metal would not take it: the CPU
            NSLog("Turbo: GPU load failed (%@), on the CPU", String(cString: error))
            loaded = rc_load(model.path, false, false, &error, error.count)
            usedGpu = false
        }
        guard let loaded else { throw TurboError.load(String(cString: error)) }
        if let speakers, !rc_load_speakers(loaded, speakers.path, Int32(Turbo.threads)) {
            NSLog("Turbo: %@", String(cString: rc_error(loaded)))
        }
        if system.isEmpty { system = String(cString: rc_system()) }
        stages["load"]! += Date().timeIntervalSince(loading)
        if let recording {
            rc_rebind(recording, loaded, Int32(usedGpu ? options.beams : Turbo.cpuBeams), Int32(options.threads),
                      Int32(options.decodeThreads))
        }
        lock.lock()
        engine = loaded
        onGpu = usedGpu
        let stop = stopped
        lock.unlock()
        if stop { rc_stop(loaded) }
        return loaded
    }

    /// The transcript JSON of the file at `url`, with the models at these paths.
    func transcribe(_ url: URL, model: URL, speakers: URL?) throws -> String {
        Self.runsLock.lock()
        Self.runs[ObjectIdentifier(self)] = self
        Self.runsLock.unlock()
        defer {
            Self.runsLock.lock()
            Self.runs[ObjectIdentifier(self)] = nil
            Self.runsLock.unlock()
            lock.lock()
            let last = engine
            engine = nil
            lock.unlock()
            if let last {
                rc_timings(last)
                rc_free(last)
            }
        }
        duration = TurboSound.duration(url)
        guard duration > 0 else { throw TurboError.noAudio }

        // Longer than a piece: silence found against the whole file's loudness, in a
        // first pass (Android: LocalTranscribeWorker.fileLevel).
        var level: Float = 0
        var total = Int(duration * Turbo.rate)
        if duration >= RC_PIECE_SECONDS - 30 {
            let started = Date()
            told("preparing", 0, nil)
            if let measure = st_level_new(total) {
                var read = 0
                try TurboSound.read(url) { block in
                    read += block.count
                    block.withUnsafeBufferPointer { _ = st_level_add(measure, $0.baseAddress, $0.count) }
                    told("preparing", min(1, Double(read) / Double(max(1, total))), nil)
                    return !stopped
                }
                var samples = 0
                var loud: Float = 0
                if st_level_end(measure, &samples, &loud) {
                    total = samples
                    level = loud
                }
            }
            if stopped { throw TurboError.stopped }
            stages["prepare"] = Date().timeIntervalSince(started)
        }

        let first = try engineFor(gpu: wantGpu, model: model, speakers: speakers, recording: nil)
        let firstLoad = stages["load"]!
        guard let recording = rc_begin(first, total, level, "he", Int32(onGpu ? options.beams : Turbo.cpuBeams),
                                       Int32(options.threads), Int32(options.decodeThreads)) else {
            throw TurboError.failed("out of memory")
        }
        defer { rc_end(recording) }
        transcribeFrom = Date()
        told("transcribing", 0, nil)

        let pieceSamples = Int(RC_PIECE_SECONDS * Turbo.rate)
        var buffer: [Float] = []
        var start = 0.0  // where buffer[0] is, seconds into the file
        let me = Unmanaged.passUnretained(self).toOpaque()
        var printsTime = 0.0

        func piece(last: Bool) throws {
            while true {
                let engine = try engineFor(gpu: wantGpu, model: model, speakers: speakers, recording: recording)
                let gpu = onGpu
                var next = 0.0
                printsFrom = nil
                let rc = buffer.withUnsafeBufferPointer {
                    rc_piece(recording, $0.baseAddress, $0.count, start, last, &next, turboTold, me)
                }
                if let from = printsFrom { printsTime += Date().timeIntervalSince(from) }
                if stopped { throw TurboError.stopped }
                // Stopped or failed on the GPU as the app left the screen: the CPU, again.
                if rc != 0 && gpu && !wantGpu { continue }
                if rc == -2 { throw TurboError.stopped }
                if rc != 0 { throw TurboError.failed(String(cString: rc_error(engine))) }
                if gpu { gpuPieces += 1 } else { cpuPieces += 1 }
                if last { return }
                var drop = Int((max(next, start) - start) * Turbo.rate + 0.5)
                if drop <= 0 { drop = buffer.count }  // always forward
                buffer.removeFirst(min(drop, buffer.count))
                start += Double(drop) / Turbo.rate
                return
            }
        }

        try TurboSound.read(url) { block in
            buffer.append(contentsOf: block)
            if buffer.count >= pieceSamples { try piece(last: false) }
            return true
        }
        try piece(last: true)
        stages["prints"] = printsTime
        stages["transcribe"] = Date().timeIntervalSince(transcribeFrom) - printsTime - (stages["load"]! - firstLoad)

        let clustering = Date()
        guard let json = rc_finish(recording, turboTold, me) else { throw TurboError.failed("out of memory") }
        defer { free(json) }
        stages["cluster"] = Date().timeIntervalSince(clustering)
        segments = rc_segments(recording)
        let text = String(cString: json)
        if let parsed = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [[String: Any]] {
            speakersFound = Set(parsed.flatMap { $0["speakers"] as? [String] ?? [] }).count
        }
        return text
    }

    fileprivate func progressed(_ phase: String, _ fraction: Double) {
        switch phase {
        case "prints":
            if printsFrom == nil { printsFrom = Date() }
        case "transcribing":
            let spent = Date().timeIntervalSince(transcribeFrom)
            let left = fraction > 0.02 ? spent / fraction * (1 - fraction) : nil
            told("transcribing", fraction, left)
        default:
            told(phase, fraction, nil)
        }
    }
}

private func turboTold(_ phase: UnsafePointer<CChar>?, _ fraction: Double, _ user: UnsafeMutableRawPointer?) {
    guard let phase, let user else { return }
    Unmanaged<TurboRun>.fromOpaque(user).takeUnretainedValue().progressed(String(cString: phase), fraction)
}
