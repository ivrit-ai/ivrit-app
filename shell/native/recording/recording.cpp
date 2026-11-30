// recording.h: a recording a piece at a time, as the browser's whole-recording call
// (wasm/turbo.cpp) does it in one go and Android's LocalTranscribeWorker does it in
// Java: each piece through tr_piece_make with the state carried over, its segments'
// voice prints while its sound is at hand, the prints clustered at the end.

#include "recording.h"

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <memory>
#include <string>
#include <vector>

#include <zlib.h>

#include "speakers.h"
#include "stablets.h"
#include "transcript.h"
#include "whisper.h"

namespace {

struct Word {
    std::string text;  // as whisper writes it: " word," with its leading space
    double start, end;
};

struct Segment {
    std::vector<Word> words;
    bool printed = false;
    float print[SP_DIM];
};

struct Told {
    rc_progress progress;
    void *user;
    double from;     // where the piece starts, seconds
    double seconds;  // the piece's length
    double total;    // the recording's
};

void told(const Told *t, const char *phase, double fraction) {
    if (t && t->progress) t->progress(phase, fraction, t->user);
}

void on_progress(whisper_context *, whisper_state *, int percent, void *user) {
    const Told *t = static_cast<const Told *>(user);
    double done = t->total > 0 ? (t->from + t->seconds * percent / 100.0) / t->total : 0;
    told(t, "transcribing", done < 1 ? done : 1);
}

void on_cluster(double fraction, void *user) {
    told(static_cast<const Told *>(user), "speakers", fraction);
}

void json_string(std::string &out, const std::string &s) {
    out += '"';
    for (unsigned char c : s) {
        if (c == '"' || c == '\\') {
            out += '\\';
            out += static_cast<char>(c);
        } else if (c < 0x20) {
            char buf[8];
            snprintf(buf, sizeof buf, "\\u%04x", c);
            out += buf;
        } else {
            out += static_cast<char>(c);
        }
    }
    out += '"';
}

std::string seconds(double t) {
    char buf[32];
    snprintf(buf, sizeof buf, "%.3f", std::round(t * 1000) / 1000);
    return buf;
}

std::string trimmed(const std::string &s) {
    const size_t a = s.find_first_not_of(' ');
    if (a == std::string::npos) return "";
    return s.substr(a, s.find_last_not_of(' ') - a + 1);
}

}  // namespace

struct rc_engine {
    whisper_context *ctx = nullptr;
    sp_model *speakers = nullptr;
    std::atomic<bool> stop{false};
    std::string error;
};

struct rc_recording {
    rc_engine *e;
    size_t total;
    std::string language;
    whisper_full_params params;
    tr_state state = {};
    std::vector<Segment> segments;
};

static bool on_abort(void *user) {
    return static_cast<rc_engine *>(user)->stop.load();
}

// whisper.cpp asks before each window's encoder: false stops it.
static bool on_encoder(whisper_context *, whisper_state *, void *user) {
    return !static_cast<rc_engine *>(user)->stop.load();
}

extern "C" {

rc_engine *rc_load(const char *model, bool gpu, bool decoder_cpu, char *error, size_t size) {
    whisper_context_params cp = whisper_context_default_params();
    cp.use_gpu = gpu;
    cp.gpu_device = 0;
    cp.flash_attn = true;
    cp.ivrit_decoder_cpu = gpu && decoder_cpu;
    tr_context_params(&cp);
    const char *why = "the model did not load";
    std::string thrown;
    whisper_context *ctx = nullptr;
    try {
        ctx = whisper_init_from_file_with_params(model, cp);
    } catch (const std::exception &e) {
        thrown = e.what();
        why = thrown.c_str();
    } catch (...) {
        why = "unknown exception";
    }
    if (!ctx) {
        if (error && size) snprintf(error, size, "%s", why);
        return nullptr;
    }
    rc_engine *e = new (std::nothrow) rc_engine;
    if (!e) {
        whisper_free(ctx);
        if (error && size) snprintf(error, size, "out of memory");
        return nullptr;
    }
    e->ctx = ctx;
    return e;
}

bool rc_load_speakers(rc_engine *e, const char *path, int threads) {
    if (e->speakers) sp_free(e->speakers);
    try {
        e->speakers = sp_load(path, threads > 0 ? threads : 1);
    } catch (...) {
        e->speakers = nullptr;
    }
    if (!e->speakers) e->error = "the speaker model did not load";
    return e->speakers != nullptr;
}

void rc_free(rc_engine *e) {
    if (!e) return;
    if (e->ctx) whisper_free(e->ctx);
    if (e->speakers) sp_free(e->speakers);
    delete e;
}

void rc_stop(rc_engine *e) {
    if (e) e->stop.store(true);
}

const char *rc_system(void) {
    return whisper_print_system_info();
}

void rc_timings(rc_engine *e) {
    if (e && e->ctx) whisper_print_timings(e->ctx);
}

const char *rc_error(rc_engine *e) {
    return e ? e->error.c_str() : "no engine";
}

static void decoding(rc_recording *r, rc_engine *e, int beams, int threads, int decode_threads) {
    if (beams < 1) beams = 1;
    r->params = whisper_full_default_params(beams > 1 ? WHISPER_SAMPLING_BEAM_SEARCH : WHISPER_SAMPLING_GREEDY);
    if (beams > 1) r->params.beam_search.beam_size = beams;
    r->params.n_threads = threads > 0 ? threads : 1;
    r->params.ivrit_decode_threads = decode_threads > 0 ? decode_threads : 0;
    r->params.suppress_nst = true;
    r->params.print_progress = false;
    r->params.print_timestamps = false;
    r->params.abort_callback = on_abort;
    r->params.abort_callback_user_data = e;
    r->params.encoder_begin_callback = on_encoder;
    r->params.encoder_begin_callback_user_data = e;
}

rc_recording *rc_begin(rc_engine *e, size_t total, float level, const char *language, int beams, int threads,
                       int decode_threads) {
    rc_recording *r = new (std::nothrow) rc_recording;
    if (!r) return nullptr;
    r->e = e;
    r->total = total;
    r->language = language && *language ? language : "he";
    decoding(r, e, beams, threads, decode_threads);
    if (level > 0) {
        r->state.total = total;
        r->state.level = level;
        r->state.origin = 0;
    }
    return r;
}

int rc_piece(rc_recording *r, const float *pcm, size_t n, double offset, bool last, double *next, rc_progress progress,
             void *user) {
    rc_engine *e = r->e;
    e->stop.store(false);
    Told t = {progress, user, offset, static_cast<double>(n) / RC_RATE, static_cast<double>(r->total) / RC_RATE};
    whisper_full_params params = r->params;
    params.language = r->language.c_str();
    params.progress_callback = on_progress;
    params.progress_callback_user_data = &t;
    tr_piece piece;
    int rc;
    try {
        rc = tr_piece_make(e->ctx, params, pcm, n, offset, last, &r->state, &piece);
    } catch (const std::exception &x) {
        e->error = x.what();
        return -1;
    } catch (...) {
        e->error = "unknown exception";
        return -1;
    }
    if (e->stop.load()) {
        if (rc == 0) st_free(piece.result);
        return -2;
    }
    if (rc != 0) {
        e->error = rc == TR_NO_MEMORY ? "out of memory" : "whisper_full failed (" + std::to_string(rc) + ")";
        return -1;
    }
    const size_t first = r->segments.size();
    try {
        for (size_t s = 0; s < st_segments(piece.result); s++) {
            size_t count;
            const st_word *w = st_segment(piece.result, s, &count);
            if (count == 0) continue;
            Segment seg;
            for (size_t i = 0; i < count; i++) seg.words.push_back({w[i].text, w[i].start, w[i].end});
            r->segments.push_back(std::move(seg));
        }
    } catch (...) {
        st_free(piece.result);
        e->error = "out of memory";
        return -1;
    }
    st_free(piece.result);
    if (next) *next = piece.next;

    // The piece's voice prints, its sound at hand (Android: LocalTranscribeWorker.hearTurbo).
    if (e->speakers) {
        std::vector<const float *> sounds;
        std::vector<size_t> lengths, which;
        for (size_t i = first; i < r->segments.size(); i++) {
            size_t a, b;
            const Segment &s = r->segments[i];
            if (!sp_segment_sound(s.words.front().start, s.words.back().end, offset, n, &a, &b)) continue;
            sounds.push_back(pcm + a);
            lengths.push_back(b - a);
            which.push_back(i);
        }
        if (!sounds.empty()) {
            told(&t, "prints", 0);
            std::vector<float> out(sounds.size() * SP_DIM);
            std::unique_ptr<bool[]> ok(new bool[sounds.size()]);
            try {
                sp_embed_many(e->speakers, sounds.data(), lengths.data(), sounds.size(), out.data(), ok.get());
            } catch (...) {
                for (size_t k = 0; k < sounds.size(); k++) ok[k] = false;
            }
            for (size_t k = 0; k < which.size(); k++) {
                if (!ok[k]) continue;
                r->segments[which[k]].printed = true;
                memcpy(r->segments[which[k]].print, &out[k * SP_DIM], sizeof(float) * SP_DIM);
            }
        }
    }
    return 0;
}

void rc_rebind(rc_recording *r, rc_engine *e, int beams, int threads, int decode_threads) {
    r->e = e;
    decoding(r, e, beams, threads, decode_threads);
}

char *rc_finish(rc_recording *r, rc_progress progress, void *user) {
    Told t = {progress, user, 0, 0, 0};
    try {
        // Who speaks when, over the whole recording at once (Android: TurboTranscript.speakers).
        const size_t m = r->segments.size();
        std::vector<int> labels(m, -1);
        if (r->e->speakers && m > 0) {
            std::vector<float> prints(m * SP_DIM, 0.0f);
            std::unique_ptr<bool[]> clustered(new bool[m]), missing(new bool[m]);
            for (size_t i = 0; i < m; i++) {
                const Segment &s = r->segments[i];
                missing[i] = !s.printed;
                clustered[i] = s.printed && s.words.back().end - s.words.front().start >= SP_MIN_CLUSTERED;
                if (s.printed) memcpy(&prints[i * SP_DIM], s.print, sizeof(float) * SP_DIM);
            }
            if (sp_cluster(prints.data(), clustered.get(), missing.get(), m, labels.data(), on_cluster, &t) < 0) {
                labels.assign(m, -1);
            }
        }

        // The app's transcript (Android: TurboTranscript.json).
        std::string out = "[";
        for (size_t i = 0; i < m; i++) {
            const Segment &s = r->segments[i];
            std::string text, words = "[";
            for (size_t k = 0; k < s.words.size(); k++) {
                const Word &w = s.words[k];
                text += w.text;
                if (k) words += ",";
                words += "{\"word\":";
                json_string(words, trimmed(w.text));
                words += ",\"start\":" + seconds(w.start) + ",\"end\":" + seconds(w.end) + "}";
            }
            words += "]";
            if (i) out += ",";
            out += "{\"start\":" + seconds(s.words.front().start) + ",\"end\":" + seconds(s.words.back().end) + ",\"text\":";
            json_string(out, trimmed(text));
            out += ",\"speakers\":[";
            if (labels[i] >= 0) {
                char label[16];
                snprintf(label, sizeof label, "\"SPEAKER_%02d\"", labels[i]);
                out += label;
            }
            out += "],\"words\":" + words + "}";
        }
        out += "]";
        char *copy = static_cast<char *>(malloc(out.size() + 1));
        if (copy) memcpy(copy, out.c_str(), out.size() + 1);
        return copy;
    } catch (...) {
        r->e->error = "out of memory";
        return nullptr;
    }
}

size_t rc_segments(const rc_recording *r) {
    return r->segments.size();
}

void rc_end(rc_recording *r) {
    delete r;
}

unsigned char *rc_gzip(const char *data, size_t n, size_t *out) {
    z_stream z = {};
    if (deflateInit2(&z, Z_DEFAULT_COMPRESSION, Z_DEFLATED, 15 + 16, 8, Z_DEFAULT_STRATEGY) != Z_OK) return nullptr;
    const uLong bound = deflateBound(&z, static_cast<uLong>(n));
    unsigned char *buf = static_cast<unsigned char *>(malloc(bound));
    if (!buf) {
        deflateEnd(&z);
        return nullptr;
    }
    z.next_in = reinterpret_cast<Bytef *>(const_cast<char *>(data));
    z.avail_in = static_cast<uInt>(n);
    z.next_out = buf;
    z.avail_out = static_cast<uInt>(bound);
    const int rc = deflate(&z, Z_FINISH);
    *out = z.total_out;
    deflateEnd(&z);
    if (rc != Z_STREAM_END) {
        free(buf);
        return nullptr;
    }
    return buf;
}

}  // extern "C"
