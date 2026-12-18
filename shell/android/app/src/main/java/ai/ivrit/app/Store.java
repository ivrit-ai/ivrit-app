package ai.ivrit.app;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Base64;
import java.security.SecureRandom;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * What the native side keeps between runs: this device's message key and push
 * token, and what the web app last told it (language, Communicator's address,
 * the sources' names), so a notification can be shown while the app is
 * closed.
 */
final class Store {
    private Store() {}

    static final String DEFAULT_COMMUNICATOR = "https://communicator.ivrit.ai";
    private static final int B64URL = Base64.URL_SAFE | Base64.NO_PADDING | Base64.NO_WRAP;

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("ivrit", Context.MODE_PRIVATE);
    }

    /** The AES-256 key messages to this device are sealed with, made once. */
    static synchronized byte[] pushKey(Context context) {
        String saved = prefs(context).getString("push_key", null);
        if (saved != null) return Base64.decode(saved, B64URL);
        byte[] key = new byte[32];
        new SecureRandom().nextBytes(key);
        prefs(context).edit().putString("push_key", Base64.encodeToString(key, B64URL)).apply();
        return key;
    }

    static String pushKeyText(Context context) {
        return Base64.encodeToString(pushKey(context), B64URL);
    }

    /** Remembers the current push token; returns the one it replaces, if any. */
    static synchronized String swapToken(Context context, String token) {
        String previous = prefs(context).getString("push_token", null);
        prefs(context).edit().putString("push_token", token).apply();
        return previous == null || previous.equals(token) ? null : previous;
    }

    static void configure(Context context, String locale, String communicator, JSONArray sources) {
        SharedPreferences.Editor edit = prefs(context).edit();
        if (locale != null) edit.putString("locale", locale);
        if (communicator != null) edit.putString("communicator", communicator);
        if (sources != null) edit.putString("sources", sources.toString());
        edit.apply();
    }

    /** For watched folders: this app's site and the app's session, as the web app last said. */
    static void configureUploads(Context context, String site, String appToken) {
        SharedPreferences.Editor edit = prefs(context).edit();
        if (site != null && site.startsWith("https://")) edit.putString("site", site);
        if (appToken != null) edit.putString("app_token", appToken);
        edit.apply();
    }

    /** The user chose to transcribe on their devices only (the web app says so). */
    static void setLocalOnly(Context context, boolean on) {
        prefs(context).edit().putBoolean("local_only", on).apply();
    }

    static boolean localOnly(Context context) {
        return prefs(context).getBoolean("local_only", false);
    }

    /**
     * My files is kept on the phone (signed out, signed in without Drive, or by the
     * user's choice): what the phone transcribes stays here (PhoneFiles), not sent to
     * the site. Without a session it stays here whatever this says.
     */
    static void setFilesOnPhone(Context context, boolean on) {
        prefs(context).edit().putBoolean("files_on_phone", on).apply();
    }

    static boolean filesOnPhone(Context context) {
        return prefs(context).getBoolean("files_on_phone", false) || appToken(context).isEmpty();
    }

    /** The folder the user chose for a copy of each transcript (a tree URI, and its name), or "". */
    static void setFilesFolder(Context context, String tree, String name) {
        prefs(context).edit().putString("files_folder", tree).putString("files_folder_name", name).apply();
    }

    static String filesFolder(Context context) {
        return prefs(context).getString("files_folder", "");
    }

    static String filesFolderName(Context context) {
        return prefs(context).getString("files_folder_name", "");
    }

    /** Recordings up to this long are compared with the zipformer (Compare), as the site last said; 0: none. */
    static void setCompareSeconds(Context context, int seconds) {
        prefs(context).edit().putInt("compare_seconds", Math.max(0, seconds)).apply();
    }

    static int compareSeconds(Context context) {
        return prefs(context).getInt("compare_seconds", 60);
    }

    /** A recording was transcribed on this phone (PrepareWorker.relevant). */
    static void setUsedOnDevice(Context context) {
        prefs(context).edit().putBoolean("used_on_device", true).apply();
    }

    static boolean usedOnDevice(Context context) {
        return prefs(context).getBoolean("used_on_device", false);
    }

    /**
     * The Turbo model this phone transcribes recordings with: the size its memory
     * takes (Turbo.variant). The zipformer (once the default, and a choice)
     * transcribes only live, and recordings only where Turbo cannot run (Turbo.chosen).
     */
    /** On a charger now. */
    static boolean charging(Context context) {
        android.content.Intent battery = context.registerReceiver(null, new android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED));
        return battery != null && battery.getIntExtra(android.os.BatteryManager.EXTRA_PLUGGED, 0) != 0;
    }

    /** On Wi-Fi (an unmetered network) now. */
    static boolean unmetered(Context context) {
        android.net.ConnectivityManager cm = (android.net.ConnectivityManager) context.getSystemService(Context.CONNECTIVITY_SERVICE);
        return cm != null && cm.getActiveNetwork() != null && !cm.isActiveNetworkMetered();
    }

    static String onDeviceModel(Context context) {
        return Turbo.variant(context);
    }

    /** How Turbo decodes: ACCURATE (beam search where the GPU runs; Turbo.beams) or FAST (greedy). */
    static final String ACCURATE = "accurate";
    static final String FAST = "fast";

    static void setDecoding(Context context, String decoding) {
        prefs(context).edit().putString("turbo_decoding", decoding).apply();
    }

    static String decoding(Context context) {
        return FAST.equals(prefs(context).getString("turbo_decoding", ACCURATE)) ? FAST : ACCURATE;
    }

    /** Where the Turbo model runs: TurboGpu.AUTO, CPU or GPU. */
    static void setTurboProcessor(Context context, String processor) {
        prefs(context).edit().putString("turbo_processor", processor).apply();
    }

    /** The Lab's WebGPU trial ("webgpu", builds 264-272) is automatic now. */
    static String turboProcessor(Context context) {
        String processor = prefs(context).getString("turbo_processor", TurboGpu.AUTO);
        return java.util.Arrays.asList(TurboGpu.PROCESSORS).contains(processor) ? processor : TurboGpu.AUTO;
    }

    static String site(Context context) {
        return prefs(context).getString("site", "https://app.ivrit.ai");
    }

    static String appToken(Context context) {
        return prefs(context).getString("app_token", "");
    }

    static String communicator(Context context) {
        return prefs(context).getString("communicator", DEFAULT_COMMUNICATOR);
    }

    /** A source's name in the app's language, as the web app shows it. */
    static String sourceName(Context context, String sourceId, String fallback) {
        if (sourceId == null) return fallback;
        try {
            JSONArray sources = new JSONArray(prefs(context).getString("sources", "[]"));
            boolean hebrew = "he".equals(prefs(context).getString("locale", "he"));
            for (int i = 0; i < sources.length(); i++) {
                JSONObject source = sources.getJSONObject(i);
                if (!sourceId.equals(source.optString("id"))) continue;
                String he = source.optString("name_he", "");
                return hebrew && !he.isEmpty() ? he : source.optString("name", fallback);
            }
        } catch (Exception ignored) {
            // A damaged list only costs the localized name.
        }
        return fallback;
    }
}
