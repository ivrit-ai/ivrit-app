package ai.ivrit.app;

import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.provider.DocumentsContract;
import android.util.Log;
import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * My files on the phone, without Drive (signed out, signed in without Drive, or kept
 * on the phone by the user's choice: Store.filesOnPhone).
 *
 * A recording the phone transcribed (LocalTranscribeWorker) waits in the app's own
 * storage, files/phone-results/<key>/ (meta.json, results.json and, where kept, the
 * recording), until the page takes it into My files (IndexedDB, device.js) and lets
 * it go: the page cannot be written to with the app closed, the app's storage can.
 *
 * And a copy of each transcript, as text and as JSON with its words, times and
 * speakers, and its recording where kept, in a folder the user chose (Android's
 * folder picker; the app keeps access to that folder only), written as it is made:
 * the user's own copy, in a place they can see, that outlives the app.
 */
final class PhoneFiles {
    private static final String TAG = "IvritPhoneFiles";

    private PhoneFiles() {}

    private static File dir(Context context) {
        return new File(context.getFilesDir(), "phone-results");
    }

    private static File dir(Context context, String key) {
        if (key == null || !key.matches("[A-Za-z0-9_-]{1,120}")) return null;
        return new File(dir(context), key);
    }

    /** Its id in My files, which the page gives it when it takes it (and a notification's link). */
    static String resultsId(String key) {
        return "phone-" + key;
    }

    /**
     * A transcript kept until the page takes it: `meta` as the site takes it (filename,
     * language, duration_seconds, folder, origin, engine, made), with the recording when
     * `audio` is given. Its id in My files.
     */
    static String keep(Context context, String key, JSONObject meta, JSONArray segments, Uri audio, String audioName, String audioType) throws Exception {
        File into = dir(context, key);
        if (into == null) throw new IOException("bad key");
        //noinspection ResultOfMethodCallIgnored
        into.mkdirs();
        JSONObject kept = new JSONObject(meta.toString()).put("completed_at", iso(System.currentTimeMillis()));
        if (audio != null) {
            try (InputStream in = context.getContentResolver().openInputStream(audio)) {
                if (in == null) throw new IOException("no recording");
                write(new File(into, "audio"), in);
            }
            kept.put("audio", new JSONObject().put("name", audioName).put("type", audioType));
        }
        write(new File(into, "results.json"), new ByteArrayInputStream(segments.toString().getBytes(StandardCharsets.UTF_8)));
        // Last: a directory with its meta is complete (waiting).
        write(new File(into, "meta.json"), new ByteArrayInputStream(kept.toString().getBytes(StandardCharsets.UTF_8)));
        return resultsId(key);
    }

    /** What waits for the page: [{key, meta, size: {results, audio}}]. */
    static JSONArray waiting(Context context) {
        JSONArray out = new JSONArray();
        File[] all = dir(context).listFiles();
        if (all == null) return out;
        for (File each : all) {
            File meta = new File(each, "meta.json");
            if (!meta.isFile()) continue;
            try {
                JSONObject item = new JSONObject()
                    .put("key", each.getName())
                    .put("meta", new JSONObject(read(meta)))
                    .put("size", new JSONObject()
                        .put("results", new File(each, "results.json").length())
                        .put("audio", new File(each, "audio").length()));
                out.put(item);
            } catch (Exception e) {
                Log.w(TAG, "unreadable " + each.getName(), e);
            }
        }
        return out;
    }

    /** A piece of a waiting transcript's "results" or "audio", or null where there is none. */
    static byte[] read(Context context, String key, String part, long offset, int length) throws IOException {
        File into = dir(context, key);
        if (into == null || !("results".equals(part) || "audio".equals(part))) return null;
        File file = new File(into, "results".equals(part) ? "results.json" : "audio");
        if (!file.isFile()) return null;
        try (java.io.RandomAccessFile in = new java.io.RandomAccessFile(file, "r")) {
            long left = Math.max(0, in.length() - offset);
            byte[] piece = new byte[(int) Math.min(length, left)];
            in.seek(offset);
            in.readFully(piece);
            return piece;
        }
    }

    /** Taken into My files: let go. */
    static void drop(Context context, String key) {
        File into = dir(context, key);
        if (into == null) return;
        File[] files = into.listFiles();
        //noinspection ResultOfMethodCallIgnored
        if (files != null) for (File f : files) f.delete();
        //noinspection ResultOfMethodCallIgnored
        into.delete();
    }

    // --- the user's folder ---------------------------------------------------------

    /** The folder chosen, kept with access to read and write it (Android's folder picker's answer). */
    static void choose(Context context, Uri tree, String name) {
        String before = Store.filesFolder(context);
        context.getContentResolver().takePersistableUriPermission(tree, Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
        if (!before.isEmpty() && !before.equals(tree.toString())) release(context, before);
        Store.setFilesFolder(context, tree.toString(), name);
    }

    static void forget(Context context) {
        String tree = Store.filesFolder(context);
        if (!tree.isEmpty()) release(context, tree);
        Store.setFilesFolder(context, "", "");
    }

    /**
     * Whether the folder chosen may still be written to: the user may have taken the
     * app's access away, or removed the folder (or the card it was on).
     */
    static boolean writable(Context context) {
        String tree = Store.filesFolder(context);
        if (tree.isEmpty()) return false;
        Uri uri = Uri.parse(tree);
        boolean granted = false;
        for (android.content.UriPermission p : context.getContentResolver().getPersistedUriPermissions()) {
            if (p.getUri().equals(uri) && p.isWritePermission()) granted = true;
        }
        if (!granted) return false;
        Uri doc = DocumentsContract.buildDocumentUriUsingTree(uri, DocumentsContract.getTreeDocumentId(uri));
        try (android.database.Cursor c = context.getContentResolver().query(doc, new String[] {DocumentsContract.Document.COLUMN_DOCUMENT_ID}, null, null, null)) {
            return c != null && c.moveToFirst();
        } catch (Exception e) {
            return false;
        }
    }

    private static void release(Context context, String tree) {
        // A watched folder may be the same one: its access to read stays (Watches).
        boolean watched = false;
        for (Watches.Watch w : Watches.all(context)) if (tree.equals(w.tree)) watched = true;
        try {
            context.getContentResolver().releasePersistableUriPermission(Uri.parse(tree),
                watched ? Intent.FLAG_GRANT_WRITE_URI_PERMISSION : Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
        } catch (SecurityException ignored) {
            // Already gone.
        }
    }

    /**
     * The transcript into the folder, if one is chosen and may be written to: as text
     * and as JSON (as the browser's copy, web/transcription/folder.js), and its
     * recording where given. Whether it was. Never fails the transcription.
     */
    static boolean copy(Context context, JSONObject meta, JSONArray segments, Uri audio, String audioName, String audioType) {
        if (!writable(context)) return false;
        try {
            String base = Downloads.safeName(meta.optString("filename", "transcript").replaceFirst("\\.[^.]{1,5}$", ""));
            StringBuilder text = new StringBuilder();
            for (int i = 0; i < segments.length(); i++) {
                String line = segments.getJSONObject(i).optString("text").trim();
                if (!line.isEmpty()) text.append(line).append('\n');
            }
            file(context, base + ".txt", "text/plain", new ByteArrayInputStream(text.toString().getBytes(StandardCharsets.UTF_8)));
            JSONObject doc = new JSONObject()
                .put("source_filename", meta.optString("filename"))
                .put("language", meta.optString("language", "he"))
                .put("duration_seconds", meta.opt("duration_seconds"))
                .put("engine", meta.opt("engine"))
                .put("made", meta.opt("made"))
                .put("segments", segments);
            file(context, base + ".json", "application/json", new ByteArrayInputStream(doc.toString(1).getBytes(StandardCharsets.UTF_8)));
            if (audio != null) {
                try (InputStream in = context.getContentResolver().openInputStream(audio)) {
                    if (in != null) file(context, audioName, audioType, in);
                }
            }
            return true;
        } catch (Exception e) {
            Log.w(TAG, "could not copy into the folder", e);
            return false;
        }
    }

    /**
     * One file into the folder, under its name (Android adds " (1)" where the name is
     * taken). Throws where there is no folder to write to.
     */
    static void file(Context context, String name, String type, InputStream in) throws IOException {
        String tree = Store.filesFolder(context);
        if (tree.isEmpty()) throw new IOException("no folder");
        Uri uri = Uri.parse(tree);
        Uri parent = DocumentsContract.buildDocumentUriUsingTree(uri, DocumentsContract.getTreeDocumentId(uri));
        Uri made = DocumentsContract.createDocument(context.getContentResolver(), parent,
            type == null || type.isEmpty() ? "application/octet-stream" : type, Downloads.safeName(name));
        if (made == null) throw new IOException("could not make " + name);
        try (OutputStream out = context.getContentResolver().openOutputStream(made)) {
            if (out == null) throw new IOException("no stream");
            byte[] buffer = new byte[64 * 1024];
            for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
        } catch (IOException | RuntimeException e) {
            try {
                DocumentsContract.deleteDocument(context.getContentResolver(), made);
            } catch (Exception ignored) {
                // Half a file is left; nothing more to do.
            }
            throw e;
        }
    }

    private static void write(File file, InputStream in) throws IOException {
        File part = new File(file.getPath() + ".part");
        try (OutputStream out = new FileOutputStream(part)) {
            byte[] buffer = new byte[64 * 1024];
            for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
        }
        if (!part.renameTo(file)) throw new IOException("could not keep " + file.getName());
    }

    private static String read(File file) throws IOException {
        try (InputStream in = new FileInputStream(file)) {
            java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
            return out.toString("UTF-8");
        }
    }

    private static String iso(long ms) {
        java.text.SimpleDateFormat format = new java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", java.util.Locale.ROOT);
        format.setTimeZone(java.util.TimeZone.getTimeZone("UTC"));
        return format.format(new java.util.Date(ms));
    }
}
