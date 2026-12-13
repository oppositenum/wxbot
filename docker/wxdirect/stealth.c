/* stealth.c —— 让微信看到的运行环境更像一台普通的 Linux 笔记本,而不是 Docker 容器。
 *
 * 随 libwxdirect.so 一起 LD_PRELOAD 进微信(含它拉起的子进程),只拦走 libc 的调用:
 *   - /.dockerenv、/run/.containerenv                      -> 不存在
 *   - /sys/class/dmi/id/ 下各文件 (实测微信登录时会整套读一遍)       -> 一套 arm64 笔记本(联想 ThinkPad X13s)的 DMI;
 *       序列号/UUID 这几个真机上只有 root 能读,普通用户读到 EACCES,这里同样
 *   - /proc/1/cgroup、/proc/self/cgroup                     -> systemd 桌面的样子
 *   - uname、/proc/version、/proc/sys/kernel/osrelease|version -> 普通 Ubuntu 内核串(去掉 linuxkit)
 *   - /proc/cpuinfo 里虚拟 CPU 的 implementer/part          -> Cortex-A78
 *   - /proc/self/maps 里的 libwxdirect/frida 行、/proc/self/environ 里的 LD_PRELOAD 项 -> 过滤掉
 * 直接用 syscall() 绕过 libc 的调用拦不到(装完用 strace 复测可以看出来)。
 * 关掉:创建文件 /home/wechat/.wxbot_no_stealth 后重启微信,不用重装库。
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/utsname.h>
#include <unistd.h>

#define EXPORT __attribute__((visibility("default")))

static int g_on = 1;

#define K_RELEASE "6.8.0-48-generic"
#define K_VERSION "#48-Ubuntu SMP PREEMPT_DYNAMIC Fri Sep 27 14:04:52 UTC 2024"
#define K_PROCVER "Linux version " K_RELEASE " (buildd@bos03-arm64-040) (aarch64-linux-gnu-gcc-13 (Ubuntu 13.2.0-23ubuntu4) 13.2.0, GNU ld (GNU Binutils for Ubuntu) 2.42) " K_VERSION "\n"

/* ---- DMI:读得出来的字段 / 只有 root 读得出来的字段 ---- */
static const struct { const char *name, *val; } DMI[] = {
    {"sys_vendor", "LENOVO"},
    {"product_name", "21BXS0LD00"},
    {"product_version", "ThinkPad X13s Gen 1"},
    {"product_family", "ThinkPad X13s Gen 1"},
    {"product_sku", "LENOVO_MT_21BX_BU_Think_FM_ThinkPad X13s Gen 1"},
    {"board_vendor", "LENOVO"},
    {"board_name", "21BXS0LD00"},
    {"board_version", "SDK0T76530 WIN"},
    {"board_asset_tag", "Not Available"},
    {"bios_vendor", "LENOVO"},
    {"bios_version", "N3HET81W (1.51 )"},
    {"bios_date", "02/14/2023"},
    {"bios_release", "1.51"},
    {"ec_firmware_release", "1.34"},
    {"chassis_vendor", "LENOVO"},
    {"chassis_type", "10"},
    {"chassis_version", "None"},
    {"chassis_asset_tag", "No Asset Information"},
    {"modalias", "dmi:bvnLENOVO:bvrN3HET81W(1.51):bd02/14/2023:br1.51:efr1.34:svnLENOVO:pn21BXS0LD00:"
                 "pvrThinkPadX13sGen1:rvnLENOVO:rn21BXS0LD00:rvrSDK0T76530WIN:cvnLENOVO:ct10:cvrNone:"
                 "skuLENOVO_MT_21BX_BU_Think_FM_ThinkPadX13sGen1:"},
};
static const char *DMI_ROOT_ONLY[] = {"product_serial", "product_uuid", "board_serial", "chassis_serial"};

/* ---------- 底层:不经过会被我们拦截的 libc 入口 ---------- */
static int raw_openat(int dfd, const char *p, int flags, mode_t mode) {
    return (int)syscall(SYS_openat, dfd, p, flags, mode);
}

static char *slurp(const char *path, size_t *n) {         /* 读整个(/proc 下 size 不可信)文件 */
    int fd = raw_openat(AT_FDCWD, path, O_RDONLY | O_CLOEXEC, 0);
    if (fd < 0) return NULL;
    size_t cap = 65536, len = 0;
    char *b = malloc(cap);
    for (;;) {
        if (len + 4096 > cap) { cap *= 2; b = realloc(b, cap); }
        ssize_t r = read(fd, b + len, cap - len - 1);
        if (r <= 0) break;
        len += (size_t)r;
    }
    close(fd);
    b[len] = 0;
    *n = len;
    return b;
}

static int memfd_with(const char *buf, size_t n, int oflags) {
    int fd = (int)syscall(SYS_memfd_create, "dconf", (oflags & O_CLOEXEC) ? 1u /*MFD_CLOEXEC*/ : 0u);
    if (fd < 0) return -1;
    size_t off = 0;
    while (off < n) {
        ssize_t w = write(fd, buf + off, n - off);
        if (w <= 0) { close(fd); return -1; }
        off += (size_t)w;
    }
    lseek(fd, 0, SEEK_SET);
    return fd;
}

/* ---------- 规则匹配 ---------- */
enum { A_NONE = 0, A_ENOENT, A_EACCES, A_FAKE };

static int is_dmi_dir(const char *p, const char **name) {
    static const char *pre[] = {"/sys/class/dmi/id/", "/sys/devices/virtual/dmi/id/"};
    for (int i = 0; i < 2; i++) {
        size_t l = strlen(pre[i]);
        if (!strncmp(p, pre[i], l) && p[l] && !strchr(p + l, '/')) { *name = p + l; return 1; }
    }
    return 0;
}

/* /proc/<self|pid|thread-self>/<tail> -> 匹配返回 1,pid 是我们自己才算 */
static int proc_self(const char *p, const char *tail) {
    if (strncmp(p, "/proc/", 6)) return 0;
    const char *q = p + 6;
    if (!strncmp(q, "self/", 5)) q += 5;
    else if (!strncmp(q, "thread-self/", 12)) q += 12;
    else {
        char *e;
        long v = strtol(q, &e, 10);
        if (e == q || *e != '/' || v != (long)getpid()) return 0;
        q = e + 1;
    }
    return !strcmp(q, tail);
}

static char *drop_lines(char *in, size_t n, const char *k1, const char *k2, size_t *outn) {
    char *out = malloc(n + 1), *o = out;
    for (char *l = in; *l;) {
        char *nl = strchr(l, '\n');
        size_t len = nl ? (size_t)(nl - l) + 1 : strlen(l);
        char save = l[len];
        l[len] = 0;
        int drop = (k1 && strstr(l, k1)) || (k2 && strstr(l, k2));
        l[len] = save;
        if (!drop) { memcpy(o, l, len); o += len; }
        l += len;
    }
    *o = 0;
    *outn = (size_t)(o - out);
    return out;
}

static char *cpuinfo_fix(char *in, size_t n, size_t *outn) {
    char *out = malloc(n + 256), *o = out;
    for (char *l = in; *l;) {
        char *nl = strchr(l, '\n');
        size_t len = nl ? (size_t)(nl - l) + 1 : strlen(l);
        const char *rep = NULL;
        if (!strncmp(l, "CPU implementer", 15)) rep = "CPU implementer\t: 0x41\n";
        else if (!strncmp(l, "CPU part", 8)) rep = "CPU part\t: 0xd41\n";
        else if (!strncmp(l, "CPU variant", 11)) rep = "CPU variant\t: 0x1\n";
        if (rep) { size_t rl = strlen(rep); memcpy(o, rep, rl); o += rl; }
        else { memcpy(o, l, len); o += len; }
        l += len;
    }
    *o = 0;
    *outn = (size_t)(o - out);
    return out;
}

/* 分类 path。A_FAKE 时 buf、len 是 malloc 出来的内容。stat_only 时不真去读文件内容 */
static int classify(const char *p, char **buf, size_t *len, int want_content) {
    *buf = NULL; *len = 0;
    if (!g_on || !p || p[0] != '/') return A_NONE;
    if (!strcmp(p, "/.dockerenv") || !strcmp(p, "/run/.containerenv")) return A_ENOENT;

    const char *name;
    if (is_dmi_dir(p, &name)) {
        for (size_t i = 0; i < sizeof DMI_ROOT_ONLY / sizeof *DMI_ROOT_ONLY; i++)
            if (!strcmp(name, DMI_ROOT_ONLY[i])) return geteuid() == 0 ? A_ENOENT : A_EACCES;
        for (size_t i = 0; i < sizeof DMI / sizeof *DMI; i++)
            if (!strcmp(name, DMI[i].name)) {
                if (want_content) {
                    size_t l = strlen(DMI[i].val);
                    *buf = malloc(l + 2); memcpy(*buf, DMI[i].val, l); (*buf)[l] = '\n'; (*buf)[l + 1] = 0;
                    *len = l + 1;
                }
                return A_FAKE;
            }
        return A_NONE;
    }

    const char *txt = NULL;
    if (!strcmp(p, "/proc/1/cgroup")) txt = "0::/init.scope\n";
    else if (!strcmp(p, "/proc/version")) txt = K_PROCVER;
    else if (!strcmp(p, "/proc/sys/kernel/osrelease")) txt = K_RELEASE "\n";
    else if (!strcmp(p, "/proc/sys/kernel/version")) txt = K_VERSION "\n";
    else if (!strcmp(p, "/proc/version_signature")) txt = "Ubuntu 6.8.0-48.48-generic 6.8.12\n";
    if (txt) {
        if (want_content) { *len = strlen(txt); *buf = strdup(txt); }
        return A_FAKE;
    }
    if (proc_self(p, "cgroup")) {
        if (want_content) {
            char t[128];
            *len = (size_t)snprintf(t, sizeof t, "0::/user.slice/user-%u.slice/session-2.scope\n", (unsigned)getuid());
            *buf = strdup(t);
        }
        return A_FAKE;
    }
    int maps = proc_self(p, "maps") || proc_self(p, "smaps");
    int env = proc_self(p, "environ");
    int cpu = !strcmp(p, "/proc/cpuinfo");
    if (maps || env || cpu) {
        if (!want_content) return A_NONE;                    /* stat 之类照真的 */
        size_t n; char *raw = slurp(p, &n);
        if (!raw) return A_NONE;
        if (maps) *buf = drop_lines(raw, n, "wxdirect", "frida", len);
        else if (cpu) *buf = cpuinfo_fix(raw, n, len);
        else {                                               /* environ 是 \0 分隔 */
            char *out = malloc(n + 1), *o = out;
            for (size_t i = 0; i < n;) {
                size_t l = strlen(raw + i) + 1;
                if (strncmp(raw + i, "LD_PRELOAD=", 11)) { memcpy(o, raw + i, l); o += l; }
                i += l;
            }
            *buf = out; *len = (size_t)(o - out);
        }
        free(raw);
        return A_FAKE;
    }
    return A_NONE;
}

static int fake_open(const char *p, int flags, int *res_errno) {
    if ((flags & O_ACCMODE) != O_RDONLY || (flags & (O_CREAT | O_DIRECTORY))) return -2;   /* -2: 不处理 */
    char *buf; size_t len;
    int a = classify(p, &buf, &len, 1);
    if (a == A_NONE) return -2;
    if (a == A_ENOENT) { *res_errno = ENOENT; return -1; }
    if (a == A_EACCES) { *res_errno = EACCES; return -1; }
    int fd = memfd_with(buf, len, flags);
    free(buf);
    if (fd < 0) return -2;                                    /* memfd 失败就回落到真的 */
    return fd;
}

/* ---------- open 家族 ---------- */
static int do_open(int dfd, const char *p, int flags, mode_t mode) {
    if (g_on && p && p[0] == '/') {
        int e = 0, r = fake_open(p, flags, &e);
        if (r != -2) { if (r < 0) errno = e; return r; }
    }
    return raw_openat(dfd, p, flags, mode);
}
#define OPEN_ARGS \
    mode_t mode = 0; \
    if ((flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE) { va_list ap; va_start(ap, flags); mode = va_arg(ap, mode_t); va_end(ap); }
EXPORT int open(const char *p, int flags, ...) { OPEN_ARGS; return do_open(AT_FDCWD, p, flags, mode); }
EXPORT int open64(const char *p, int flags, ...) { OPEN_ARGS; return do_open(AT_FDCWD, p, flags, mode); }
EXPORT int openat(int d, const char *p, int flags, ...) { OPEN_ARGS; return do_open(d, p, flags, mode); }
EXPORT int openat64(int d, const char *p, int flags, ...) { OPEN_ARGS; return do_open(d, p, flags, mode); }

static FILE *(*r_fopen)(const char *, const char *);
static FILE *(*r_fopen64)(const char *, const char *);
static FILE *do_fopen(const char *p, const char *m, FILE *(**real)(const char *, const char *), const char *sym) {
    if (g_on && p && p[0] == '/' && m && m[0] == 'r' && !strchr(m, '+')) {
        int e = 0, fd = fake_open(p, O_RDONLY | O_CLOEXEC, &e);
        if (fd >= 0) { FILE *f = fdopen(fd, "r"); if (f) return f; close(fd); }
        else if (fd == -1) { errno = e; return NULL; }
    }
    if (!*real) *real = (FILE * (*)(const char *, const char *)) dlsym(RTLD_NEXT, sym);
    return (*real)(p, m);
}
EXPORT FILE *fopen(const char *p, const char *m) { return do_fopen(p, m, &r_fopen, "fopen"); }
EXPORT FILE *fopen64(const char *p, const char *m) { return do_fopen(p, m, &r_fopen64, "fopen64"); }

/* ---------- 存在性 / stat 家族 ---------- */
static int deny_for_access(const char *p, int mode) {         /* 返回 0=放行真的,否则 -1 并已设 errno */
    char *b; size_t l;
    int a = classify(p, &b, &l, 0);
    if (a == A_ENOENT) { errno = ENOENT; return -1; }
    if (a == A_EACCES) { if (mode & (R_OK | W_OK | X_OK)) { errno = EACCES; return -1; } return 0; }
    if (a == A_FAKE) { if (mode & (W_OK | X_OK)) { errno = EACCES; return -1; } return 0; }
    return 1;                                                  /* 不归我们管 */
}
EXPORT int access(const char *p, int mode) {
    if (p && p[0] == '/') { int r = deny_for_access(p, mode); if (r <= 0) return r; }
    return (int)syscall(SYS_faccessat, AT_FDCWD, p, mode);
}
EXPORT int faccessat(int d, const char *p, int mode, int flags) {
    if (p && p[0] == '/') { int r = deny_for_access(p, mode); if (r <= 0) return r; }
    return (int)syscall(SYS_faccessat, d, p, mode);   /* flags 对绝对路径无影响 */
}

static int fake_stat(const char *p, struct stat *st) {          /* 0=已填 -1=已设 errno 失败 1=不归我们管 */
    char *b; size_t l;
    int a = classify(p, &b, &l, 0);
    if (a == A_NONE) return 1;
    if (a == A_ENOENT) { errno = ENOENT; return -1; }
    int fd = memfd_with("", 0, O_CLOEXEC);
    if (fd < 0) return 1;
    int r = fstat(fd, st);
    close(fd);
    if (r) return 1;
    st->st_mode = S_IFREG | (a == A_EACCES ? 0400 : 0444);
    st->st_size = (strstr(p, "/dmi/id/") ? 4096 : 0);
    st->st_uid = a == A_EACCES ? 0 : st->st_uid;
    return 0;
}
static int do_stat(int d, const char *p, struct stat *st, int flags) {
    if (p && p[0] == '/') { int r = fake_stat(p, st); if (r <= 0) return r; }
    return (int)syscall(SYS_newfstatat, d, p, st, flags);
}
EXPORT int stat(const char *p, struct stat *st) { return do_stat(AT_FDCWD, p, st, 0); }
EXPORT int lstat(const char *p, struct stat *st) { return do_stat(AT_FDCWD, p, st, AT_SYMLINK_NOFOLLOW); }
EXPORT int fstatat(int d, const char *p, struct stat *st, int f) { return do_stat(d, p, st, f); }
/* aarch64 上 struct stat 与 struct stat64 布局相同 */
EXPORT int stat64(const char *p, struct stat64 *st) { return do_stat(AT_FDCWD, p, (struct stat *)st, 0); }
EXPORT int lstat64(const char *p, struct stat64 *st) { return do_stat(AT_FDCWD, p, (struct stat *)st, AT_SYMLINK_NOFOLLOW); }
EXPORT int fstatat64(int d, const char *p, struct stat64 *st, int f) { return do_stat(d, p, (struct stat *)st, f); }

EXPORT int statx(int d, const char *p, int flags, unsigned int mask, struct statx *buf) {
    if (g_on && p && p[0] == '/') {
        char *b; size_t l;
        if (classify(p, &b, &l, 0) == A_ENOENT) { errno = ENOENT; return -1; }
    }
    return (int)syscall(SYS_statx, d, p, flags, mask, buf);
}

/* ---------- uname ---------- */
EXPORT int uname(struct utsname *u) {
    long r = syscall(SYS_uname, u);
    if (r == 0 && g_on) {
        strncpy(u->release, K_RELEASE, sizeof u->release - 1);
        strncpy(u->version, K_VERSION, sizeof u->version - 1);
        u->release[sizeof u->release - 1] = u->version[sizeof u->version - 1] = 0;
    }
    return (int)r;
}

__attribute__((constructor)) static void stealth_init(void) {
    if (syscall(SYS_faccessat, AT_FDCWD, "/home/wechat/.wxbot_no_stealth", F_OK) == 0) g_on = 0;
}
