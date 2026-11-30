import AVFoundation
import CryptoKit
import Foundation
import IvritTurbo
import UIKit

/// ivrit.ai's Turbo model on the iPhone, as on Android (Turbo, LocalTranscribeWorker):
/// whisper.cpp with the app's patches on Metal, and the transcript as the server
/// makes it (faster-whisper's loop, stable-ts, the speakers: shell/native, whose
/// recording.h this calls). The models are downloaded once into Application Support;
/// a recording is decoded to 16 kHz mono and goes through ten minutes at a time.
enum Turbo {
    static let site = "https://app.ivrit.ai"
    /// q8_0 on every iPhone it is offered on (6 GB and more: an iPhone 15 on).
    static let variant = "q8_0"
    static var engine: String { "whisper-turbo-he-\(variant)" }
    static let beams = 5  // Turbo.GPU_BEAMS: the server's beam size
    static let rate = Double(RC_RATE)

    /// Offered on iPhones with 6 GB or more (whose Metal holds the model).
    static var supported: Bool { ProcessInfo.processInfo.physicalMemory >= 5_500_000_000 }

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
/// transcript JSON at the end.
final class TurboRun {
    struct Options {
        var gpu = true
        var decoderCpu = false
        var beams = Turbo.beams
        var threads = Turbo.threads
        var decodeThreads = 0
    }

    /// The stages' seconds (Android's benchmark stages).
    var stages: [String: Double] = ["prepare": 0, "load": 0, "transcribe": 0, "prints": 0, "cluster": 0]
    var segments = 0
    var speakersFound = 0
    var system = ""
    let options: Options
    /// phase, fraction (0-1), seconds left (transcribing).
    let told: (String, Double, Double?) -> Void
    private var engine: OpaquePointer?
    private var printsFrom: Date?
    private var transcribeFrom = Date()
    private var duration = 0.0

    init(options: Options = Options(), told: @escaping (String, Double, Double?) -> Void) {
        self.options = options
        self.told = told
    }

    func stop() {
        if let engine { rc_stop(engine) }
    }

    /// The transcript JSON of the file at `url`, with the models at these paths.
    func transcribe(_ url: URL, model: URL, speakers: URL?) throws -> String {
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
                    return true
                }
                var samples = 0
                var loud: Float = 0
                if st_level_end(measure, &samples, &loud) {
                    total = samples
                    level = loud
                }
            }
            stages["prepare"] = Date().timeIntervalSince(started)
        }

        let loading = Date()
        var error = [CChar](repeating: 0, count: 512)
        guard let engine = rc_load(model.path, options.gpu, options.decoderCpu, &error, error.count) else {
            throw TurboError.load(String(cString: error))
        }
        self.engine = engine
        defer {
            rc_timings(engine)
            rc_free(engine)
            self.engine = nil
        }
        system = String(cString: rc_system())
        if let speakers, !rc_load_speakers(engine, speakers.path, Int32(Turbo.threads)) {
            NSLog("Turbo: %@", String(cString: rc_error(engine)))
        }
        stages["load"] = Date().timeIntervalSince(loading)

        guard let recording = rc_begin(engine, total, level, "he", Int32(options.beams), Int32(options.threads),
                                       Int32(options.decodeThreads)) else { throw TurboError.failed("out of memory") }
        defer { rc_end(recording) }
        transcribeFrom = Date()
        told("transcribing", 0, nil)

        let pieceSamples = Int(RC_PIECE_SECONDS * Turbo.rate)
        var buffer: [Float] = []
        var start = 0.0  // where buffer[0] is, seconds into the file
        let me = Unmanaged.passUnretained(self).toOpaque()
        var printsTime = 0.0

        func piece(last: Bool) throws {
            var next = 0.0
            printsFrom = nil
            let rc = buffer.withUnsafeBufferPointer {
                rc_piece(recording, $0.baseAddress, $0.count, start, last, &next, turboTold, me)
            }
            if let from = printsFrom { printsTime += Date().timeIntervalSince(from) }
            if rc == -2 { throw TurboError.stopped }
            if rc != 0 { throw TurboError.failed(String(cString: rc_error(engine))) }
            if last { return }
            var drop = Int((max(next, start) - start) * Turbo.rate + 0.5)
            if drop <= 0 { drop = buffer.count }  // always forward
            buffer.removeFirst(min(drop, buffer.count))
            start += Double(drop) / Turbo.rate
        }

        try TurboSound.read(url) { block in
            buffer.append(contentsOf: block)
            if buffer.count >= pieceSamples { try piece(last: false) }
            return true
        }
        try piece(last: true)
        stages["prints"] = printsTime
        stages["transcribe"] = Date().timeIntervalSince(transcribeFrom) - printsTime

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
