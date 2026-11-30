import Capacitor
import UIKit
import UserNotifications
import WebKit

/// What the web app asks of the native shell (shell/native-api.json): push
/// through Apple, the state of this app's notification settings, Google sign-in
/// and Drive, and files shared into the app. The iPhone side of Android's
/// IvritNativePlugin: the same methods, answers and events.
@objc(IvritNativePlugin)
public class IvritNativePlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "IvritNativePlugin"
    public let jsName = "IvritNative"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "notificationStatus", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "requestPermission", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "openNotificationSettings", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "pushRegistration", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "configure", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "takeOpened", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "googleIdToken", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "authorizeDrive", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "forgetGoogle", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "enqueueTranscription", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "uploadToTranscribe", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "sharedFiles", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "discardShared", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "shareOn", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "stageFile", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "appendStaged", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "discardStaged", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "saveStaged", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "openAppSettings", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "readShared", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "readModel", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "benchmark", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "onDeviceModel", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "transcribeStaged", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "transcribeShared", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "localTranscriptions", returnType: CAPPluginReturnPromise),
    ]

    private static weak var current: IvritNativePlugin?

    override public func load() {
        Self.current = self
        DispatchQueue.main.async { Turbo.watchApp() }
        Wifi.start()
        // Files shared while the app runs (the share extension's Darwin
        // notification), and those shared while it was closed (on becoming active).
        CFNotificationCenterAddObserver(
            CFNotificationCenterGetDarwinNotifyCenter(),
            Unmanaged.passUnretained(self).toOpaque(),
            { _, observer, _, _, _ in
                guard let observer else { return }
                let plugin = Unmanaged<IvritNativePlugin>.fromOpaque(observer).takeUnretainedValue()
                DispatchQueue.main.async { plugin.takeShared() }
            },
            Shares.darwinName as CFString, nil, .deliverImmediately)
        NotificationCenter.default.addObserver(
            self, selector: #selector(becameActive), name: UIApplication.didBecomeActiveNotification, object: nil)
        if let id = Push.shared.peekOpened() {
            notifyListeners("opened", data: ["id": id], retainUntilConsumed: true)
        }
        takeShared()
    }

    deinit {
        CFNotificationCenterRemoveEveryObserver(CFNotificationCenterGetDarwinNotifyCenter(), Unmanaged.passUnretained(self).toOpaque())
    }

    @objc private func becameActive() {
        takeShared()
    }

    private func takeShared() {
        guard Store.defaults.bool(forKey: Shares.pendingKey) else { return }
        Store.defaults.set(false, forKey: Shares.pendingKey)
        notifyListeners("shared", data: [:], retainUntilConsumed: true)
    }

    /// An event for the page, from anywhere in the app. Kept until the page
    /// listens, as on Android, except "push", which matters only while it is open.
    static func emit(_ event: String, _ data: [String: Any]) {
        DispatchQueue.main.async {
            current?.notifyListeners(event, data: data, retainUntilConsumed: event != "push")
        }
    }

    // MARK: notifications

    private static func status() async -> [String: Any] {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        let permission: String
        switch settings.authorizationStatus {
        case .authorized, .provisional, .ephemeral: permission = "granted"
        case .denied: permission = "denied"
        default: permission = "default"
        }
        // Allowed, yet set to show only in Notification Centre: no banner pops up.
        let popup = settings.alertSetting == .enabled && settings.alertStyle != .none
        return ["available": true, "permission": permission, "popup": popup, "platform": "ios", "features": Self.features]
    }

    @objc func notificationStatus(_ call: CAPPluginCall) {
        Task { call.resolve(await Self.status()) }
    }

    @objc func requestPermission(_ call: CAPPluginCall) {
        Task {
            _ = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge])
            call.resolve(await Self.status())
        }
    }

    /// This app's notification settings (iOS 16+), or its settings page.
    @objc func openNotificationSettings(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            let target: String
            if #available(iOS 16.0, *) {
                target = UIApplication.openNotificationSettingsURLString
            } else {
                target = UIApplication.openSettingsURLString
            }
            if let url = URL(string: target) { UIApplication.shared.open(url) }
            call.resolve()
        }
    }

    /// This app's page in Settings, where a refused microphone is allowed again.
    @objc func openAppSettings(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
            call.resolve()
        }
    }

    /// This device's APNs token and message key, for registering with Communicator.
    @objc func pushRegistration(_ call: CAPPluginCall) {
        Push.shared.register { result in
            switch result {
            case .success(let token):
                guard let key = Store.pushKeyText() else { return call.reject("no message key", "unavailable") }
                var answer: [String: Any] = ["transport": "apns", "token": token, "key": key, "environment": Push.environment]
                if let previous = Store.swapToken(token) { answer["previousToken"] = previous }
                call.resolve(answer)
            case .failure(let error):
                call.reject("no push token", "no_token", error)
            }
        }
    }

    /// What notifications need while the app is closed: the language, Communicator's address and the sources' names.
    @objc func configure(_ call: CAPPluginCall) {
        Store.configure(locale: call.getString("locale"), communicator: call.getString("communicator"), sources: call.getArray("sources"))
        Store.configureSite(call.getString("site"), appToken: call.getString("appToken"))
        call.resolve()
    }

    /// The message a notification tap opened the app on, once.
    @objc func takeOpened(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            if let id = Push.shared.takeOpened() {
                call.resolve(["id": id])
            } else {
                call.resolve()
            }
        }
    }

    // MARK: the Google account

    @objc func googleIdToken(_ call: CAPPluginCall) {
        let clientId = call.getString("clientId") ?? ""
        let interactive = call.getBool("interactive") ?? false
        DispatchQueue.main.async {
            GoogleAccount.idToken(server: clientId, interactive: interactive, presenting: self.bridge?.viewController) { result in
                switch result {
                case .success(let account):
                    call.resolve(["idToken": account.idToken, "email": account.email, "name": account.name])
                case .failure(let failure):
                    call.reject(failure.message, failure.code)
                }
            }
        }
    }

    /// Resolves with {code}, for the server (POST /auth/drive).
    @objc func authorizeDrive(_ call: CAPPluginCall) {
        let clientId = call.getString("clientId") ?? ""
        let email = call.getString("email") ?? ""
        DispatchQueue.main.async {
            GoogleAccount.authorizeDrive(server: clientId, email: email, presenting: self.bridge?.viewController) { result in
                switch result {
                case .success(let code): call.resolve(["code": code])
                case .failure(let failure): call.reject(failure.message, failure.code)
                }
            }
        }
    }

    @objc func forgetGoogle(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            GoogleAccount.forget()
            call.resolve()
        }
    }

    // MARK: transcription in the background

    /// A shared clip to Eliezer (base), with the app's token, then awaited (Uploads).
    @objc func enqueueTranscription(_ call: CAPPluginCall) {
        let id = call.getString("id") ?? ""
        let uploadId = call.getString("uploadId") ?? ""
        let base = call.getString("base") ?? ""
        let token = call.getString("token") ?? ""
        guard Shares.find(id) != nil, !uploadId.isEmpty, base.hasPrefix("https://"), !token.isEmpty else {
            return call.reject("cannot enqueue", "bad_request")
        }
        Shares.markUpload(id, uploadId: uploadId)
        Uploads.shared.enqueueClip(
            shareId: id, base: base, token: token, uploadId: uploadId,
            origin: call.getString("origin") ?? "", title: call.getString("title") ?? "")
        call.resolve()
    }

    /// A shared recording too long for a clip, into My files on this site (base),
    /// signed in by the web view's cookie.
    @objc func uploadToTranscribe(_ call: CAPPluginCall) {
        let id = call.getString("id") ?? ""
        let base = call.getString("base") ?? ""
        guard Shares.find(id) != nil, base.hasPrefix("https://"), let host = URL(string: base)?.host else {
            return call.reject("cannot upload", "bad_request")
        }
        let language = call.getString("language") ?? "he"
        let saveAudio = call.getBool("saveAudio") ?? true
        DispatchQueue.main.async {
            guard let store = self.bridge?.webView?.configuration.websiteDataStore.httpCookieStore else {
                return call.reject("no web view", "bad_request")
            }
            // The web view keeps its cookies apart from the app's; the upload carries them over.
            store.getAllCookies { cookies in
                let ours = cookies.filter { cookie in
                    let domain = cookie.domain.hasPrefix(".") ? String(cookie.domain.dropFirst()) : cookie.domain
                    return host == domain || host.hasSuffix("." + domain)
                }
                let cookie = HTTPCookie.requestHeaderFields(with: ours)["Cookie"] ?? ""
                if cookie.isEmpty {
                    Self.emit("fileUpload", ["id": id, "state": "signin"])
                } else {
                    Uploads.shared.enqueueFile(shareId: id, base: base, language: language, saveAudio: saveAudio, cookie: cookie)
                }
                call.resolve()
            }
        }
    }

    // MARK: shared files

    @objc func sharedFiles(_ call: CAPPluginCall) {
        call.resolve(["files": Shares.list()])
    }

    @objc func discardShared(_ call: CAPPluginCall) {
        Shares.discard(call.getString("id") ?? "")
        call.resolve()
    }

    /// A piece of a shared file (base64), for the page to transcribe it itself on
    /// the device: this shell cannot, as Android's does.
    @objc func readShared(_ call: CAPPluginCall) {
        guard let entry = Shares.find(call.getString("id") ?? ""),
              let handle = try? FileHandle(forReadingFrom: entry.url) else {
            return call.reject("not found", "not_found")
        }
        defer { try? handle.close() }
        let offset = UInt64(max(0, call.getInt("offset") ?? 0))
        let length = min(max(0, call.getInt("length") ?? 0), 4 << 20)
        do {
            try handle.seek(toOffset: offset)
            let data = try handle.read(upToCount: length) ?? Data()
            call.resolve(["data": data.base64EncodedString()])
        } catch {
            call.reject("could not read", "io")
        }
    }

    // MARK: the bundled model

    /// The on-device model, in the app as the folder "model" (scripts/fetch-model.sh).
    private static let modelFiles = ["encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt", "config.json"]
    private static let modelDir = Bundle.main.resourceURL?.appendingPathComponent("model", isDirectory: true)
    private static let modelBundled = modelFiles.allSatisfy { name in
        modelDir.map { FileManager.default.fileExists(atPath: $0.appendingPathComponent(name).path) } ?? false
    }
    private static let features = ["saveFiles", "appSettings", "readShared"] + (modelBundled ? ["bundledModel"] : [])
        + (Turbo.supported ? ["benchmark", "turboModel", "localTranscription"] : [])
    private let modelReads = DispatchQueue(label: "ai.ivrit.readModel")

    /// A piece of the bundled model (base64), for the page's own transcription,
    /// which would otherwise download it.
    @objc func readModel(_ call: CAPPluginCall) {
        let name = call.getString("name") ?? ""
        guard Self.modelBundled, Self.modelFiles.contains(name), let dir = Self.modelDir else {
            return call.reject("not found", "not_found")
        }
        let offset = UInt64(max(0, call.getInt("offset") ?? 0))
        let length = min(max(0, call.getInt("length") ?? 0), 4 << 20)
        modelReads.async {
            guard let handle = try? FileHandle(forReadingFrom: dir.appendingPathComponent(name)) else {
                return call.reject("not found", "not_found")
            }
            defer { try? handle.close() }
            do {
                try handle.seek(toOffset: offset)
                let data = try handle.read(upToCount: length) ?? Data()
                call.resolve(["data": data.base64EncodedString()])
            } catch {
                call.reject("could not read", "io")
            }
        }
    }

    /// Offers a shared file to other apps, under its own name.
    @objc func shareOn(_ call: CAPPluginCall) {
        guard let entry = Shares.find(call.getString("id") ?? "") else {
            return call.reject("not found", "not_found")
        }
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(entry.id, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let named = dir.appendingPathComponent(entry.name.isEmpty ? "recording" : entry.name)
        try? FileManager.default.removeItem(at: named)
        guard (try? FileManager.default.copyItem(at: entry.url, to: named)) != nil else {
            return call.reject("not found", "not_found")
        }
        DispatchQueue.main.async {
            guard let presenter = self.bridge?.viewController else { return call.reject("no screen", "not_found") }
            let sheet = UIActivityViewController(activityItems: [named], applicationActivities: nil)
            sheet.popoverPresentationController?.sourceView = presenter.view
            presenter.present(sheet, animated: true)
            call.resolve()
        }
    }

    // MARK: saving files

    /// A file from the page, handed over in pieces (the page cannot pass a file
    /// otherwise), then offered to the share sheet, which saves to Files: a web
    /// page's download does nothing in the app.
    private static func staged(_ id: String?) -> URL? {
        guard let id, id.range(of: "^[0-9a-f-]{36}$", options: .regularExpression) != nil else { return nil }
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("staged", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent(id)
    }

    @objc func stageFile(_ call: CAPPluginCall) {
        let id = UUID().uuidString.lowercased()
        guard let url = Self.staged(id), FileManager.default.createFile(atPath: url.path, contents: nil) else {
            return call.reject("no room", "io")
        }
        call.resolve(["id": id])
    }

    /// {id, data: base64} appended.
    @objc func appendStaged(_ call: CAPPluginCall) {
        guard let url = Self.staged(call.getString("id")), FileManager.default.fileExists(atPath: url.path) else {
            return call.reject("not found", "not_found")
        }
        guard let data = Data(base64Encoded: call.getString("data") ?? "", options: .ignoreUnknownCharacters),
              let handle = try? FileHandle(forWritingTo: url) else {
            return call.reject("could not write", "io")
        }
        defer { try? handle.close() }
        do {
            try handle.seekToEnd()
            try handle.write(contentsOf: data)
            call.resolve()
        } catch {
            call.reject("could not write", "io")
        }
    }

    @objc func discardStaged(_ call: CAPPluginCall) {
        if let url = Self.staged(call.getString("id")) { try? FileManager.default.removeItem(at: url) }
        call.resolve()
    }

    /// {id, name, type}: the staged file in the share sheet, under its own name.
    @objc func saveStaged(_ call: CAPPluginCall) {
        guard let url = Self.staged(call.getString("id")), FileManager.default.fileExists(atPath: url.path) else {
            return call.reject("not found", "not_found")
        }
        let name = (call.getString("name") ?? "file").replacingOccurrences(of: "/", with: "_")
        let dir = url.deletingLastPathComponent().appendingPathComponent("out-" + url.lastPathComponent, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let named = dir.appendingPathComponent(name.isEmpty ? "file" : name)
        try? FileManager.default.removeItem(at: named)
        guard (try? FileManager.default.moveItem(at: url, to: named)) != nil else {
            return call.reject("could not save", "io")
        }
        DispatchQueue.main.async {
            guard let presenter = self.bridge?.viewController else { return call.reject("no screen", "io") }
            let sheet = UIActivityViewController(activityItems: [named], applicationActivities: nil)
            sheet.popoverPresentationController?.sourceView = presenter.view
            sheet.completionWithItemsHandler = { _, _, _, _ in try? FileManager.default.removeItem(at: dir) }
            presenter.present(sheet, animated: true)
            call.resolve(["saved": "shared"])
        }
    }

    // MARK: the Turbo model

    /// The on-device benchmark (the Lab page): {key}, then "benchmark" events with
    /// that key. Options for trying the model's settings (the page passes none):
    /// processor ("gpu" | "cpu"), decoderCpu, beams.
    @objc func benchmark(_ call: CAPPluginCall) {
        guard Turbo.supported else { return call.reject("unsupported", "unsupported") }
        var options = TurboRun.Options()
        if call.getString("processor") == "cpu" { options.gpu = false }
        if let decoderCpu = call.getBool("decoderCpu") { options.decoderCpu = decoderCpu }
        if let beams = call.getInt("beams"), beams >= 1, beams <= 8 { options.beams = beams }
        if !options.gpu, call.getInt("beams") == nil { options.beams = 1 }  // greedy on the CPU, as on Android
        if let threads = call.getInt("threads"), threads >= 1, threads <= 8 { options.threads = threads }
        options.followScreen = false  // it keeps the screen on
        call.resolve(["key": TurboBenchmark.start(options: options)])
    }

    /// The model recordings are transcribed with, and its settings: {model, ready, off,
    /// processor, decoding}; given processor ("auto" | "cpu" | "gpu") or decoding
    /// ("accurate" | "fast"), chooses it. A model (older pages send one) changes nothing.
    @objc func onDeviceModel(_ call: CAPPluginCall) {
        guard Turbo.supported else { return call.reject("this phone cannot run the Turbo model", "unsupported") }
        let processor = call.getString("processor"), decoding = call.getString("decoding")
        if let processor, !["auto", "cpu", "gpu"].contains(processor) { return call.reject("unknown processor", "bad_request") }
        if let decoding, !["accurate", "fast"].contains(decoding) { return call.reject("unknown decoding", "bad_request") }
        if let processor { Store.turboProcessor = processor }
        if let decoding { Store.turboDecoding = decoding }
        let ready = ((try? TurboFile.turbo())?.ready ?? false) && TurboFile.speakers.ready
        call.resolve([
            "model": Turbo.variant, "ready": ready, "off": NSNull(),
            "processor": Store.turboProcessor, "decoding": Store.turboDecoding,
        ])
    }

    /// A staged file transcribed on the phone, into My files: {key}, then
    /// "localTranscription" events with that key.
    @objc func transcribeStaged(_ call: CAPPluginCall) {
        guard Turbo.supported else { return call.reject("unsupported", "unsupported") }
        guard let id = call.getString("id"), let staged = Self.staged(id), FileManager.default.fileExists(atPath: staged.path) else {
            return call.reject("not found", "not_found")
        }
        let name = (call.getString("name") ?? "").replacingOccurrences(of: "/", with: "_")
        let ext = (name as NSString).pathExtension
        let kept = TurboJobs.dir.appendingPathComponent(ext.isEmpty ? id : "\(id).\(ext)")
        try? FileManager.default.removeItem(at: kept)
        guard (try? FileManager.default.moveItem(at: staged, to: kept)) != nil else { return call.reject("could not keep it", "io") }
        let key = "staged-" + id
        TurboJobs.add(TurboJob(
            key: key, name: name.isEmpty ? "recording" : name, folder: call.getString("folder") ?? "",
            saveAudio: call.getBool("saveAudio") ?? true, origin: call.getString("origin") ?? "upload",
            file: kept, type: call.getString("type") ?? "", shareId: nil, owned: true))
        call.resolve(["key": key])
    }

    /// A shared recording transcribed on the phone, into My files; let go once saved.
    @objc func transcribeShared(_ call: CAPPluginCall) {
        guard Turbo.supported else { return call.reject("unsupported", "unsupported") }
        guard let entry = Shares.find(call.getString("id") ?? "") else { return call.reject("not found", "not_found") }
        let key = "shared-" + entry.id
        TurboJobs.add(TurboJob(
            key: key, name: entry.name.isEmpty ? "recording" : entry.name, folder: call.getString("folder") ?? "",
            saveAudio: call.getBool("saveAudio") ?? true, origin: call.getString("origin") ?? entry.origin,
            file: entry.url, type: entry.type, shareId: entry.id, owned: false))
        call.resolve(["key": key])
    }

    /// The recordings still on their way, as their last "localTranscription" events.
    @objc func localTranscriptions(_ call: CAPPluginCall) {
        call.resolve(["items": TurboJobs.items()])
    }
}
