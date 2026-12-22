// エキスパートのシャード (-00001-of-) への O_DIRECT の open だけを EINVAL にする LD_PRELOAD 用の差し込み (O_DIRECT 非対応のファイルシステムの再現)。
// シャード2 (n-gram 表) は Strata の DirectFile が O_DIRECT を必須とするため対象外 (拒否すると変更と無関係に起動しない)。
// ビルド: gcc -shared -fPIC -O2 -o refuse_o_direct.so refuse_o_direct.c -ldl
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <string.h>
#include <sys/types.h>

static int refuse(const char *p, int f) { return (f & O_DIRECT) && p && strstr(p, "-00001-of-"); }

#define WRAP(name)                                                                   \
    int name(const char *p, int f, ...) {                                            \
        static int (*real)(const char *, int, ...);                                  \
        if (!real) real = (int (*)(const char *, int, ...)) dlsym(RTLD_NEXT, #name); \
        mode_t m = 0;                                                                \
        if (f & O_CREAT) { va_list a; va_start(a, f); m = va_arg(a, mode_t); va_end(a); } \
        if (refuse(p, f)) { errno = EINVAL; return -1; }                             \
        return real(p, f, m);                                                        \
    }
WRAP(open)
WRAP(open64)
