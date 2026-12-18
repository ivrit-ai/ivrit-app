package ai.ivrit.app;

import android.Manifest;
import android.app.Activity;
import android.app.NotificationManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.provider.DocumentsContract;
import android.provider.Settings;
import androidx.activity.result.ActivityResult;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.IntentSenderRequest;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.core.app.NotificationManagerCompat;
import androidx.core.content.FileProvider;
import com.getcapacitor.JSArray;
import com.getcapacitor.JSObject;
import com.getcapacitor.PermissionState;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;
import com.google.android.gms.auth.api.identity.AuthorizationResult;
import com.google.android.gms.auth.api.identity.Identity;
import com.google.firebase.FirebaseApp;
import com.google.firebase.messaging.FirebaseMessaging;
import java.io.FileInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONArray;

/**
 * What the web app asks of the native shell: push through Firebase, the
 * state of this app's notification settings (including whether messages pop
 * up, which no web page can know), and files shared into the app.
 */
@CapacitorPlugin(
    name = "IvritNative",
    permissions = { @Permission(strings = { Manifest.permission.POST_NOTIFICATIONS }, alias = "notifications") }
)
public class IvritNativePlugin extends Plugin {
    private static volatile IvritNativePlugin current;
    private String pendingOpen;
    private String pendingLink;
    private ActivityResultLauncher<IntentSenderRequest> driveConsent;
    private PluginCall pendingDrive;
    private ActivityResultLauncher<Uri> folderPicker;
    private PluginCall pendingWatch;
    // The folder picker for My files' folder (chooseFilesFolder), rather than a watch's.
    private PluginCall pendingFilesFolder;

    @Override
    public void load() {
        current = this;
        // Registered now: an activity takes these only before it has started.
        driveConsent = getActivity().registerForActivityResult(
            new ActivityResultContracts.StartIntentSenderForResult(), this::driveConsented);
        folderPicker = getActivity().registerForActivityResult(new ActivityResultContracts.OpenDocumentTree(), this::folderPicked);
        Notifications.ensureChannel(getContext());
        handleOnNewIntent(getActivity().getIntent());
        // Watched folders: looked at whenever the app opens, and every 15 minutes.
        FolderWatchWorker.schedule(getContext());
        FolderWatchWorker.checkNow(getContext());
        // Turbo ready ahead where this phone transcribes recordings (on Wi-Fi, charging);
        // its downloads let go where it does not (a benchmark's too, once none runs).
        PrepareWorker.schedule(getContext());
        if (!Turbo.supported(getContext()) || !Turbo.galaxy() && LocalTranscribeWorker.TURN.availablePermits() > 0) {
            Turbo.forgetAll(getContext());
        }
    }

    @Override
    protected void handleOnNewIntent(Intent intent) {
        super.handleOnNewIntent(intent);
        if (intent == null) return;
        String notification = intent.getStringExtra(Usage.EXTRA_NOTIFICATION);
        if (notification != null) {
            intent.removeExtra(Usage.EXTRA_NOTIFICATION);
            Usage.record(getContext(), Usage.TAPPED, notification);
        }
        String id = intent.getStringExtra(Notifications.EXTRA_MESSAGE);
        if (id != null) {
            intent.removeExtra(Notifications.EXTRA_MESSAGE);
            pendingOpen = id;
            notifyListeners("opened", new JSObject().put("id", id), true);
        }
        String link = intent.getStringExtra(Notifications.EXTRA_LINK);
        if (link != null) {
            intent.removeExtra(Notifications.EXTRA_LINK);
            pendingLink = link;
            notifyListeners("opened", new JSObject().put("link", link), true);
        }
        if (Shares.receive(getContext(), intent, () -> notifyListeners("shared", new JSObject(), true))) {
            intent.setAction(Intent.ACTION_MAIN);
        }
    }

    // --- notifications -----------------------------------------------------

    private JSObject status() {
        boolean available = !FirebaseApp.getApps(getContext()).isEmpty();
        String permission;
        if (Build.VERSION.SDK_INT >= 33) {
            PermissionState state = getPermissionState("notifications");
            permission = state == PermissionState.GRANTED ? "granted" : state == PermissionState.DENIED ? "denied" : "default";
        } else {
            permission = "granted";
        }
        int importance = Notifications.importance(getContext());
        boolean enabled = NotificationManagerCompat.from(getContext()).areNotificationsEnabled();
        // Off for the whole app, or for this one channel: either way nothing shows.
        if ("granted".equals(permission) && (!enabled || importance == NotificationManager.IMPORTANCE_NONE)) permission = "denied";
        return new JSObject()
            .put("available", available)
            .put("permission", permission)
            .put("popup", importance >= NotificationManager.IMPORTANCE_HIGH)
            .put("importance", importance)
            .put("platform", "android")
            .put("features", features())
            .put("turbo", turbo());
    }

    /**
     * Whether this phone transcribes recordings with the Turbo model, and if not why: {offered,
     * why: "android" | "processor" | "memory" | "library" (Turbo.unsupported), "phone" (not a
     * Galaxy S23 or later: Turbo.galaxy), or "slow" | "failing" (given up here: Turbo.off);
     * null where it does}. The page tells the user once.
     */
    private JSObject turbo() {
        Context context = getContext();
        String why = Turbo.unsupported(context);
        if (why == null && !Turbo.galaxy()) why = "phone";
        if (why == null) why = Turbo.off(context);
        return new JSObject().put("offered", why == null).put("why", why);
    }

    private JSArray features() {
        JSArray features = new JSArray();
        features.put("watchFolders").put("localTranscription").put("appSettings").put("saveFiles").put("shareText").put("integrity").put("usage").put("phoneFiles");
        if (LocalModel.bundled(getContext())) features.put("bundledModel");
        // The benchmark on any phone that can run Turbo; its settings where it transcribes recordings.
        if (Turbo.supported(getContext())) features.put("benchmark");
        if (Turbo.supported(getContext()) && Turbo.galaxy()) features.put("turboModel");
        return features;
    }

    /**
     * The Turbo model this phone transcribes recordings with ("q8_0", or "q4_0" with less
     * than 8 GB: Turbo.variant, not a choice; the zipformer is live transcription's only),
     * whether that one is downloaded, where it runs ("auto", "cpu", "gpu"; TurboGpu) and
     * what the GPU's check found; `off`, why Turbo was given up here ("slow", "failing";
     * the zipformer transcribes), or null. Given `processor` or `decoding`, chooses it; a `model`
     * (earlier pages send one) changes nothing.
     */
    @PluginMethod
    public void onDeviceModel(PluginCall call) {
        Context context = getContext();
        if (!Turbo.supported(context) || !Turbo.galaxy()) {
            call.reject("this phone cannot run the Turbo model", "unsupported");
            return;
        }
        String model = call.getString("model");
        String processor = call.getString("processor");
        String decoding = call.getString("decoding");
        if ((model != null && !java.util.Arrays.asList(Turbo.VARIANTS).contains(model))
            || (processor != null && !java.util.Arrays.asList(TurboGpu.PROCESSORS).contains(processor))
            || (decoding != null && !Store.ACCURATE.equals(decoding) && !Store.FAST.equals(decoding))) {
            call.reject("unknown model, processor or decoding", "bad_request");
            return;
        }
        if (processor != null) {
            Store.setTurboProcessor(context, processor);
            Turbo.tryAgain(context);
        }
        if (decoding != null) Store.setDecoding(context, decoding);
        if (processor != null) PrepareWorker.schedule(context);
        String chosen = Store.onDeviceModel(context);
        JSObject result = new JSObject()
            .put("model", chosen)
            .put("ready", Turbo.ready(context, chosen))
            .put("off", Turbo.off(context))
            .put("processor", Store.turboProcessor(context))
            .put("decoding", Store.decoding(context));
        TurboGpu.Verdict verdict = TurboGpu.load(context);
        if (verdict != null && verdict.state != null && verdict.key.endsWith(" " + chosen)) {
            result.put("gpu", new JSObject()
                .put("name", verdict.gpu)
                .put("state", verdict.state)
                .put("cpuSeconds", verdict.cpuSeconds)
                .put("gpuSeconds", verdict.decoderCpu ? verdict.splitSeconds : verdict.gpuSeconds));
        }
        call.resolve(result);
    }

    @PluginMethod
    public void notificationStatus(PluginCall call) {
        call.resolve(status());
    }

    @PluginMethod
    public void requestPermission(PluginCall call) {
        if (Build.VERSION.SDK_INT < 33 || getPermissionState("notifications") == PermissionState.GRANTED) {
            call.resolve(status());
            return;
        }
        requestPermissionForAlias("notifications", call, "permissionAnswered");
    }

    @PermissionCallback
    private void permissionAnswered(PluginCall call) {
        call.resolve(status());
    }

    /** The settings screen that fixes what is wrong: this channel's when the app's notifications are on, the app's otherwise. */
    @PluginMethod
    public void openNotificationSettings(PluginCall call) {
        String pkg = getContext().getPackageName();
        Intent intent;
        if (Build.VERSION.SDK_INT >= 26 && NotificationManagerCompat.from(getContext()).areNotificationsEnabled()) {
            intent = new Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS)
                .putExtra(Settings.EXTRA_APP_PACKAGE, pkg)
                .putExtra(Settings.EXTRA_CHANNEL_ID, Notifications.CHANNEL);
        } else if (Build.VERSION.SDK_INT >= 26) {
            intent = new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, pkg);
        } else {
            intent = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + pkg));
        }
        getActivity().startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        call.resolve();
    }

    /** The app's own page in the phone's settings (its permissions: the microphone). */
    @PluginMethod
    public void openAppSettings(PluginCall call) {
        Intent intent = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + getContext().getPackageName()));
        getActivity().startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        call.resolve();
    }

    /**
     * {name, offset, length}: a piece of the bundled on-device model (base64), for
     * the page's own transcription (Live), which would otherwise download it.
     */
    @PluginMethod
    public void readModel(PluginCall call) {
        String name = call.getString("name", "");
        if (!LocalModel.bundled(getContext()) || !MODEL_FILES.contains(name)) {
            call.reject("not found", "not_found");
            return;
        }
        long offset = Math.max(0, call.getInt("offset", 0));
        int length = Math.min(Math.max(0, call.getInt("length", 0)), 4 << 20);
        MODEL_READS.execute(() -> {
            try (InputStream in = getContext().getAssets().open(LocalModel.ASSETS + "/" + name)) {
                for (long skipped = 0; skipped < offset; ) {
                    long n = in.skip(offset - skipped);
                    if (n <= 0) break;
                    skipped += n;
                }
                byte[] buffer = new byte[length];
                int read = 0;
                for (int n; read < length && (n = in.read(buffer, read, length - read)) > 0; ) read += n;
                call.resolve(new JSObject().put("data", android.util.Base64.encodeToString(buffer, 0, read, android.util.Base64.NO_WRAP)));
            } catch (Exception e) {
                call.reject("could not read", "io");
            }
        });
    }

    private static final ExecutorService MODEL_READS = Executors.newSingleThreadExecutor();
    private static final java.util.Set<String> MODEL_FILES = new java.util.HashSet<>(java.util.Arrays.asList(
        "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt", "config.json"));

    /** This device's Firebase token and message key, for registering with Communicator. */
    @PluginMethod
    public void pushRegistration(PluginCall call) {
        if (FirebaseApp.getApps(getContext()).isEmpty()) {
            call.reject("push unavailable", "unavailable");
            return;
        }
        FirebaseMessaging.getInstance().getToken().addOnCompleteListener(task -> {
            if (!task.isSuccessful() || task.getResult() == null) {
                call.reject("no push token", "no_token", task.getException());
                return;
            }
            String token = task.getResult();
            JSObject result = new JSObject()
                .put("transport", "fcm")
                .put("token", token)
                .put("key", Store.pushKeyText(getContext()));
            String previous = Store.swapToken(getContext(), token);
            if (previous != null) result.put("previousToken", previous);
            call.resolve(result);
        });
    }

    /** What notifications need while the app is closed: the language, Communicator's address and the sources' names. */
    @PluginMethod
    public void configure(PluginCall call) {
        JSArray sources = call.getArray("sources");
        Store.configure(getContext(), call.getString("locale"), call.getString("communicator"), sources == null ? null : (JSONArray) sources);
        Store.configureUploads(getContext(), call.getString("site"), call.getString("appToken"));
        if (call.hasOption("localOnly")) {
            Store.setLocalOnly(getContext(), Boolean.TRUE.equals(call.getBoolean("localOnly", false)));
            PrepareWorker.schedule(getContext());
        }
        if (call.hasOption("filesOnPhone")) Store.setFilesOnPhone(getContext(), Boolean.TRUE.equals(call.getBoolean("filesOnPhone", false)));
        call.resolve();
    }

    /**
     * This install's usage id (Usage.settle): the one the page counted opens under before
     * this build counted them itself ({install}), or a new one. {install}.
     */
    @PluginMethod
    public void usage(PluginCall call) {
        call.resolve(new JSObject().put("install", Usage.settle(getContext(), call.getString("install"))));
    }

    /** The message a notification tap opened the app on, once. */
    @PluginMethod
    public void takeOpened(PluginCall call) {
        JSObject result = new JSObject();
        if (pendingOpen != null) result.put("id", pendingOpen);
        if (pendingLink != null) result.put("link", pendingLink);
        pendingOpen = null;
        pendingLink = null;
        call.resolve(result);
    }

    static void pushed() {
        IvritNativePlugin plugin = current;
        if (plugin != null) plugin.notifyListeners("push", new JSObject());
    }

    static void tokenChanged() {
        IvritNativePlugin plugin = current;
        if (plugin != null) plugin.notifyListeners("pushToken", new JSObject(), true);
    }

    // --- the Google account ------------------------------------------------

    /** A Google ID token for clientId (the app's web OAuth client): silent if possible, the account picker if interactive. */
    @PluginMethod
    public void googleIdToken(PluginCall call) {
        String clientId = call.getString("clientId");
        if (clientId == null || clientId.isEmpty()) {
            call.reject("no client id", "no_client_id");
            return;
        }
        GoogleAccount.idToken(getActivity(), clientId, Boolean.TRUE.equals(call.getBoolean("interactive", false)), new GoogleAccount.Result() {
            @Override
            public void ok(String idToken, String email, String name) {
                call.resolve(new JSObject().put("idToken", idToken).put("email", email).put("name", name));
            }

            @Override
            public void error(String code, String message) {
                call.reject(message, code);
            }
        });
    }

    // --- Google Drive, for transcripts ---------------------------------------

    /**
     * Access to the user's Drive (DriveAccess): Google's screen if not granted yet,
     * otherwise at once. Resolves with {code}, for the server (POST /auth/drive).
     */
    @PluginMethod
    public void authorizeDrive(PluginCall call) {
        String clientId = call.getString("clientId");
        if (clientId == null || clientId.isEmpty()) {
            call.reject("no client id", "no_client_id");
            return;
        }
        if (pendingDrive != null) pendingDrive.reject("superseded", "cancelled");
        pendingDrive = call;
        Identity.getAuthorizationClient(getActivity())
            .authorize(DriveAccess.request(clientId, call.getString("email", "")))
            .addOnSuccessListener(result -> {
                if (result.hasResolution() && result.getPendingIntent() != null) {
                    driveConsent.launch(new IntentSenderRequest.Builder(result.getPendingIntent().getIntentSender()).build());
                } else {
                    driveAuthorized(result);
                }
            })
            .addOnFailureListener(e -> {
                PluginCall pending = pendingDrive;
                pendingDrive = null;
                if (pending != null) pending.reject(String.valueOf(e.getMessage()), "failed");
            });
    }

    private void driveConsented(ActivityResult consent) {
        if (pendingDrive == null) return;
        if (consent.getResultCode() != Activity.RESULT_OK) {
            PluginCall pending = pendingDrive;
            pendingDrive = null;
            pending.reject("cancelled", "cancelled");
            return;
        }
        try {
            driveAuthorized(Identity.getAuthorizationClient(getActivity()).getAuthorizationResultFromIntent(consent.getData()));
        } catch (Exception e) {
            PluginCall pending = pendingDrive;
            pendingDrive = null;
            pending.reject(String.valueOf(e.getMessage()), "failed");
        }
    }

    private void driveAuthorized(AuthorizationResult result) {
        PluginCall pending = pendingDrive;
        pendingDrive = null;
        if (pending == null) return;
        String code = result.getServerAuthCode();
        if (code == null || code.isEmpty()) pending.reject("no code", "failed");
        else pending.resolve(new JSObject().put("code", code));
    }

    @PluginMethod
    public void forgetGoogle(PluginCall call) {
        GoogleAccount.forget(getActivity());
        call.resolve();
    }

    // --- transcription in the background -----------------------------------

    /**
     * Hands a shared file to a TranscribeWorker: uploaded to Eliezer (base) with
     * the Google token, then watched until its transcript is ready. uploadId is the
     * page's id for it, which makes a re-enqueue (say, with a fresher token) the
     * same upload.
     */
    @PluginMethod
    public void enqueueTranscription(PluginCall call) {
        String id = call.getString("id", "");
        String uploadId = call.getString("uploadId", "");
        String base = call.getString("base", "");
        String token = call.getString("token", "");
        if (Shares.find(getContext(), id) == null || uploadId.isEmpty() || !base.startsWith("https://") || token.isEmpty()) {
            call.reject("cannot enqueue", "bad_request");
            return;
        }
        Shares.markUpload(getContext(), id, uploadId);
        TranscribeWorker.enqueue(getContext(), id, base, token, uploadId, call.getString("origin", ""), call.getString("title", ""));
        call.resolve();
    }

    /**
     * A shared recording too long for a clip, into the app's own transcription
     * (FileUploadWorker): uploaded in the background to base (this site), signed in by
     * the web view's cookie, into My files.
     */
    @PluginMethod
    public void uploadToTranscribe(PluginCall call) {
        String id = call.getString("id", "");
        String base = call.getString("base", "");
        if (Shares.find(getContext(), id) == null || !base.startsWith("https://")) {
            call.reject("cannot upload", "bad_request");
            return;
        }
        // The web view's cookie, on disk before a worker in another moment reads it.
        android.webkit.CookieManager.getInstance().flush();
        FileUploadWorker.enqueue(getContext(), id, base, call.getString("language", "he"), Boolean.TRUE.equals(call.getBoolean("saveAudio", true)));
        call.resolve();
    }

    /** From FileUploadWorker: queued, failed (with the server's reason), or signin. */
    static void fileUpload(String shareId, String state, String error) {
        IvritNativePlugin plugin = current;
        if (plugin == null) return;
        JSObject data = new JSObject().put("id", shareId).put("state", state);
        if (error != null) data.put("error", error);
        plugin.notifyListeners("fileUpload", data, true);
    }

    /** From TranscribeWorker: queued, done, failed (with error), or signin (token ran out). */
    static void transcription(String uploadId, String state, String error) {
        IvritNativePlugin plugin = current;
        if (plugin == null) return;
        JSObject data = new JSObject().put("uploadId", uploadId).put("state", state);
        if (error != null) data.put("error", error);
        plugin.notifyListeners("transcription", data, true);
    }

    // --- watched folders ---------------------------------------------------

    /** The watched folders and how each is doing (Watches). */
    @PluginMethod
    public void watches(PluginCall call) {
        call.resolve(new JSObject().put("watches", Watches.forPage(getContext())));
    }

    /**
     * Watch a folder: Android's folder picker (the app keeps access to that folder
     * only), then {folder, folderName, language, minSeconds, maxSeconds, wifiOnly, where,
     * since (ms: the files already there changed after this are taken too; 0, all)}.
     * Resolves with the watch; rejects "cancelled" if no folder was chosen.
     */
    @PluginMethod
    public void addWatch(PluginCall call) {
        if (pendingWatch != null) pendingWatch.reject("superseded", "cancelled");
        if (pendingFilesFolder != null) pendingFilesFolder.reject("superseded", "cancelled");
        pendingFilesFolder = null;
        pendingWatch = call;
        folderPicker.launch(null);
    }

    private void folderPicked(Uri tree) {
        if (pendingFilesFolder != null) {
            filesFolderPicked(tree);
            return;
        }
        PluginCall call = pendingWatch;
        pendingWatch = null;
        if (call == null) return;
        if (tree == null) {
            call.reject("cancelled", "cancelled");
            return;
        }
        try {
            getContext().getContentResolver().takePersistableUriPermission(tree, Intent.FLAG_GRANT_READ_URI_PERMISSION);
        } catch (SecurityException e) {
            call.reject("no access", "failed");
            return;
        }
        Watches.Watch watch = new Watches.Watch();
        watch.tree = tree.toString();
        watch.label = folderLabel(tree);
        applyWatchOptions(watch, call);
        watch = Watches.add(getContext(), watch);
        FolderWatchWorker.schedule(getContext());
        FolderWatchWorker.checkNow(getContext());
        call.resolve(new JSObject().put("watch", watch.forPage(getContext())));
    }

    private String folderLabel(Uri tree) {
        Uri doc = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree));
        try (Cursor c = getContext().getContentResolver().query(doc, new String[] { DocumentsContract.Document.COLUMN_DISPLAY_NAME }, null, null, null)) {
            if (c != null && c.moveToFirst() && !c.isNull(0)) return c.getString(0);
        } catch (Exception ignored) {
            // Fall back to the id's last part.
        }
        String id = DocumentsContract.getTreeDocumentId(tree);
        return id.substring(id.lastIndexOf(':') + 1);
    }

    private static void applyWatchOptions(Watches.Watch w, PluginCall call) {
        if (call.hasOption("folder")) w.folder = call.getString("folder", "");
        if (call.hasOption("folderName")) w.folderName = call.getString("folderName", "");
        if (call.hasOption("language")) w.language = call.getString("language", "he");
        if (call.hasOption("minSeconds")) w.minSeconds = Math.max(0, call.getInt("minSeconds", 5));
        if (call.hasOption("maxSeconds")) w.maxSeconds = Math.max(0, call.getInt("maxSeconds", 0));
        if (call.hasOption("wifiOnly")) w.wifiOnly = Boolean.TRUE.equals(call.getBoolean("wifiOnly", false));
        if (call.hasOption("chargingOnly")) w.chargingOnly = Boolean.TRUE.equals(call.getBoolean("chargingOnly", true));
        if (call.hasOption("paused")) w.paused = Boolean.TRUE.equals(call.getBoolean("paused", false));
        if (call.hasOption("where")) w.where = Watches.where(call.getString("where", Watches.AUTO));
        if (call.hasOption("since")) w.since = Math.max(0, call.getDouble("since", 0.0).longValue());
        if (w.folder == null) w.folder = "";
        if (w.folderName == null) w.folderName = "";
    }

    /** Change a watch: {id, and any of the options addWatch takes, and paused}. */
    @PluginMethod
    public void updateWatch(PluginCall call) {
        Watches.Watch watch = Watches.update(getContext(), call.getString("id", ""), w -> applyWatchOptions(w, call));
        if (watch == null) {
            call.reject("not found", "not_found");
            return;
        }
        if (!watch.paused) FolderWatchWorker.checkNow(getContext());
        call.resolve(new JSObject().put("watch", watch.forPage(getContext())));
    }

    /** Stop watching a folder, giving back the access to it. */
    @PluginMethod
    public void removeWatch(PluginCall call) {
        Watches.Watch watch = Watches.find(getContext(), call.getString("id", ""));
        if (watch != null) {
            // The folder's access is given back only when no other watch reads it.
            boolean shared = false;
            for (Watches.Watch other : Watches.all(getContext())) {
                if (!other.id.equals(watch.id) && watch.tree.equals(other.tree)) shared = true;
            }
            if (!shared) {
                try {
                    getContext().getContentResolver().releasePersistableUriPermission(Uri.parse(watch.tree), Intent.FLAG_GRANT_READ_URI_PERMISSION);
                } catch (SecurityException ignored) {
                    // Already gone.
                }
            }
            // Its files waiting to be sent or transcribed go with it.
            androidx.work.WorkManager.getInstance(getContext()).cancelAllWorkByTag("watch:" + watch.id);
            Watches.remove(getContext(), watch.id);
            FolderWatchWorker.schedule(getContext());
        }
        call.resolve();
    }

    // --- transcribing on the phone (LocalTranscribeWorker) -----------------------

    /** What the page last heard of each recording on its way, so My files can show them. */
    private static final java.util.Map<String, JSObject> local = new java.util.concurrent.ConcurrentHashMap<>();

    /**
     * The benchmark (Benchmark): ivrit.ai's recording transcribed with Turbo as a
     * recording is, timed and not saved; {key}, its progress and result in "benchmark".
     */
    @PluginMethod
    public void benchmark(PluginCall call) {
        Context context = getContext();
        if (!Turbo.supported(context)) {
            call.reject("this phone cannot run the Turbo model", "unsupported");
            return;
        }
        String key = "bench-" + java.util.UUID.randomUUID();
        LocalTranscribeWorker.enqueue(context, LocalTranscribeWorker
            .input("benchmark", key, "", context.getString(R.string.benchmark_title), "audio/flac", "", false, "benchmark").build());
        call.resolve(new JSObject().put("key", key));
    }

    /** For the test on phones of other makes (androidTest TrialOnPhones): each benchmark event, as the page gets it. */
    static volatile java.util.function.Consumer<JSObject> watcher;

    /** From LocalTranscribeWorker: a benchmark's phase (as localTranscription's), and its result once done. */
    static void benchmark(String key, String phase, double fraction, org.json.JSONObject result, String error) {
        JSObject data = new JSObject().put("key", key).put("phase", phase).put("fraction", fraction);
        if (error != null) data.put("transcribing".equals(phase) ? "secondsLeft" : "error", error);
        if (result != null) {
            try {
                data.put("result", new JSObject(result.toString()));
            } catch (org.json.JSONException ignored) {
                // Only the result is lost; the page says it failed.
            }
        }
        IvritNativePlugin plugin = current;
        if (plugin != null) plugin.notifyListeners("benchmark", data, true);
        java.util.function.Consumer<JSObject> w = watcher;
        if (w != null) w.accept(data);
    }

    /**
     * Google Play's word for a request from this app ({requestHash, cloudProjectNumber}:
     * Play Integrity's standard request, its hash the caller's, as the site checks it):
     * {token}, decoded and checked by the site. Rejects where Play cannot vouch (no Play
     * services, the project not linked).
     */
    @PluginMethod
    public void integrityToken(PluginCall call) {
        String hash = call.getString("requestHash");
        Long project = call.getLong("cloudProjectNumber");
        if (hash == null || project == null || project <= 0) {
            call.reject("requestHash and cloudProjectNumber are needed", "bad_request");
            return;
        }
        com.google.android.play.core.integrity.StandardIntegrityManager manager =
            com.google.android.play.core.integrity.IntegrityManagerFactory.createStandard(getContext());
        manager.prepareIntegrityToken(com.google.android.play.core.integrity.StandardIntegrityManager.PrepareIntegrityTokenRequest
                .builder().setCloudProjectNumber(project).build())
            .addOnSuccessListener(provider -> provider.request(
                    com.google.android.play.core.integrity.StandardIntegrityManager.StandardIntegrityTokenRequest
                        .builder().setRequestHash(hash).build())
                .addOnSuccessListener(token -> call.resolve(new JSObject().put("token", token.token())))
                .addOnFailureListener(e -> call.reject(String.valueOf(e.getMessage()), "unavailable")))
            .addOnFailureListener(e -> call.reject(String.valueOf(e.getMessage()), "unavailable"));
    }

    /** Text (a link with it) to another app, through the share sheet: {title, text}. */
    @PluginMethod
    public void shareText(PluginCall call) {
        Intent send = new Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, call.getString("text", ""));
        String title = call.getString("title");
        if (title != null) send.putExtra(Intent.EXTRA_SUBJECT, title);
        Intent chooser = Intent.createChooser(send, title);
        chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        getContext().startActivity(chooser);
        call.resolve();
    }

    /** A shared recording, transcribed on the phone: {id, folder, saveAudio, origin}. */
    @PluginMethod
    public void transcribeShared(PluginCall call) {
        Shares.Entry entry = Shares.find(getContext(), call.getString("id", ""));
        if (entry == null) {
            call.reject("not found", "not_found");
            return;
        }
        LocalTranscribeWorker.enqueue(getContext(), LocalTranscribeWorker
            .input("share", "share-" + entry.id, entry.file.getAbsolutePath(), entry.name, entry.type,
                call.getString("folder", ""), Boolean.TRUE.equals(call.getBoolean("saveAudio", true)),
                call.getString("origin", entry.origin.isEmpty() ? "app" : entry.origin))
            .putString("shareId", entry.id)
            .build());
        call.resolve(new JSObject().put("key", "share-" + entry.id));
    }

    // A file picked in the app, handed over in pieces (the page cannot pass a file
    // otherwise), then transcribed on the phone in the background.
    private java.io.File staged(String id) {
        if (id == null || !id.matches("[0-9a-f-]{36}")) return null;
        java.io.File dir = new java.io.File(getContext().getCacheDir(), "staged");
        //noinspection ResultOfMethodCallIgnored
        dir.mkdirs();
        return new java.io.File(dir, id);
    }

    @PluginMethod
    public void stageFile(PluginCall call) {
        String id = java.util.UUID.randomUUID().toString();
        try {
            //noinspection ResultOfMethodCallIgnored
            staged(id).createNewFile();
        } catch (java.io.IOException e) {
            call.reject("no room", "io");
            return;
        }
        call.resolve(new JSObject().put("id", id));
    }

    /** {id, data: base64} appended. */
    @PluginMethod
    public void appendStaged(PluginCall call) {
        java.io.File file = staged(call.getString("id"));
        String data = call.getString("data", "");
        if (file == null || !file.isFile()) {
            call.reject("not found", "not_found");
            return;
        }
        try (java.io.FileOutputStream out = new java.io.FileOutputStream(file, true)) {
            out.write(android.util.Base64.decode(data, android.util.Base64.DEFAULT));
            call.resolve();
        } catch (Exception e) {
            call.reject("could not write", "io");
        }
    }

    @PluginMethod
    public void discardStaged(PluginCall call) {
        java.io.File file = staged(call.getString("id"));
        //noinspection ResultOfMethodCallIgnored
        if (file != null) file.delete();
        call.resolve();
    }

    /**
     * {id, name, type}: the staged file, saved where the user keeps downloads (a
     * web page's download does nothing in the app): into Downloads, or, before
     * Android 10, offered to other apps. Answers {saved: "downloads" | "shared"}.
     */
    @PluginMethod
    public void saveStaged(PluginCall call) {
        java.io.File file = staged(call.getString("id"));
        if (file == null || !file.isFile()) {
            call.reject("not found", "not_found");
            return;
        }
        String name = Downloads.safeName(call.getString("name", "file"));
        String type = call.getString("type", "application/octet-stream");
        if (!Downloads.available()) {
            java.io.File named = new java.io.File(file.getParentFile(), "out-" + name);
            if (named.exists() || !file.renameTo(named)) named = file;
            Uri uri = FileProvider.getUriForFile(getContext(), getContext().getPackageName() + ".fileprovider", named);
            Intent send = new Intent(Intent.ACTION_SEND).setType(type).putExtra(Intent.EXTRA_STREAM, uri).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            getActivity().startActivity(Intent.createChooser(send, name));
            call.resolve(new JSObject().put("saved", "shared"));
            return;
        }
        SAVES.execute(() -> {
            try (InputStream in = new FileInputStream(file)) {
                Downloads.save(getContext(), name, type, in);
                call.resolve(new JSObject().put("saved", "downloads"));
            } catch (Exception e) {
                call.reject("could not save", "io");
            } finally {
                //noinspection ResultOfMethodCallIgnored
                file.delete();
            }
        });
    }

    /** {id, name, type, folder, saveAudio, origin}: the staged file, transcribed on the phone. */
    @PluginMethod
    public void transcribeStaged(PluginCall call) {
        java.io.File file = staged(call.getString("id"));
        if (file == null || !file.isFile()) {
            call.reject("not found", "not_found");
            return;
        }
        String key = "staged-" + call.getString("id");
        LocalTranscribeWorker.enqueue(getContext(), LocalTranscribeWorker
            .input("staged", key, file.getAbsolutePath(), call.getString("name", "recording"), call.getString("type", ""),
                call.getString("folder", ""), Boolean.TRUE.equals(call.getBoolean("saveAudio", true)), call.getString("origin", "upload"))
            .build());
        call.resolve(new JSObject().put("key", key));
    }

    /** The recordings on their way, as last reported. */
    @PluginMethod
    public void localTranscriptions(PluginCall call) {
        JSArray list = new JSArray();
        for (JSObject o : local.values()) list.put(o);
        call.resolve(new JSObject().put("items", list));
    }

    /** From LocalTranscribeWorker: queued, model, transcribing, saving, done or failed. */
    static void localTranscription(String key, String name, String folder, String phase, double fraction, String resultsId, String extra) {
        if (key == null) return;
        JSObject data = new JSObject()
            .put("key", key)
            .put("name", name)
            .put("folder", folder == null ? "" : folder)
            .put("phase", phase)
            .put("fraction", fraction);
        if (resultsId != null) data.put("resultsId", resultsId);
        if (extra != null) data.put("transcribing".equals(phase) ? "secondsLeft" : "error", extra);
        if ("done".equals(phase) || "failed".equals(phase)) local.remove(key);
        else local.put(key, data);
        IvritNativePlugin plugin = current;
        if (plugin != null) plugin.notifyListeners("localTranscription", data, true);
    }

    /** From the workers: a watch's state changed. */
    static void watchChanged(String watchId) {
        IvritNativePlugin plugin = current;
        if (plugin != null) plugin.notifyListeners("watch", new JSObject().put("id", watchId));
    }

    // --- shared files ------------------------------------------------------

    private static final ExecutorService UPLOADS = Executors.newSingleThreadExecutor();
    private static final ExecutorService SAVES = Executors.newSingleThreadExecutor();

    /**
     * Sends a shared file to url as the request body, with its type, its name in
     * X-Filename and the given bearer token: Eliezer's POST /app/v1/jobs. Native, so
     * the file never crosses into the page. Resolves with the HTTP status and body.
     */
    @PluginMethod
    public void uploadShared(PluginCall call) {
        Shares.Entry entry = Shares.find(getContext(), call.getString("id", ""));
        String url = call.getString("url");
        if (entry == null || url == null || !url.startsWith("https://")) {
            call.reject("nothing to upload", "not_found");
            return;
        }
        String token = call.getString("token", "");
        UPLOADS.execute(() -> {
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(url).openConnection();
                connection.setRequestMethod("POST");
                connection.setDoOutput(true);
                connection.setConnectTimeout(15000);
                connection.setReadTimeout(60000);
                connection.setFixedLengthStreamingMode(entry.file.length());
                connection.setRequestProperty("Content-Type", entry.type);
                connection.setRequestProperty("X-Filename", URLEncoder.encode(entry.name, "UTF-8").replace("+", "%20"));
                connection.setRequestProperty("Authorization", "Bearer " + token);
                try (InputStream in = new FileInputStream(entry.file); OutputStream out = connection.getOutputStream()) {
                    byte[] buffer = new byte[64 * 1024];
                    for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
                }
                int status = connection.getResponseCode();
                InputStream body = status < 400 ? connection.getInputStream() : connection.getErrorStream();
                String text = "";
                if (body != null) {
                    try (InputStream in = body) {
                        text = new String(readAll(in), StandardCharsets.UTF_8);
                    }
                }
                call.resolve(new JSObject().put("status", status).put("body", text));
            } catch (Exception e) {
                call.reject(String.valueOf(e.getMessage()), "network");
            } finally {
                if (connection != null) connection.disconnect();
            }
        });
    }

    private static byte[] readAll(InputStream in) throws java.io.IOException {
        java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
        byte[] buffer = new byte[8192];
        for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
        return out.toByteArray();
    }

    @PluginMethod
    public void sharedFiles(PluginCall call) {
        call.resolve(new JSObject().put("files", Shares.list(getContext())));
    }

    @PluginMethod
    public void discardShared(PluginCall call) {
        Shares.discard(getContext(), call.getString("id", ""));
        call.resolve();
    }

    /** Offers a shared file to other apps (transcribe.ivrit.ai's, typically), leaving this one out. */
    @PluginMethod
    public void shareOn(PluginCall call) {
        Shares.Entry entry = Shares.find(getContext(), call.getString("id", ""));
        if (entry == null) {
            call.reject("not found", "not_found");
            return;
        }
        Uri uri = FileProvider.getUriForFile(getContext(), getContext().getPackageName() + ".fileprovider", entry.file);
        Intent send = new Intent(Intent.ACTION_SEND)
            .setType(entry.type)
            .putExtra(Intent.EXTRA_STREAM, uri)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        Intent chooser = Intent.createChooser(send, call.getString("title", null));
        chooser.putExtra(Intent.EXTRA_EXCLUDE_COMPONENTS, new ComponentName[] { new ComponentName(getContext(), MainActivity.class) });
        getActivity().startActivity(chooser);
        call.resolve();
    }

    // --- My files on the phone (PhoneFiles) ---------------------------------------

    /** Transcripts the phone made while My files is kept on it, waiting for the page: {items: [{key, meta, size}]}. */
    @PluginMethod
    public void phoneResults(PluginCall call) {
        try {
            call.resolve(new JSObject().put("items", new JSArray(PhoneFiles.waiting(getContext()).toString())));
        } catch (org.json.JSONException e) {
            call.reject("unreadable", "io");
        }
    }

    /** {key, part: "results" | "audio", offset, length}: a piece of it, as base64 ({data}); short at its end. */
    @PluginMethod
    public void readPhoneResult(PluginCall call) {
        int length = Math.min(4 << 20, Math.max(0, call.getInt("length", 4 << 20)));
        long offset = Math.max(0, call.getDouble("offset", 0.0).longValue());
        SAVES.execute(() -> {
            try {
                byte[] piece = PhoneFiles.read(getContext(), call.getString("key"), call.getString("part", ""), offset, length);
                if (piece == null) call.reject("not found", "not_found");
                else call.resolve(new JSObject().put("data", android.util.Base64.encodeToString(piece, android.util.Base64.NO_WRAP)));
            } catch (Exception e) {
                call.reject("could not read", "io");
            }
        });
    }

    /** {key}: taken into My files, let go. */
    @PluginMethod
    public void dropPhoneResult(PluginCall call) {
        PhoneFiles.drop(getContext(), call.getString("key"));
        call.resolve();
    }

    /** The folder each transcript is also copied into: {name ("" where none), writable}. */
    @PluginMethod
    public void filesFolder(PluginCall call) {
        call.resolve(new JSObject()
            .put("name", Store.filesFolder(getContext()).isEmpty() ? "" : Store.filesFolderName(getContext()))
            .put("writable", PhoneFiles.writable(getContext())));
    }

    /** Android's folder picker, for that folder: {name}; rejects "cancelled" if none was chosen. */
    @PluginMethod
    public void chooseFilesFolder(PluginCall call) {
        if (pendingFilesFolder != null) pendingFilesFolder.reject("superseded", "cancelled");
        if (pendingWatch != null) pendingWatch.reject("superseded", "cancelled");
        pendingWatch = null;
        pendingFilesFolder = call;
        folderPicker.launch(null);
    }

    private void filesFolderPicked(Uri tree) {
        PluginCall call = pendingFilesFolder;
        pendingFilesFolder = null;
        if (tree == null) {
            call.reject("cancelled", "cancelled");
            return;
        }
        try {
            String name = folderLabel(tree);
            PhoneFiles.choose(getContext(), tree, name);
            call.resolve(new JSObject().put("name", name));
        } catch (SecurityException e) {
            call.reject("no access", "failed");
        }
    }

    /** No more copies into the folder; the app's access to it is given back. */
    @PluginMethod
    public void forgetFilesFolder(PluginCall call) {
        PhoneFiles.forget(getContext());
        call.resolve();
    }

    /** {id, name, type}: a staged file (stageFile) into the folder, then let go. Rejects "no_folder" or "io". */
    @PluginMethod
    public void copyToFilesFolder(PluginCall call) {
        java.io.File file = staged(call.getString("id"));
        if (file == null || !file.isFile()) {
            call.reject("not found", "not_found");
            return;
        }
        if (!PhoneFiles.writable(getContext())) {
            //noinspection ResultOfMethodCallIgnored
            file.delete();
            call.reject("no folder", "no_folder");
            return;
        }
        SAVES.execute(() -> {
            try (InputStream in = new FileInputStream(file)) {
                PhoneFiles.file(getContext(), call.getString("name", "file"), call.getString("type", "application/octet-stream"), in);
                call.resolve();
            } catch (Exception e) {
                call.reject("could not write", "io");
            } finally {
                //noinspection ResultOfMethodCallIgnored
                file.delete();
            }
        });
    }
}
