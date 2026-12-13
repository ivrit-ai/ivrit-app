package ai.ivrit.app;

import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.util.Log;
import androidx.core.content.pm.PackageInfoCompat;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Pattern;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * The app's usage, for ivrit.ai to see how the app is used (server/usage.py): when it
 * opens (a start, or a return after half an hour away), and each notification shown
 * and tapped: which one, never what it says. Kept here until the app's site has it,
 * sent with the app's session when signed in (Store.appToken), under a random id of
 * this install. The page settles that id (settle): an install keeps the one its page
 * counted opens under before this build, and nothing is sent until then.
 */
final class Usage {
    private Usage() {}

    static final String OPEN = "open";
    static final String SHOWN = "notification_shown";
    static final String TAPPED = "notification_tapped";
    /** On a notification's intent: which notification it was, counted when tapped. */
    static final String EXTRA_NOTIFICATION = "ai.ivrit.app.USAGE_NOTIFICATION";

    private static final String TAG = "IvritUsage";
    private static final long VISIT_GAP_MS = 30 * 60 * 1000;
    private static final int MAX_KEPT = 500;
    private static final int MAX_SENT = 200; // the server's limit a report
    private static final Pattern INSTALL_ID = Pattern.compile("^[A-Za-z0-9-]{8,64}$");
    private static final ExecutorService SENDER = Executors.newSingleThreadExecutor();

    // This run's visits: none yet (the next resume is a start), or away since then.
    private static boolean seen;
    private static long awaySince;

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("ivrit_usage", Context.MODE_PRIVATE);
    }

    /** The app is on screen: an open, if it is a start or a return after half an hour. */
    static void resumed(Context context) {
        long now = System.currentTimeMillis();
        if (!seen || now - awaySince >= VISIT_GAP_MS) record(context, OPEN, null);
        seen = true;
    }

    static void paused() {
        awaySince = System.currentTimeMillis();
    }

    static synchronized void record(Context context, String kind, String notification) {
        try {
            JSONArray kept = new JSONArray(prefs(context).getString("events", "[]"));
            JSONObject event = new JSONObject().put("kind", kind).put("at", System.currentTimeMillis());
            if (notification != null) event.put("notification", notification);
            kept.put(event);
            // Long unsent (no network for weeks): the oldest go first.
            while (kept.length() > MAX_KEPT) kept.remove(0);
            prefs(context).edit().putString("events", kept.toString()).apply();
        } catch (Exception e) {
            Log.w(TAG, "could not keep an event", e);
            return;
        }
        send(context);
    }

    /** This install's id: the one it has, else the page's (fromPage), else a new one. */
    static synchronized String settle(Context context, String fromPage) {
        String id = prefs(context).getString("install", null);
        if (id == null) {
            id = fromPage != null && INSTALL_ID.matcher(fromPage).matches() ? fromPage : UUID.randomUUID().toString();
            prefs(context).edit().putString("install", id).apply();
        }
        send(context);
        return id;
    }

    private static void send(Context context) {
        Context app = context.getApplicationContext();
        SENDER.execute(() -> {
            while (sendSome(app)) {
                // Until all is sent, or the site cannot be reached.
            }
        });
    }

    /** One report of what is kept: true if it was taken and more is left. */
    private static boolean sendSome(Context context) {
        String install;
        JSONArray events = new JSONArray();
        synchronized (Usage.class) {
            install = prefs(context).getString("install", null);
            if (install == null) return false;
            try {
                JSONArray kept = new JSONArray(prefs(context).getString("events", "[]"));
                for (int i = 0; i < kept.length() && i < MAX_SENT; i++) events.put(kept.get(i));
            } catch (Exception e) {
                prefs(context).edit().remove("events").apply();
                return false;
            }
        }
        if (events.length() == 0) return false;
        HttpURLConnection connection = null;
        int status;
        try {
            JSONObject body = new JSONObject()
                .put("install", install)
                .put("platform", "android")
                .put("version", version(context))
                .put("events", events);
            connection = (HttpURLConnection) new URL(Store.site(context) + "/usage").openConnection();
            connection.setRequestMethod("POST");
            connection.setConnectTimeout(8000);
            connection.setReadTimeout(8000);
            connection.setDoOutput(true);
            connection.setRequestProperty("content-type", "application/json");
            String token = Store.appToken(context);
            if (!token.isEmpty()) connection.setRequestProperty("authorization", "Bearer " + token);
            try (OutputStream out = connection.getOutputStream()) {
                out.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            status = connection.getResponseCode();
        } catch (Exception e) {
            // Offline: kept for the next time.
            return false;
        } finally {
            if (connection != null) connection.disconnect();
        }
        // Taken (2xx), or refused as no report at all (400, which sending again would not change).
        if (status / 100 != 2 && status != 400) return false;
        synchronized (Usage.class) {
            try {
                JSONArray kept = new JSONArray(prefs(context).getString("events", "[]"));
                JSONArray left = new JSONArray();
                for (int i = events.length(); i < kept.length(); i++) left.put(kept.get(i));
                prefs(context).edit().putString("events", left.toString()).apply();
                return left.length() > 0;
            } catch (Exception e) {
                prefs(context).edit().remove("events").apply();
                return false;
            }
        }
    }

    private static String version(Context context) {
        try {
            PackageInfo info = context.getPackageManager().getPackageInfo(context.getPackageName(), 0);
            return info.versionName + " (" + PackageInfoCompat.getLongVersionCode(info) + ")";
        } catch (Exception e) {
            return null;
        }
    }
}
