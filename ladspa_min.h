/* The part of the LADSPA plugin interface that these plugins use. */
typedef struct { int hint; float low, high; } Range;
typedef struct Descriptor {
    unsigned long id; const char *label; int properties;
    const char *name, *maker, *copyright;
    unsigned long ports; const int *port_types; const char *const *port_names; const Range *ranges;
    void *data;
    void *(*instantiate)(const struct Descriptor *, unsigned long);
    void (*connect_port)(void *, unsigned long, float *);
    void (*activate)(void *);
    void (*run)(void *, unsigned long);
    void (*run_adding)(void *, unsigned long);
    void (*set_run_adding_gain)(void *, float);
    void (*deactivate)(void *);
    void (*cleanup)(void *);
} Descriptor;
