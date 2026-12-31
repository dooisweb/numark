/* Stereo look-ahead limiter as a LADSPA plugin, run inside PipeWire's filter-chain.
 * Slowly brings the music to Target loudness (LUFS, the unit streaming services
 * use) and keeps peaks under Ceiling (dB). Silence and gaps leave the level alone.
 * Hold: seconds of music the level follows. Song: any change starts measuring afresh.
 * On: 0 leaves the level as it came in.
 * Compiled by mixer.py. */
#include <math.h>
#include <stdlib.h>

#include "ladspa_min.h"

enum { IN_L, IN_R, OUT_L, OUT_R, TARGET, CEILING, HOLD, SONG, ON, PORTS };
#define N 96 /* 2 ms at 48 kHz */
#define MOST_UP 14.0f
#define MOST_DOWN -12.0f

typedef struct {
    float *port[PORTS];
    float left[N], right[N];  /* delayed audio */
    float need[N];            /* gain each recent sample needs */
    float smooth[N];          /* box filter over the held gain */
    double sum;
    float held, release;
    int at;
    double k[2][4];           /* loudness filter memory, per side */
    double quick, slow;       /* mean power over about 0.4 s and 5 s */
    double heard;             /* seconds of music measured so far */
    double gap;               /* seconds of silence */
    float gain_db, rate, song;
} Limiter;

static void reset(void *p)
{
    Limiter *s = p;
    for (int i = 0; i < N; i++) {
        s->left[i] = s->right[i] = 0;
        s->need[i] = s->smooth[i] = 1;
    }
    for (int c = 0; c < 2; c++) for (int i = 0; i < 4; i++) s->k[c][i] = 0;
    s->quick = s->slow = s->heard = s->gap = 0; s->song = 0; s->gain_db = 0;
    s->sum = N; s->held = 1; s->at = 0;
}

static void *create(const Descriptor *d, unsigned long rate)
{
    Limiter *s = calloc(1, sizeof *s);
    (void)d;
    if (s) { s->release = 1 - expf(-1.0f / (0.120f * rate)); s->rate = rate; reset(s); }
    return s;
}

static void connect(void *p, unsigned long i, float *data) { ((Limiter *)p)->port[i] = data; }

/* ITU-R BS.1770 K-weighting for 48 kHz: how loud it sounds, not how big it is. */
static double weigh(double *m, double x)
{
    double y = 1.53512485958697 * x + m[0], z;
    m[0] = -2.69169618940638 * x + 1.69065929318241 * y + m[1];
    m[1] = 1.19839281085285 * x - 0.73248077421585 * y;
    z = y + m[2];
    m[2] = -2 * y + 1.99004745483398 * z + m[3];
    m[3] = y - 0.99007225036621 * z;
    return z;
}

static double lufs(double power) { return -0.691 + 10 * log10(power + 1e-12); }

static void level(Limiter *s, unsigned long count)
{
    double power = 0, dt = count / s->rate, hold = *s->port[HOLD];
    if (*s->port[ON] < 0.5f) {
        float step = 8 * (float)dt;
        s->gain_db += fmaxf(-step, fminf(step, -s->gain_db));
        s->heard = s->slow = 0;
        return;
    }
    if (*s->port[SONG] != s->song) {
        s->song = *s->port[SONG];
        s->heard = s->slow = 0;
    }
    for (unsigned long n = 0; n < count; n++) {
        double l = weigh(s->k[0], s->port[IN_L][n]), r = weigh(s->k[1], s->port[IN_R][n]);
        power += l * l + r * r;
    }
    power /= count;
    s->quick += (power - s->quick) * (1 - exp(-dt / 0.4));
    double now = lufs(s->quick);
    s->gap = now < -60 ? s->gap + dt : 0;
    if (s->gap > 1.5 && hold > 5) s->heard = s->slow = 0; /* another song follows */
    if (now < -45 || (s->heard > 5 && now < lufs(s->slow) - 15)) return; /* a gap */
    s->heard += dt;
    s->slow += (power - s->slow) * (1 - exp(-dt / fmin(hold, fmax(s->heard, 0.4))));
    float want = *s->port[TARGET] - (float)lufs(s->slow), step = (s->heard < 5 ? 8 : 1.5f) * (float)dt;
    want = fmaxf(MOST_DOWN, fminf(MOST_UP, want));
    s->gain_db += fmaxf(-step, fminf(step, want - s->gain_db));
}

static void run(void *p, unsigned long count)
{
    Limiter *s = p;
    float top = powf(10, *s->port[CEILING] / 20), gain = powf(10, s->gain_db / 20), next;
    if (!count) return;
    level(s, count);
    next = (powf(10, s->gain_db / 20) - gain) / count;
    for (unsigned long n = 0; n < count; n++) {
        int i = s->at;
        gain += next;
        float l = s->port[IN_L][n] * gain, r = s->port[IN_R][n] * gain;
        float peak = fmaxf(fabsf(l), fabsf(r)), low = 1;
        float old_l = s->left[i], old_r = s->right[i];
        s->left[i] = l; s->right[i] = r;
        s->need[i] = peak > top ? top / peak : 1;
        for (int k = 0; k < N; k++) if (s->need[k] < low) low = s->need[k];
        /* Fall at once, recover slowly; the box filter turns the fall into a 2 ms ramp. */
        s->held += (1 - s->held) * s->release;
        if (low < s->held) s->held = low;
        s->sum += s->held - s->smooth[i];
        s->smooth[i] = s->held;
        float g = (float)(s->sum / N);
        s->port[OUT_L][n] = fmaxf(-top, fminf(top, old_l * g));
        s->port[OUT_R][n] = fmaxf(-top, fminf(top, old_r * g));
        s->at = (i + 1) % N;
    }
}

static const int types[PORTS] = { 1 | 8, 1 | 8, 2 | 8, 2 | 8, 1 | 4, 1 | 4, 1 | 4, 1 | 4, 1 | 4 };
static const char *const names[PORTS] = { "In L", "In R", "Out L", "Out R", "Target", "Ceiling",
                                          "Hold", "Song", "On" };
static const Range ranges[PORTS] = { {0,0,0}, {0,0,0}, {0,0,0}, {0,0,0}, {3, -40, 0}, {3, -24, 0},
                                     {3, 1, 60}, {3, 0, 1e6}, {3, 0, 1} };
static const Descriptor plugin = {
    0x7454, "limiter", 4, "Turntable limiter", "local", "None",
    PORTS, types, names, ranges, 0, create, connect, reset, run, 0, 0, 0, free
};

const Descriptor *ladspa_descriptor(unsigned long i) { return i ? 0 : &plugin; }
