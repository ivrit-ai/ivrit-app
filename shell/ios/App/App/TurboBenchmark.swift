import Foundation
import UIKit

/// The on-device benchmark (the Lab page), as Android's (Benchmark,
/// LocalTranscribeWorker's "benchmark" kind): ivrit.ai's benchmark recording
/// (ivrit-ai/turbo-benchmark) through the Turbo model as a recording goes, timed
/// stage by stage; the page posts the result to /bench/results.
enum TurboBenchmark {
    /// Starts one; its "benchmark" events carry the key. Runs on a thread of its own
    /// (whisper.cpp's stack), after any run already under way.
    static func start(options: TurboRun.Options = TurboRun.Options()) -> String {
        let key = "bench-" + UUID().uuidString.lowercased()
        let told = Throttle { data in
            var event = data
            event["key"] = key
            IvritNativePlugin.emit("benchmark", event)
        }
        told.send(["phase": "queued", "fraction": 0], force: true)
        let thread = Thread {
            Turbo.turn.wait()
            defer { Turbo.turn.signal() }
            Screen.keepOn(true)
            defer { Screen.keepOn(false) }
            do {
                let result = try run(options: options, told: told)
                told.send(["phase": "done", "fraction": 1, "result": result], force: true)
            } catch {
                told.send(["phase": "failed", "fraction": 0, "error": String(String(describing: error).prefix(200))], force: true)
            }
        }
        thread.stackSize = 16 << 20
        thread.qualityOfService = .userInitiated
        thread.start()
        return key
    }

    private static func run(options: TurboRun.Options, told: Throttle) throws -> [String: Any] {
        let begun = conditions()
        let model = try TurboFile.turbo()
        // Each download from 0; the page keeps a phase's share from going back.
        for file in [model, TurboFile.speakers, TurboFile.benchmark] where !file.ready {
            try file.fetch { told.send(["phase": "downloading", "fraction": $0]) }
        }
        let run = TurboRun(options: options) { phase, fraction, left in
            var data: [String: Any] = ["phase": phase == "prints" ? "speakers" : phase, "fraction": fraction]
            if let left { data["secondsLeft"] = String(Int(left.rounded())) }
            told.send(data)
        }
        let audio = TurboFile.benchmark.path
        let started = Date()
        let json = try run.transcribe(audio, model: model.path, speakers: TurboFile.speakers.path)
        let took = Date().timeIntervalSince(started)
        let audioSeconds = TurboSound.duration(audio)
        let s = run.stages
        let seconds = s["prepare"]! + s["load"]! + s["transcribe"]! + s["prints"]! + s["cluster"]!
        let segments = (try? JSONSerialization.jsonObject(with: Data(json.utf8)) as? [[String: Any]]) ?? []
        let transcript = segments.compactMap { $0["text"] as? String }.joined(separator: " ")
        let detail: [String: Any] = [
            "kind": "local-turbo",
            "engine": Turbo.engine,
            "seconds": audioSeconds,
            "took": took,
            "realtime": seconds / max(audioSeconds, 1),
            "load": s["load"]!,
            "processor": options.gpu ? "gpu" : "cpu",
            "backend": options.gpu ? "Metal" : "CPU",
            "gpu": options.gpu ? "Metal: Apple GPU" : "",
            "threads": options.threads,
            "cores": ProcessInfo.processInfo.activeProcessorCount,
            "memory": Int(ProcessInfo.processInfo.physicalMemory),
            "beams": options.gpu ? options.beams : Turbo.cpuBeams,
            "decoding": options.gpu && options.beams > 1 ? "accurate" : "fast",
            "decodeThreads": options.decodeThreads,
            "decoderCpu": options.decoderCpu,
            "speakers": run.speakersFound > 0,
            "system": run.system,
        ]
        return [
            "conditions": ["start": begun, "end": conditions()],
            "transcript": transcript,
            "segments": run.segments,
            "device": [
                "manufacturer": "Apple",
                "model": Turbo.machine,
                "ios": UIDevice.current.systemVersion,
                "cores": ProcessInfo.processInfo.activeProcessorCount,
                "memory": Int(ProcessInfo.processInfo.physicalMemory),
            ] as [String: Any],
            "app": Turbo.appVersion,
            "engine": Turbo.engine,
            "audioSeconds": audioSeconds,
            "run": detail,
            "speakersFound": run.speakersFound,
            "stages": s,
            "seconds": seconds,
        ]
    }

    /// The phone's state as Android's Benchmark.conditions has it (thermalStatus here:
    /// iOS's 0-3, nominal to critical).
    private static func conditions() -> [String: Any] {
        var battery: Float = -1
        var charging = false
        DispatchQueue.main.sync {
            UIDevice.current.isBatteryMonitoringEnabled = true
            battery = UIDevice.current.batteryLevel
            charging = [.charging, .full].contains(UIDevice.current.batteryState)
        }
        return [
            "screenOn": true,
            "thermalStatus": ProcessInfo.processInfo.thermalState.rawValue,
            "battery": battery >= 0 ? Int((battery * 100).rounded()) : -1,
            "charging": charging,
        ]
    }
}

/// Events at most once a second, as Android sends them, except those forced
/// (a phase's first, the end).
final class Throttle {
    private let deliver: ([String: Any]) -> Void
    private var last = Date.distantPast
    private var phase = ""
    private let lock = NSLock()

    init(_ deliver: @escaping ([String: Any]) -> Void) {
        self.deliver = deliver
    }

    func send(_ data: [String: Any], force: Bool = false) {
        lock.lock()
        let phase = data["phase"] as? String ?? ""
        let due = force || phase != self.phase || Date().timeIntervalSince(last) >= 1
        if due {
            last = Date()
            self.phase = phase
        }
        lock.unlock()
        if due { deliver(data) }
    }
}

/// The screen kept on while the model runs in the app: iOS stops a GPU's work
/// once the app leaves the screen.
enum Screen {
    private static var holders = 0

    static func keepOn(_ on: Bool) {
        DispatchQueue.main.async {
            holders = max(0, holders + (on ? 1 : -1))
            UIApplication.shared.isIdleTimerDisabled = holders > 0
        }
    }
}
