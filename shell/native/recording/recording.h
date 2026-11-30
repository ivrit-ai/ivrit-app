// recording: a whole recording's transcript as ivrit.ai's server makes it, for an app
// that hands over its sound a piece at a time (the iPhone's): the pieces through
// `transcript` (faster-whisper's loop over whisper.cpp, stable-ts), each piece's
// segments printed by `speakers` while its sound is at hand, and at the end the
// prints clustered and the app's transcript JSON written:
// [{start, end, text, speakers, words: [{word, start, end}]}], as Android's
// TurboTranscript.json and the browser's (wasm/turbo.cpp) write it.
//
// Plain C to its callers; whisper.cpp's exceptions are caught inside. One engine runs
// one recording at a time.

#ifndef RECORDING_H
#define RECORDING_H

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define RC_RATE 16000           // samples a second
#define RC_PIECE_SECONDS 600.0  // a piece: ten minutes, as Android's Turbo.CHUNK_SECONDS

typedef struct rc_engine rc_engine;
typedef struct rc_recording rc_recording;

// How far a recording has got: phase "transcribing" (fraction of the recording),
// "prints" (a piece's voice prints, fraction 0) or "speakers" (the clustering).
typedef void (*rc_progress)(const char *phase, double fraction, void *user);

// The Turbo model file, on the GPU (ggml's first GPU device: Metal on an iPhone) or
// the CPU; decoder_cpu: on the GPU, the decoder on the CPU all the same. NULL when it
// would not load, with why in error.
rc_engine *rc_load(const char *model, bool gpu, bool decoder_cpu, char *error, size_t size);
// The speaker model on `threads` threads; false when it would not load (then no speakers).
bool rc_load_speakers(rc_engine *e, const char *path, int threads);
void rc_free(rc_engine *e);
// Stops the piece under way (rc_piece returns -2), from any thread.
void rc_stop(rc_engine *e);
// whisper.cpp's system line and its timings so far, to its log.
const char *rc_system(void);
void rc_timings(rc_engine *e);
// The last failure's message.
const char *rc_error(rc_engine *e);

// A recording of `total` samples. level: the whole file's loudness (stablets'
// st_level_end, read in a pass over it first), so that silence is found as stable-ts
// finds it over the whole file; 0 when it is one piece or not known. beams: beam
// search's (1: greedy); threads: the CPU's share; decode_threads: the decoder's
// (0: as many as threads).
rc_recording *rc_begin(rc_engine *e, size_t total, float level, const char *language, int beams, int threads,
                       int decode_threads);
// The next piece: n samples starting `offset` seconds into the file (the previous
// piece's *next; 0 first); last: it reaches the file's end. 0, with where the next
// piece starts in *next (seconds); -2 when stopped; -1 when it failed (rc_error).
int rc_piece(rc_recording *r, const float *pcm, size_t n, double offset, bool last, double *next, rc_progress progress,
             void *user);
// The recording carried on by another engine from its next piece (the iPhone's:
// Metal while the app is on the screen, the CPU behind it), with beam search's
// `beams` and these threads. A piece stopped (-2) left nothing half done: it is
// handed again, whole, to the new one.
void rc_rebind(rc_recording *r, rc_engine *e, int beams, int threads, int decode_threads);
// The speakers clustered and the transcript JSON, malloc'd (the caller frees it);
// NULL when out of memory.
char *rc_finish(rc_recording *r, rc_progress progress, void *user);
// The segments so far.
size_t rc_segments(const rc_recording *r);
void rc_end(rc_recording *r);

// gzip of n bytes (the transcript, as the app server takes it), malloc'd, its length
// in *out; NULL when out of memory.
unsigned char *rc_gzip(const char *data, size_t n, size_t *out);

#ifdef __cplusplus
}
#endif

#endif
