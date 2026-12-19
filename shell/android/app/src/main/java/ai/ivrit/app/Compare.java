package ai.ivrit.app;

import android.content.Context;
import android.os.Build;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Short recordings Turbo transcribed, transcribed by the zipformer too, to see how far
 * apart the two models are (LocalTranscribeWorker.compare; the site's server/compare.py).
 * How short is the site's to say (GET /compare/settings: admins set it; 0 for none),
 * asked before each one and remembered for when the site cannot be reached. What
 * goes back (POST /compare) is numbers only: the words stay on the phone, and the
 * transcript keeps the same number ("made": compareWer) for a later request to donate
 * the recordings that set them far apart.
 */
final class Compare {
    private Compare() {}

    /** The longest the site may ask for (server/compare.py's MAX_SECONDS): longer ones never ask. */
    static final int MAX_SECONDS = 600;

    /** The zipformer's name in reports and in "made". */
    static final String OTHER_MODEL = "ivrit-ai/zipformer2-66m-streaming-he";

    /** Recordings up to this long are compared (0: none), as the site last said. */
    static int seconds(Context context) {
        HttpURLConnection connection = null;
        try {
            connection = (HttpURLConnection) new URL(Store.site(context) + "/compare/settings").openConnection();
            connection.setConnectTimeout(5000);
            connection.setReadTimeout(5000);
            if (connection.getResponseCode() == 200) {
                try (InputStream in = connection.getInputStream()) {
                    java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
                    byte[] buffer = new byte[1024];
                    for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
                    Store.setCompareSeconds(context, new JSONObject(out.toString("UTF-8")).getInt("seconds"));
                }
            }
        } catch (Exception ignored) {
            // The site out of reach: as it last said.
        } finally {
            if (connection != null) connection.disconnect();
        }
        return Store.compareSeconds(context);
    }

    /** A transcript's text, its segments' joined. */
    static String text(JSONArray segments) {
        StringBuilder text = new StringBuilder();
        for (int i = 0; i < segments.length(); i++) text.append(segments.optJSONObject(i).optString("text")).append(' ');
        return text.toString();
    }

    /** Words to compare, as the site's benchmark has them (server/bench.py): punctuation dropped, in order. */
    static List<String> words(String text) {
        List<String> out = new ArrayList<>();
        for (String word : text.replaceAll("[^\\p{L}\\p{N}_\\s]", " ").trim().split("\\s+")) {
            if (!word.isEmpty()) out.add(word);
        }
        return out;
    }

    /** Word-level edit distance: substitutions, deletions and insertions, each one. */
    static int edits(List<String> reference, List<String> hypothesis) {
        int[] previous = new int[hypothesis.size() + 1];
        int[] current = new int[hypothesis.size() + 1];
        for (int j = 0; j < previous.length; j++) previous[j] = j;
        for (int i = 1; i <= reference.size(); i++) {
            current[0] = i;
            for (int j = 1; j <= hypothesis.size(); j++) {
                int same = reference.get(i - 1).equals(hypothesis.get(j - 1)) ? 0 : 1;
                current[j] = Math.min(Math.min(previous[j] + 1, current[j - 1] + 1), previous[j - 1] + same);
            }
            int[] swap = previous;
            previous = current;
            current = swap;
        }
        return previous[hypothesis.size()];
    }

    /** The numbers to the site; only the report is lost if it cannot be sent. */
    static void report(Context context, JSONObject body) {
        HttpURLConnection connection = null;
        try {
            body.put("platform", "android")
                .put("device", Build.MANUFACTURER + " " + Build.MODEL)
                .put("soc", Build.VERSION.SDK_INT >= 31 ? (Build.SOC_MANUFACTURER + " " + Build.SOC_MODEL).trim() : "")
                .put("app", LocalTranscribeWorker.appVersion(context));
            connection = (HttpURLConnection) new URL(Store.site(context) + "/compare").openConnection();
            connection.setRequestMethod("POST");
            connection.setDoOutput(true);
            connection.setConnectTimeout(10000);
            connection.setReadTimeout(10000);
            connection.setRequestProperty("Content-Type", "application/json");
            try (OutputStream out = connection.getOutputStream()) {
                out.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            connection.getResponseCode();
        } catch (Exception ignored) {
            // Only the report is lost.
        } finally {
            if (connection != null) connection.disconnect();
        }
    }
}
