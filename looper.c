/* Loops and sample pads for one mixer channel.
 * The app and this plugin share a memory file (its path is in TURNTABLE_DECK), laid out
 * as in deck.py. The plugin keeps the last 20 s it played in `ring`; the app cuts loops
 * and samples out of it, and says what to play. Without the file, sound passes unchanged.
 * Compiled by mixer.py. */
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include "ladspa_min.h"

enum { IN_L, IN_R, OUT_L, OUT_R, PORTS };
#define RING 1048576  /* frames, power of two */
#define LONGEST 480000 /* frames in a loop or sample */
#define PADS 4
#define FADE 240      /* 5 ms between live sound and loops */

typedef struct {
    int64_t pos, clock;                 /* frames played so far, and when (ns) */
    int64_t seq, slot, length, anchor, at; /* loop order; seq is odd while being written */
    int64_t done, active;               /* last order carried out, and its slot */
    int64_t play[PADS], stop[PADS], size[PADS];
    float ring[RING][2];
    float loop[2][LONGEST][2];
    float pad[PADS][LONGEST][2];
} Deck;

typedef struct { int64_t slot, length, anchor; } Source;
typedef struct { int64_t at, size; float gain, step; } Voice;

typedef struct {
    float *port[PORTS];
    Deck *deck;
    Source now, before;
    int fade;
    int64_t seen, play[PADS], stop[PADS];
    Voice voice[PADS][2]; /* the sample playing, and the previous hit fading out */
} Looper;

static void *create(const Descriptor *d, unsigned long rate)
{
    Looper *s = calloc(1, sizeof *s);
    const char *path = getenv("TURNTABLE_DECK");
    (void)d; (void)rate;
    if (!s || !path) return s;
    int file = open(path, O_RDWR | O_CLOEXEC);
    if (file < 0) return s;
    if (lseek(file, 0, SEEK_END) >= (off_t)sizeof(Deck)) {
        void *p = mmap(0, sizeof(Deck), PROT_READ | PROT_WRITE, MAP_SHARED, file, 0);
        if (p != MAP_FAILED) s->deck = p;
    }
    close(file);
    s->seen = -1; /* pick up a loop that was already on */
    s->fade = FADE;
    if (s->deck)
        for (int i = 0; i < PADS; i++) {
            s->play[i] = s->deck->play[i];
            s->stop[i] = s->deck->stop[i];
        }
    return s;
}

static void destroy(void *p)
{
    Looper *s = p;
    if (s->deck) munmap(s->deck, sizeof(Deck));
    free(s);
}

static void connect(void *p, unsigned long i, float *data) { ((Looper *)p)->port[i] = data; }

static const float *looped(const Deck *d, const Source *s, int64_t pos)
{
    int64_t i = (pos - s->anchor) % s->length;
    return d->loop[s->slot][i < 0 ? i + s->length : i];
}

static void pads(Looper *s, Deck *d)
{
    for (int i = 0; i < PADS; i++) {
        int64_t play = __atomic_load_n(&d->play[i], __ATOMIC_ACQUIRE);
        int64_t stop = __atomic_load_n(&d->stop[i], __ATOMIC_ACQUIRE);
        Voice *v = s->voice[i];
        if (play != s->play[i] || stop != s->stop[i]) {
            v[1] = v[0];
            v[1].step = -1.0f / FADE;
            v[0].size = 0;
        }
        if (play != s->play[i] && d->size[i] > 0 && d->size[i] <= LONGEST)
            v[0] = (Voice){ 0, d->size[i], 1, 0 };
        s->play[i] = play;
        s->stop[i] = stop;
    }
}

static void run(void *p, unsigned long count)
{
    Looper *s = p;
    Deck *d = s->deck;
    float *const *in = s->port, *const *out = s->port + OUT_L;
    if (!d) {
        for (int c = 0; c < 2; c++)
            for (unsigned long n = 0; n < count; n++) out[c][n] = in[c][n];
        return;
    }
    int64_t pos = d->pos, at = 0, seq = __atomic_load_n(&d->seq, __ATOMIC_ACQUIRE);
    Source next = { 0, 0, 0 };
    int pending = 0;
    if (!(seq & 1) && seq != s->seen) {
        next = (Source){ d->slot & 1, d->length, d->anchor };
        at = d->at;
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        pending = __atomic_load_n(&d->seq, __ATOMIC_RELAXED) == seq
                  && next.length >= 0 && next.length <= LONGEST && at < pos + (int64_t)count;
    }
    pads(s, d);
    for (unsigned long n = 0; n < count; n++, pos++) {
        if (pending && pos >= at) {
            pending = 0;
            s->before = s->now;
            s->now = next;
            s->fade = 0;
            s->seen = seq;
        }
        float live[2] = { in[0][n], in[1][n] };
        const float *a = s->now.length ? looped(d, &s->now, pos) : live;
        const float *b = s->fade < FADE && s->before.length ? looped(d, &s->before, pos) : live;
        float mix = (float)s->fade / FADE;
        for (int c = 0; c < 2; c++) {
            float x = s->fade < FADE ? b[c] + (a[c] - b[c]) * mix : a[c];
            d->ring[pos & (RING - 1)][c] = x;
            for (int i = 0; i < PADS; i++)
                for (int k = 0; k < 2; k++) {
                    const Voice *v = &s->voice[i][k];
                    if (v->at < v->size) x += d->pad[i][v->at][c] * v->gain;
                }
            out[c][n] = x;
        }
        if (s->fade < FADE) s->fade++;
        for (int i = 0; i < PADS; i++)
            for (int k = 0; k < 2; k++) {
                Voice *v = &s->voice[i][k];
                if (v->at >= v->size) continue;
                v->at++;
                v->gain += v->step;
                if (v->gain <= 0) v->size = 0;
            }
    }
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    __atomic_store_n(&d->clock, t.tv_sec * 1000000000LL + t.tv_nsec, __ATOMIC_RELEASE);
    __atomic_store_n(&d->pos, pos, __ATOMIC_RELEASE);
    d->active = s->now.slot;
    __atomic_store_n(&d->done, s->seen, __ATOMIC_RELEASE);
}

static const int types[PORTS] = { 9, 9, 10, 10 };
static const char *const names[PORTS] = { "In L", "In R", "Out L", "Out R" };
static const Range ranges[PORTS] = { {0,0,0}, {0,0,0}, {0,0,0}, {0,0,0} };
static const Descriptor plugin = {
    0x7456, "looper", 4, "Turntable loops and pads", "local", "None",
    PORTS, types, names, ranges, 0, create, connect, 0, run, 0, 0, 0, destroy
};

const Descriptor *ladspa_descriptor(unsigned long i) { return i ? 0 : &plugin; }
