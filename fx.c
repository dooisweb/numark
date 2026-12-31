/* Last stage of a mixer channel: isolator, DJ filter (by hand or moving with the beat),
 * bass cut, volume, tape echo and reverb.
 * Every control glides over about 20 ms, so nothing clicks. Echo and reverb come after
 * the volume: their tails keep ringing when the channel is faded out.
 * Compiled by mixer.py. */
#include <math.h>
#include <stdlib.h>
#include "ladspa_min.h"

enum { IN_L, IN_R, OUT_L, OUT_R, VOLUME, FILTER, BASS, ECHO, TIME,
       WAVE, PERIOD, SPACE, DECAY, LOW, MID, HIGH, PORTS };
#define LINE 131072 /* 2.7 s at 48 kHz, power of two */
#define STEP 16     /* samples between filter updates */
#define ROOM 4096   /* reverb delay lines, power of two */
#define LINES 8

static const unsigned span[LINES] = { 1433, 1601, 1867, 2053, 2251, 2399, 2617, 2797 };
static const unsigned smear[2] = { 225, 556 };

typedef struct { float a, b; } Memory;
typedef struct { float a1, a2, a3, k; } Shape;

typedef struct {
    float *port[PORTS];
    float rate, glide;
    float volume, filter, bass, echo, delay;
    Shape sweep, low;
    Memory sweep_m[2], low_m[2];
    float dark[2], thin[2]; /* tone of the repeats */
    float line[2][LINE];
    unsigned at, warm, quiet;       /* quiet: samples since the echo last held sound */
    float wow;                      /* slow tape speed wobble, 0..1 */
    float phase; int waving;        /* beat filter */
    float space, room[LINES][ROOM], damp[LINES], blur[2][2][ROOM], rumble[2];
    float part[3], split_on;        /* isolator: gain per band, and 0..1 in use */
    Shape cross[2];
    Memory iso_m[2][12];
} Fx;

static Shape shape(float hz, float k, float rate)
{
    float g = tanf((float)M_PI * fminf(hz, rate * 0.45f) / rate);
    Shape s; s.k = k; s.a1 = 1 / (1 + g * (g + k)); s.a2 = g * s.a1; s.a3 = g * s.a2;
    return s;
}

/* State-variable filter: gives low and band; high = x - k * band - low. */
static void split(const Shape *s, Memory *m, float x, float *low, float *band)
{
    float v3 = x - m->b;
    *band = s->a1 * m->a + s->a2 * v3;
    *low = m->b + s->a2 * m->a + s->a3 * v3;
    m->a = 2 * *band - m->a;
    m->b = 2 * *low - m->b;
}

/* Fourth-order crossover: low + high adds up to the input, only phase shifted. */
static void crossover(const Shape *s, Memory *m, float x, float *lows, float *highs)
{
    float low, band, rest;
    split(s, &m[0], x, &low, &band);
    rest = x - s->k * band - low;
    split(s, &m[1], low, lows, &band);
    split(s, &m[2], rest, &low, &band);
    *highs = rest - s->k * band - low;
}

static float isolate(Fx *s, int c, float x)
{
    float low, rest, mid, high, a, b;
    Memory *m = s->iso_m[c];
    crossover(&s->cross[0], m, x, &low, &rest);
    crossover(&s->cross[1], m + 3, rest, &mid, &high);
    crossover(&s->cross[1], m + 6, low, &a, &b); /* same phase shift as the others */
    return (a + b) * s->part[0] + mid * s->part[1] + high * s->part[2];
}

static float soften(float x)
{
    const float knee = 0.95f;
    float size = fabsf(x);
    return size <= knee ? x : copysignf(knee + (1 - knee) * tanhf((size - knee) / (1 - knee)), x);
}

static void reset(void *p)
{
    Fx *s = p;
    for (int c = 0; c < 2; c++) {
        s->sweep_m[c] = s->low_m[c] = (Memory){0, 0};
        s->dark[c] = s->thin[c] = 0;
        for (int i = 0; i < LINE; i++) s->line[c][i] = 0;
        for (int i = 0; i < 12; i++) s->iso_m[c][i] = (Memory){0, 0};
        for (int k = 0; k < 2; k++)
            for (int i = 0; i < ROOM; i++) s->blur[c][k][i] = 0;
        s->rumble[c] = 0;
    }
    for (int k = 0; k < LINES; k++) {
        s->damp[k] = 0;
        for (int i = 0; i < ROOM; i++) s->room[k][i] = 0;
    }
    for (int k = 0; k < 3; k++) s->part[k] = 1;
    s->split_on = s->space = s->wow = s->phase = 0; s->waving = 0; s->quiet = LINE;
    s->volume = 0; s->filter = 0; s->bass = 1; s->echo = 0; s->at = s->warm = 0;
}

static void *create(const Descriptor *d, unsigned long rate)
{
    Fx *s = calloc(1, sizeof *s);
    (void)d;
    if (!s) return 0;
    s->rate = rate;
    s->glide = 1 - expf(-1.0f / (0.012f * rate));
    s->low = shape(180, 1.414f, rate);
    s->sweep = shape(20000, 0.9f, rate);
    s->cross[0] = shape(250, 1.41421f, rate);
    s->cross[1] = shape(2500, 1.41421f, rate);
    reset(s);
    return s;
}

static void connect(void *p, unsigned long i, float *data) { ((Fx *)p)->port[i] = data; }

static void run(void *p, unsigned long count)
{
    Fx *s = p;
    float volume = *s->port[VOLUME], filter = fmaxf(-1, fminf(1, *s->port[FILTER]));
    float bass = *s->port[BASS], echo = *s->port[ECHO];
    float delay = fmaxf(0.05f, fminf(2.5f, *s->port[TIME])) * s->rate;
    float high_cut = 1 - expf(-2 * (float)M_PI * 3200 / s->rate);
    float low_cut = 1 - expf(-2 * (float)M_PI * 180 / s->rate);
    /* An empty tape can start at any speed; one with sound on it has to be sped up. */
    if (!s->warm || s->quiet > fmaxf(delay, s->delay)) { s->delay = delay; s->warm = 1; }
    float space = *s->port[SPACE], decay = fmaxf(0.2f, fminf(10, *s->port[DECAY]));
    float keep[LINES], fill = 0;
    for (int k = 0; k < LINES; k++) {
        keep[k] = powf(10, -3.0f * span[k] / (decay * s->rate));
        fill += (1 - keep[k] * keep[k]) / LINES;
    }
    fill = sqrtf(fill); /* long reverbs should not also be louder */
    int waving = *s->port[WAVE] > 0.5f;
    float turn = 1 / (fmaxf(0.05f, fminf(30, *s->port[PERIOD])) * s->rate);
    if (waving && !s->waving) s->phase = 0;
    s->waving = waving;
    float part[3], split_on = 0;
    for (int k = 0; k < 3; k++) {
        part[k] = fmaxf(0, fminf(1, *s->port[LOW + k]));
        if (part[k] < 0.999f) split_on = 1;
    }
    for (unsigned long n = 0; n < count; n++) {
        s->volume += (volume - s->volume) * s->glide;
        if (waving) {
            if (n % STEP == 0) filter = -0.42f * (1 - cosf(2 * (float)M_PI * s->phase));
            s->phase += turn;
            if (s->phase >= 1) s->phase -= 1;
        }
        s->filter += (filter - s->filter) * s->glide;
        s->space += (space - s->space) * s->glide;
        s->split_on += (split_on - s->split_on) * s->glide;
        for (int k = 0; k < 3; k++) s->part[k] += (part[k] - s->part[k]) * s->glide;
        s->bass += (bass - s->bass) * s->glide;
        s->echo += (echo - s->echo) * s->glide;
        /* The tape changes speed at a limited rate, which bends the pitch of the repeats. */
        s->delay += fmaxf(-0.5f, fminf(0.5f, (delay - s->delay) * s->glide * 0.1f));
        s->wow += 0.7f / s->rate;
        if (s->wow >= 1) s->wow -= 1;
        s->quiet += s->quiet < LINE * 2;
        float amount = fabsf(s->filter);
        if (n % STEP == 0 && amount > 0.001f)
            s->sweep = shape(s->filter < 0 ? 18000 * powf(150.0f / 18000, amount)
                                           : 25 * powf(5000.0f / 25, amount), 0.9f, s->rate);
        float wet = fminf(1, amount * 12);
        float reach = s->delay + 14 * (1 + sinf(2 * (float)M_PI * s->wow));
        unsigned whole = (unsigned)reach;
        float between = reach - whole;
        float echoed[2], sent[2];
        for (int c = 0; c < 2; c++) {
            float x = s->port[IN_L + c][n], low, band;
            if (s->split_on > 0.0001f) x += (isolate(s, c, x) - x) * s->split_on;
            split(&s->sweep, &s->sweep_m[c], x, &low, &band);
            float swept = s->filter < 0 ? low : x - s->sweep.k * band - low;
            x += (swept - x) * wet;
            split(&s->low, &s->low_m[c], x, &low, &band);
            x -= (1 - s->bass) * (low + s->low.k * band);
            x *= s->volume;
            float *line = s->line[c];
            float back = line[(s->at - whole) & (LINE - 1)] * (1 - between)
                       + line[(s->at - whole - 1) & (LINE - 1)] * between;
            s->dark[c] += (back - s->dark[c]) * high_cut;
            s->thin[c] += (s->dark[c] - s->thin[c]) * low_cut;
            float repeat = s->dark[c] - s->thin[c];
            float in = x * s->echo + repeat * 0.62f;
            if (fabsf(in) > 1e-4f) s->quiet = 0;
            line[s->at] = fabsf(in) < 1e-9f ? 0 : tanhf(1.3f * in) / 1.3f;
            echoed[c] = x + repeat * 0.8f;
            /* Reverb input: no rumble, blurred so that hits do not chatter. */
            float y = x * s->space;
            s->rumble[c] += (y - s->rumble[c]) * low_cut;
            y -= s->rumble[c];
            for (int k = 0; k < 2; k++) {
                float *b = s->blur[c][k], old = b[(s->at - smear[k]) & (ROOM - 1)];
                float into = y + 0.6f * old;
                b[s->at & (ROOM - 1)] = fabsf(into) < 1e-9f ? 0 : into;
                y = old - 0.6f * into;
            }
            sent[c] = y * fill;
        }
        float back[LINES], sum = 0, wide[2] = {0, 0};
        for (int k = 0; k < LINES; k++) {
            s->damp[k] += (s->room[k][(s->at - span[k]) & (ROOM - 1)] - s->damp[k]) * 0.5f;
            back[k] = s->damp[k] * keep[k];
            sum += back[k];
            wide[k & 1] += k & 2 ? -back[k] : back[k];
        }
        for (int k = 0; k < LINES; k++) {
            float into = back[k] - sum * (2.0f / LINES) + sent[k & 1];
            s->room[k][s->at & (ROOM - 1)] = fabsf(into) < 1e-9f ? 0 : into;
        }
        for (int c = 0; c < 2; c++) s->port[OUT_L + c][n] = soften(echoed[c] + wide[c] * 0.55f);
        s->at = (s->at + 1) & (LINE - 1);
    }
}

static const int types[PORTS] = { 9, 9, 10, 10, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5 };
static const char *const names[PORTS] = { "In L", "In R", "Out L", "Out R",
                                          "Volume", "Filter", "Bass", "Echo", "Time",
                                          "Wave", "Period", "Space", "Decay",
                                          "Low", "Mid", "High" };
static const Range ranges[PORTS] = { {0,0,0}, {0,0,0}, {0,0,0}, {0,0,0},
                                     {3,0,1}, {3,-1,1}, {3,0,1}, {3,0,1}, {3,0.05f,2.5f},
                                     {3,0,1}, {3,0.05f,30}, {3,0,1}, {3,0.2f,10},
                                     {3,0,1}, {3,0,1}, {3,0,1} };
static const Descriptor plugin = {
    0x7455, "fx", 4, "Turntable channel fx", "local", "None",
    PORTS, types, names, ranges, 0, create, connect, reset, run, 0, 0, 0, free
};

const Descriptor *ladspa_descriptor(unsigned long i) { return i ? 0 : &plugin; }
