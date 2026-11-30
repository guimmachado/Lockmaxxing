/* LD_PRELOAD shim: make mediapipe's bundled tcmalloc work inside AWS Lambda.
 *
 * tcmalloc determines the CPU count by reading /sys/devices/system/cpu/possible
 * (and present/online). The Lambda sandbox does not expose any of these files,
 * so tcmalloc's NumCPUs() aborts the whole process with:
 *   CHECK in NumCPUs: maybe_cpus.has_value() (false)
 *
 * /sys is read-only in Lambda, so we cannot create the files there. Instead this
 * shim intercepts open()/openat() for those exact paths and redirects them to
 * small files (containing "0-1", i.e. 2 CPUs) that it writes under /tmp at load.
 * Every other path is passed straight through. Enable with:
 *   LD_PRELOAD=/var/task/cpufix.so
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>

#define REDIR_DIR "/tmp/.lmcpu"
#define CPU_PREFIX "/sys/devices/system/cpu/"

static int (*real_open)(const char *, int, ...);
static int (*real_open64)(const char *, int, ...);
static int (*real_openat)(int, const char *, int, ...);
static int (*real_openat64)(int, const char *, int, ...);

__attribute__((constructor)) static void lmcpu_init(void) {
    real_open = dlsym(RTLD_NEXT, "open");
    real_open64 = dlsym(RTLD_NEXT, "open64");
    real_openat = dlsym(RTLD_NEXT, "openat");
    real_openat64 = dlsym(RTLD_NEXT, "openat64");

    mkdir(REDIR_DIR, 0777);
    const char *names[] = {"possible", "present", "online", 0};
    for (int i = 0; names[i]; i++) {
        char path[256];
        snprintf(path, sizeof path, "%s/%s", REDIR_DIR, names[i]);
        FILE *f = fopen(path, "w");
        if (f) {
            fputs("0-1\n", f);  /* CPUs 0 and 1 -> 2 processors */
            fclose(f);
        }
    }
}

static const char *redirect(const char *path) {
    if (path && strncmp(path, CPU_PREFIX, sizeof(CPU_PREFIX) - 1) == 0) {
        const char *base = path + sizeof(CPU_PREFIX) - 1;
        if (strcmp(base, "possible") == 0) return REDIR_DIR "/possible";
        if (strcmp(base, "present") == 0) return REDIR_DIR "/present";
        if (strcmp(base, "online") == 0) return REDIR_DIR "/online";
    }
    return path;
}

static int mode_of(int flags, va_list ap) {
    return (flags & (O_CREAT | O_TMPFILE)) ? va_arg(ap, int) : 0;
}

int open(const char *path, int flags, ...) {
    va_list ap; va_start(ap, flags); int mode = mode_of(flags, ap); va_end(ap);
    return real_open(redirect(path), flags, mode);
}

int open64(const char *path, int flags, ...) {
    va_list ap; va_start(ap, flags); int mode = mode_of(flags, ap); va_end(ap);
    return real_open64(redirect(path), flags, mode);
}

int openat(int dirfd, const char *path, int flags, ...) {
    va_list ap; va_start(ap, flags); int mode = mode_of(flags, ap); va_end(ap);
    return real_openat(dirfd, redirect(path), flags, mode);
}

int openat64(int dirfd, const char *path, int flags, ...) {
    va_list ap; va_start(ap, flags); int mode = mode_of(flags, ap); va_end(ap);
    return real_openat64(dirfd, redirect(path), flags, mode);
}
