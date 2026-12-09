/*
 * wxdirect —— 微信直发原生库(替代 Frida 运行时注入)。
 *
 * 用 LD_PRELOAD 在微信启动时加载进微信进程,不做 ptrace、不带 frida/gum 线程或字样。
 * 对外开一个本地 unix socket(默认 /tmp/wxdirect.sock),Python 后端(core/direct_send_native.py)
 * 下发发送/撤回命令。真正调用微信内部函数的逻辑(f_call / 服务定位 / co_launch)和原来的
 * Frida CModule 一字不差,只是把 Frida 的内存分配、std::string 构造、x8 跳板改成了 C。
 *
 * 仅适配 req.style=maker + revoke.style=batch 的版本(4.1.13);偏移来自 wxdirect_offsets.h
 * (由 docker/wxdirect/gen_offsets.py 从 core/direct_send_profiles.py 生成)。
 *
 * 编译: aarch64 gcc -shared -fPIC -O2 -o libwxdirect.so wxdirect.c -lpthread
 */
#define _GNU_SOURCE
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <pthread.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/stat.h>

#include "wxdirect_offsets.h"

/* ---------------- 模块基址 ---------------- */
static uintptr_t g_base = 0;

static uintptr_t find_base(void) {
    char exe[512];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (n <= 0) return 0;
    exe[n] = 0;
    FILE *fp = fopen("/proc/self/maps", "r");
    if (!fp) return 0;
    char line[1024];
    uintptr_t lo = 0;
    while (fgets(line, sizeof(line), fp)) {
        char *path = strchr(line, '/');
        if (!path) continue;
        size_t L = strlen(path);
        while (L && (path[L - 1] == '\n' || path[L - 1] == ' ')) path[--L] = 0;
        if (strcmp(path, exe) != 0) continue;
        uintptr_t start = (uintptr_t)strtoull(line, NULL, 16);
        if (!lo || start < lo) lo = start;
    }
    fclose(fp);
    return lo;
}

#define A(off) ((void*)(g_base + (off)))   /* 模块内偏移 → 运行时绝对地址 */

/* ---------------- x8 返回跳板 ----------------
 * 很多微信函数经 x8 传结构体返回地址;编译器不会替我们设 x8,
 * 所以生成 "mov x8, xN; ldr x16,[pc,#8]; br x16; .quad target" 的小跳板。
 */
static uint8_t *g_tramp_page = NULL;
static size_t g_tramp_used = 0;

static void *make_tramp(uintptr_t target, int argreg /* 4 或 5 */) {
    if (!g_tramp_page) {
        g_tramp_page = mmap(NULL, 0x4000, PROT_READ | PROT_WRITE | PROT_EXEC,
                            MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (g_tramp_page == MAP_FAILED) { g_tramp_page = NULL; return NULL; }
    }
    uint8_t *p = g_tramp_page + g_tramp_used;
    g_tramp_used += 32;
    uint32_t *w = (uint32_t *)p;
    w[0] = (argreg == 5) ? 0xAA0503E8u : 0xAA0403E8u;   /* mov x8, x4|x5 */
    w[1] = 0x58000050u;                                 /* ldr x16, [pc,#8] */
    w[2] = 0xD61F0200u;                                 /* br x16 */
    *(uint64_t *)(p + 12) = (uint64_t)target;
    __builtin___clear_cache((char *)p, (char *)p + 32);
    return p;
}

/* ---------------- 全局槽位(和原 Frida CModule 的 g[]/g_* 对应) ---------------- */
static uint64_t G[64];
static void *VT[9];

/* 经跳板调用的目标(x8 返回) */
static void *g_send, *g_ta, *g_tb, *g_tc, *g_launch, *g_tr, *g_mbl, *g_rv, *g_cv;
/* 直接调用 / 当数据用 */
#ifdef HAVE_PIN
static void *g_tp, *g_settop;
typedef void (*settop_fn)(void *, void *, uint64_t);
#endif
static void *g_rc, *g_sa, *g_svcvt, *g_rvvt, *g_new, *g_ti;

typedef void (*x8_fn)(void *, void *, void *, void *, void *);
typedef void (*x8_fn3)(void *, void *, uint64_t, uint64_t, void *);
typedef void (*fn2)(void *, void *);
typedef void *(*new_fn)(unsigned long);

/* ---------------- 任务对象(co_launch 在业务协程里回调) ---------------- */
struct F { void **vt; };
static void f_dtor(struct F *s) { (void)s; }
static void *f_clone0(struct F *s) { struct F *n = (struct F *)((new_fn)g_new)(16); n->vt = s->vt; return n; }
static void f_clone1(struct F *s, struct F *p) { p->vt = s->vt; }
static void f_destroy(struct F *s) { (void)s; }
static void *f_target(struct F *s, void *ti) { (void)s; (void)ti; return 0; }
static void *f_target_type(struct F *s) { (void)s; return g_ti; }

#ifdef HAVE_DL
typedef uint64_t (*dl_fn)(void *);
static void *g_dlstart;
#endif

/* f_call —— 逐字移植自 direct_send_agent.js 的 CModule。见该文件注释。 */
static void f_call(struct F *s) {
    (void)s;
    G[3]++;
#ifdef HAVE_DL
    if (G[16] == 7) {   /* 视频下载:mars::cdn StartC2CDownload(taskinfo),不需要服务定位 */
        G[12] = ((dl_fn)g_dlstart)((void *)G[56]);
        G[2]++; G[11] = 9; return;
    }
#endif
    uint64_t *w = (uint64_t *)G[15];
    uint64_t *a = &w[0], *b = &w[8], *c = &w[16];
    ((x8_fn)g_ta)(0, 0, 0, 0, a); if (!a[0]) { G[11] = 1; return; }
    ((x8_fn)g_tb)((void *)a[0], 0, 0, 0, b); if (!b[0]) { G[11] = 2; return; }
#ifdef HAVE_PIN
    if (G[16] == 4) {   /* 置顶:联系人服务 + SetTop(svc, &用户名, bool) */
        ((x8_fn)g_tp)((void *)b[0], 0, 0, 0, c); if (!c[0]) { G[11] = 3; return; }
        ((settop_fn)g_settop)((void *)c[0], (void *)G[30], G[31] & 1);
        G[2]++; G[11] = 9; return;
    }
#endif
#ifdef HAVE_FWD
    if (G[16] == 6) {   /* 合并转发:new 一个真 Req(ctor),FWD_ROWS=vector<shared_ptr<行>>,FWD_LIST=vector<消息引用> */
        unsigned char *m = (unsigned char *)G[33];
        unsigned char *row = (unsigned char *)G[34];
        uint64_t n = G[53]; const uint64_t *pr = (const uint64_t *)G[52];
        ((x8_fn)g_tc)((void *)b[0], 0, 0, 0, c); if (!c[0]) { G[11] = 3; return; }
        if (*(uint64_t *)c[0] != (uint64_t)g_svcvt) { G[11] = 4; return; }
        uint64_t *sps = calloc(n ? n : 1, 16);
        unsigned char *els = calloc(n ? n : 1, 0x48);
        for (uint64_t i = 0; i < n; i++) {
            memset(m, 0, 0x400);
            ((x8_fn3)g_mbl)((void *)c[0], (void *)G[30], pr[2 * i], pr[2 * i + 1], (void *)m);
            if (!m[G[40]]) { G[11] = 5; return; }
            memset(row, 0, RV_ROWSIZE);
            ((x8_fn)g_cv)((void *)m, 0, 0, 0, (void *)row);
            uint64_t *rb = calloc(1, 0x18 + RV_ROWSIZE + 0x40);
            rb[1] = 0x40000000; rb[2] = 0x40000000;           /* 引用计数给大,永不释放 */
            memcpy((char *)rb + 0x18, row, RV_ROWSIZE);
            sps[2 * i] = (uint64_t)rb + 0x18; sps[2 * i + 1] = (uint64_t)rb;
            unsigned char *el = els + 0x48 * i;
            ((fn2)g_sa)(el, (void *)G[30]);
            uint32_t tm = *(uint32_t *)(row + G[45]), lid = *(uint32_t *)(row + G[46]);
            *(uint32_t *)(el + 0x18) = tm; *(uint32_t *)(el + 0x1c) = lid;
            *(uint64_t *)(el + 0x20) = (uint64_t)tm * 1000;
            *(uint64_t *)(el + 0x40) = *(uint64_t *)(row + G[47]);
        }
        unsigned char *blk = ((new_fn)g_new)(0x18 + FWD_REQSIZE + 0x40);
        memset(blk, 0, 0x18 + FWD_REQSIZE + 0x40);
        ((void (*)(void *))A(FWD_CTOR))(blk);
        unsigned char *q6 = blk + 0x18;
        ((fn2)g_sa)(q6 + FLD_TO, (void *)G[38]);
        *(uint32_t *)(q6 + FLD_ONE) = 1; *(uint32_t *)(q6 + FLD_SEVEN) = 7;
        *(uint32_t *)(q6 + FLD_TYPE) = 49; *(uint32_t *)(q6 + FLD_SUB) = 19;
        uint64_t *v9 = (uint64_t *)(q6 + FWD_ROWS);
        v9[0] = (uint64_t)sps; v9[1] = v9[2] = (uint64_t)(sps + 2 * n);
        uint64_t *v6 = (uint64_t *)(q6 + FWD_LIST);
        v6[0] = (uint64_t)els; v6[1] = v6[2] = (uint64_t)(els + 0x48 * n);
        uint64_t *spq = calloc(1, 16);
        spq[0] = (uint64_t)q6; spq[1] = (uint64_t)blk;
        ((x8_fn)g_send)((void *)c[0], (void *)spq, 0, 0, (void *)&w[32]); G[2]++; G[11] = 9; return;
    }
#endif
    if (G[16] == 2 || G[16] == 3) {
        unsigned char *m = (unsigned char *)G[33];
        unsigned char *row = (unsigned char *)G[34];
        ((x8_fn)g_tc)((void *)b[0], 0, 0, 0, c); if (!c[0]) { G[11] = 3; return; }
        if (*(uint64_t *)c[0] != (uint64_t)g_svcvt) { G[11] = 4; return; }
        ((x8_fn3)g_mbl)((void *)c[0], (void *)G[30], G[31], G[32], (void *)m);
        if (!m[G[40]]) { G[11] = 5; return; }
        ((x8_fn)g_cv)((void *)m, 0, 0, 0, (void *)row);
        if (G[37]) ((fn2)g_sa)((void *)(row + G[44]), (void *)G[37]);
        if (G[16] == 2) {
            uint64_t *r = &w[24], *vec = (uint64_t *)G[35];
            ((x8_fn)g_tr)((void *)b[0], 0, 0, 0, r); if (!r[0]) { G[11] = 6; return; }
            if (*(uint64_t *)r[0] != (uint64_t)g_rvvt) { G[11] = 7; return; }
            vec[0] = (uint64_t)row; vec[1] = (uint64_t)(row + G[41]); vec[2] = vec[1];
            ((x8_fn)g_rv)((void *)r[0], (void *)vec, 0, 0, (void *)&w[32]);
            G[12] = w[32]; G[13] = w[33]; G[14] = w[34]; G[2]++; G[11] = 9; return;
        }
        unsigned char *q = (unsigned char *)G[36];
        ((fn2)g_rc)((void *)(q + G[42]), (void *)row); q[G[43]] = 1;
        *(uint32_t *)(q + G[48]) = *(uint32_t *)(row + G[45]);
        *(uint32_t *)(q + G[49]) = *(uint32_t *)(row + G[46]);
        *(uint64_t *)(q + G[50]) = *(uint64_t *)(row + G[47]);
        q[G[51]] = 1;
        ((x8_fn)g_send)((void *)c[0], (void *)G[1], 0, 0, (void *)&w[32]); G[2]++; G[11] = 9; return;
    }
    ((x8_fn)g_tc)((void *)b[0], 0, 0, 0, c); if (!c[0]) { G[11] = 3; return; }
    if (*(uint64_t *)c[0] != (uint64_t)g_svcvt) { G[11] = 4; return; }
    ((x8_fn)g_send)((void *)c[0], (void *)G[1], 0, 0, (void *)&w[32]); G[2]++; G[11] = 9;
}

static void do_launch(void *ex, void *loc, void *fnstore, uint64_t *out) {
    ((x8_fn)g_launch)(ex, loc, fnstore, (void *)1, (void *)&out[3]);
}

/* ---------------- 内存持有(防止仍在用的缓冲区被释放) ---------------- */
#define RING 256
static void **g_ring[RING];     /* 每格是一个以 NULL 结尾的指针数组(malloc) */
static int g_ring_i = 0;

struct bag { void **p; int n, cap; };
static void bag_add(struct bag *g, void *x) {
    if (g->n + 2 > g->cap) { g->cap = g->cap ? g->cap * 2 : 16; g->p = realloc(g->p, g->cap * sizeof(void *)); }
    g->p[g->n++] = x;
}
static void *balloc(struct bag *g, size_t n) { void *p = calloc(1, n); bag_add(g, p); return p; }

static void ring_push(struct bag *g) {
    g->p[g->n] = NULL;
    void **old = g_ring[g_ring_i];
    if (old) { for (void **q = old; *q; q++) free(*q); free(old); }
    g_ring[g_ring_i] = g->p;
    g_ring_i = (g_ring_i + 1) % RING;
    g->p = NULL; g->n = g->cap = 0;
}

/* FOREVER:撤回/引用用到的 Msg、消息行、控制块,微信可能长期持有,永不释放 */
static void keep_forever(struct bag *g) {
    /* 直接丢弃 bag 的管理数组即可;里面的 malloc 块永不 free */
    free(g->p); g->p = NULL; g->n = g->cap = 0;
}

/* ---------------- libc++ std::string 辅助 ---------------- */

/* 造一个长串头 {cap|1, size, ptr};data 必须活到 strAssign 拷走为止(放 bag) */
static void *long_str(struct bag *g, const char *bytes, size_t n) {
    char *data = balloc(g, n + 1);
    memcpy(data, bytes, n); data[n] = 0;
    uint64_t *h = balloc(g, 24);
    h[0] = (uint64_t)((n + 16) | 1);
    h[1] = (uint64_t)n;
    ((void **)h)[2] = data;
    return h;
}
static int read_str_eq(void *p, const char *s, size_t n) {
    unsigned char *b = (unsigned char *)p;
    const char *d; size_t len;
    if (b[0] & 1) { len = *(uint64_t *)(b + 8); d = *(char **)(b + 16); }
    else { len = b[0] >> 1; d = (char *)(b + 1); }
    return len == n && memcmp(d, s, n) == 0;
}

/* ---------------- 执行器 / 登录态 ---------------- */
static void *executor(void) {
    void *ctx = *(void **)A(OFF_APPCTX);
    if (!ctx) return NULL;
    return *(void **)((char *)ctx + EXEC_OFF);
}
static int logged_in(void *ex) {
    return ex && *(void **)((char *)ex + 0x10);
}

/* ---------------- 创建请求对象(maker 风格) ---------------- */
static void *g_mk_text, *g_mk_image, *g_mk_video, *g_mk_file, *g_mk_voice;

/* maker(NULL,NULL,NULL,NULL, sp[x8]) → *sp = shared_ptr{obj, ctrl} */
static void *new_req(void *maker, struct bag *g, void ***out_sp) {
    void **sp = balloc(g, 16);
    ((x8_fn)maker)(NULL, NULL, NULL, NULL, sp);
    *out_sp = sp;
    return sp[0];
}

static const char *base_name(const char *p) {
    const char *s = strrchr(p, '/');
    return s ? s + 1 : p;
}

/* 字段写入(偏移来自头文件) */
static void set_u32(void *obj, uintptr_t off, uint32_t v) { *(uint32_t *)((char *)obj + off) = v; }

/* build:文字/图片/视频/文件。返回 obj,sp 经 *out_sp。失败返回 NULL。 */
struct req { void *obj; void **sp; };
static int build(int kind, const char *to, size_t to_n, const char *payload, size_t pl_n,
                 uint64_t size, struct bag *g, struct req *out) {
    void *maker; int type; uintptr_t field;
    switch (kind) {
        case 0: maker = g_mk_text;  type = 1;  field = FLD_CONTENT; break;  /* text */
        case 1: maker = g_mk_image; type = 3;  field = FLD_PATH;    break;
        case 2: maker = g_mk_video; type = 43; field = FLD_PATH;    break;
        case 3: maker = g_mk_file;  type = 49; field = FLD_PATH;    break;
        default: return 0;
    }
    void **sp; void *obj = new_req(maker, g, &sp);
    if (!obj) return 0;
    ((fn2)g_sa)((char *)obj + FLD_TO, long_str(g, to, to_n));
    ((fn2)g_sa)((char *)obj + field, long_str(g, payload, pl_n));
    if (kind != 0) ((fn2)g_sa)((char *)obj + FLD_FILENAME,
                               long_str(g, base_name(payload), strlen(base_name(payload))));
    set_u32(obj, FLD_ONE, 1); set_u32(obj, FLD_SEVEN, 7);
    set_u32(obj, FLD_TYPE, type);
    if (kind == 3) set_u32(obj, FLD_SUB, 6);
    set_u32(obj, FLD_LEN, kind == 0 ? (uint32_t)pl_n : (uint32_t)size);
    if (kind == 2) *(uint8_t *)((char *)obj + VIDEO_FLAG_OFF) = VIDEO_FLAG_VAL;
    if (!read_str_eq((char *)obj + FLD_TO, to, to_n) ||
        !read_str_eq((char *)obj + field, payload, pl_n)) return 0;
    out->obj = obj; out->sp = sp;
    return 1;
}

/* ---------------- 协程投递 ---------------- */
/* 公共:设好 work/步进槽,投递任务。 */
static void launch(void *ex, void **sp, struct bag *g) {
    void *fobj = balloc(g, 16);  ((void **)fobj)[0] = VT;
    void *fstore = balloc(g, 0x40); ((void **)fstore)[4] = fobj;           /* +0x20 */
    char *file = balloc(g, 16); strcpy(file, "bot_direct.cc");
    char *func = balloc(g, 16); strcpy(func, "BotDirectSend");
    void *loc = balloc(g, 0x80);
    ((void **)loc)[0] = file; ((void **)loc)[1] = func; *(uint32_t *)((char *)loc + 16) = 1;
    uint64_t *out = balloc(g, 0x40);   /* co_launch 的 x8 返回写到 out[3](偏移 24) */
    uint64_t *work = balloc(g, 0x400);
    G[1] = (uint64_t)sp;
    G[15] = (uint64_t)work;
    do_launch(ex, loc, fstore, out);
}

/* ---------------- 结果轮询 ---------------- */
struct poll_r { uint32_t step; uint64_t calls, result, raw0, raw1, raw2; };
static void poll_now(struct poll_r *r) {
    r->step = (uint32_t)G[11]; r->calls = G[3]; r->result = G[12];
    r->raw0 = G[12]; r->raw1 = G[13]; r->raw2 = G[14];
}

/* ---------------- 发送各类 ---------------- */
static pthread_mutex_t g_mx = PTHREAD_MUTEX_INITIALIZER;

/* 每次发送前清步进槽 */
static void reset_slots(void) { G[11] = 0; G[12] = G[13] = G[14] = 0; G[16] = 0; }

/* 返回 0=ok(已投递) 非0=错误码字符串经 *err */
static const char *do_send(int kind, const char *to, size_t to_n, const char *payload, size_t pl_n,
                           uint64_t size, const char **at, int n_at,
                           int has_quote, const char *qname, size_t qname_n,
                           uint64_t q_localid, uint64_t q_createtime, uint64_t *calls_out) {
    void *ex = executor();
    if (!logged_in(ex)) return "not_logged_in";
    struct bag g = {0};
    struct req rq;
    if (!build(kind, to, to_n, payload, pl_n, size, &g, &rq)) { ring_push(&g); return "request_mismatch"; }
    reset_slots();
    if (kind == 0 && n_at > 0) {
        /* 逗号拼接 at 列表 */
        size_t tot = 0; for (int i = 0; i < n_at; i++) tot += strlen(at[i]) + 1;
        char *csv = balloc(&g, tot + 1); csv[0] = 0;
        for (int i = 0; i < n_at; i++) { if (i) strcat(csv, ","); strcat(csv, at[i]); }
        ((fn2)g_sa)((char *)rq.obj + FLD_ATLIST, long_str(&g, csv, strlen(csv)));
    }
    uint64_t c0 = G[3];
    if (kind == 0 && has_quote) {
        set_u32(rq.obj, FLD_TYPE, Q_TYPE); set_u32(rq.obj, FLD_SUB, Q_SUB);
        ((fn2)g_sa)((char *)rq.obj + Q_CHAT, long_str(&g, to, to_n));
        ((fn2)g_sa)((char *)rq.obj + Q_MD5, long_str(&g, "d41d8cd98f00b204e9800998ecf8427e", 32));
        /* mode 3:载入被引用消息的行,拼引用 */
        struct bag fg = {0};
        G[16] = 3;
        G[30] = (uint64_t)long_str(&fg, to, to_n);
        G[31] = q_localid; G[32] = q_createtime;
        G[33] = (uint64_t)balloc(&fg, 0x400);
        G[34] = (uint64_t)balloc(&fg, RV_ROWSIZE + 0x40);
        G[35] = (uint64_t)balloc(&fg, 0x20);
        G[36] = (uint64_t)rq.obj;
        G[37] = (uint64_t)(qname && qname_n ? long_str(&fg, qname, qname_n) : NULL);
        const uint64_t go[12] = { RV_MSGFOUND, RV_ROWSIZE, Q_ROWOFF, Q_ROWSET, ROW_DISPNAME, ROW_TIME,
                                  ROW_LOCALID, ROW_SORTSEQ, Q_TIME, Q_LOCALID, Q_SORTSEQ, Q_FLAG };
        for (int i = 0; i < 12; i++) G[40 + i] = go[i];
        launch(ex, rq.sp, &g);
        keep_forever(&g); keep_forever(&fg);   /* 引用的行/Msg 永不释放 */
        *calls_out = c0;
        return NULL;
    }
    launch(ex, rq.sp, &g);
    ring_push(&g);
    *calls_out = c0;
    return NULL;
}

/* 语音条 */
static const char *do_voice(const char *to, size_t to_n, const char *silk_path,
                            uint32_t ms, uint64_t *calls_out) {
    if (!g_mk_voice) return "voice_unsupported";
    void *ex = executor();
    if (!logged_in(ex)) return "not_logged_in";
    /* 读 SILK */
    int fd = open(silk_path, O_RDONLY);
    if (fd < 0) return "no_file";
    struct stat st; fstat(fd, &st);
    size_t n = st.st_size;
    struct bag g = {0};
    char *buf = balloc(&g, n ? n : 1);
    if (read(fd, buf, n) != (ssize_t)n) { close(fd); ring_push(&g); return "bad_audio"; }
    close(fd);
    uint64_t *data = balloc(&g, 24);
    data[0] = (uint64_t)((n + 16) | 1); data[1] = n; ((void **)data)[2] = buf;
    uint32_t *msp = balloc(&g, 8); *msp = ms;
    /* info = {u32 fmt, u32 a, u64 b, u8 0, string ""} */
    char *info = balloc(&g, 0x30);
    *(uint32_t *)info = VOICE_FMT; *(uint32_t *)(info + 4) = VOICE_A; *(uint64_t *)(info + 8) = VOICE_B;
    void **sp = balloc(&g, 16);
    /* voice maker:x1=&to x2=&data x3=&ms x4=&info x8=sp(第6参) */
    void *to_s = long_str(&g, to, to_n);
    typedef void (*vmk)(void *, void *, void *, void *, void *, void *);
    ((vmk)g_mk_voice)(NULL, to_s, data, msp, info, sp);
    void *obj = sp[0];
    if (!obj) { ring_push(&g); return "request_mismatch"; }
    set_u32(obj, FLD_ONE, 1); set_u32(obj, FLD_SEVEN, 7); set_u32(obj, FLD_TYPE, 34);
    if (!read_str_eq((char *)obj + FLD_TO, to, to_n) ||
        *(uint64_t *)((char *)obj + FLD_VOICEDATA + 8) != n) { ring_push(&g); return "request_mismatch"; }
    reset_slots();
    uint64_t c0 = G[3];
    launch(ex, sp, &g);
    ring_push(&g);
    *calls_out = c0;
    return NULL;
}

/* 撤回(batch):载入消息行后交给批量撤回 */
static const char *do_revoke(const char *chat, size_t chat_n, uint64_t localid,
                             uint64_t createtime, uint64_t *calls_out) {
    void *ex = executor();
    if (!logged_in(ex)) return "not_logged_in";
    struct bag fg = {0};
    reset_slots();
    G[16] = 2;
    G[30] = (uint64_t)long_str(&fg, chat, chat_n);
    G[31] = localid; G[32] = createtime;
    G[33] = (uint64_t)balloc(&fg, 0x400);
    G[34] = (uint64_t)balloc(&fg, RV_ROWSIZE + 0x40);
    G[35] = (uint64_t)balloc(&fg, 0x20);
    G[36] = 0; G[37] = 0;
    const uint64_t go[12] = { RV_MSGFOUND, RV_ROWSIZE, Q_ROWOFF, Q_ROWSET, ROW_DISPNAME, ROW_TIME,
                              ROW_LOCALID, ROW_SORTSEQ, Q_TIME, Q_LOCALID, Q_SORTSEQ, Q_FLAG };
    for (int i = 0; i < 12; i++) G[40 + i] = go[i];
    struct bag g = {0};
    uint64_t c0 = G[3];
    launch(ex, NULL, &g);        /* mode 2 不用 sp */
    keep_forever(&fg); ring_push(&g);
    *calls_out = c0;
    return NULL;
}

#ifdef HAVE_FWD
/* 合并转发:chat 里的若干条消息(localid,createtime)→ to */
static const char *do_forward(const char *to, size_t to_n, const char *chat, size_t chat_n,
                              const uint64_t *pairs, uint32_t n, uint64_t *calls_out) {
    void *ex = executor();
    if (!logged_in(ex)) return "not_logged_in";
    if (n == 0 || n > 100) return "bad_param";
    struct bag fg = {0};
    reset_slots();
    G[16] = 6;
    G[30] = (uint64_t)long_str(&fg, chat, chat_n);
    G[38] = (uint64_t)long_str(&fg, to, to_n);
    uint64_t *pp = balloc(&fg, 16 * (size_t)n);
    memcpy(pp, pairs, 16 * (size_t)n);
    G[52] = (uint64_t)pp; G[53] = n;
    G[33] = (uint64_t)balloc(&fg, 0x400);
    G[34] = (uint64_t)balloc(&fg, RV_ROWSIZE + 0x40);
    G[35] = 0; G[36] = 0; G[37] = 0;
    const uint64_t go[12] = { RV_MSGFOUND, RV_ROWSIZE, Q_ROWOFF, Q_ROWSET, ROW_DISPNAME, ROW_TIME,
                              ROW_LOCALID, ROW_SORTSEQ, Q_TIME, Q_LOCALID, Q_SORTSEQ, Q_FLAG };
    for (int i = 0; i < 12; i++) G[40 + i] = go[i];
    struct bag g = {0};
    uint64_t c0 = G[3];
    launch(ex, NULL, &g);
    keep_forever(&fg); ring_push(&g);
    *calls_out = c0;
    return NULL;
}
#endif

#ifdef HAVE_PIN
static const char *do_pin(const char *chat, size_t chat_n, int on, uint64_t *calls_out) {
    void *ex = executor();
    if (!logged_in(ex)) return "not_logged_in";
    struct bag fg = {0};
    reset_slots();
    G[16] = 4;
    G[30] = (uint64_t)long_str(&fg, chat, chat_n);
    G[31] = on ? 1 : 0;
    struct bag g = {0};
    uint64_t c0 = G[3];
    launch(ex, NULL, &g);
    keep_forever(&fg); ring_push(&g);
    *calls_out = c0;
    return NULL;
}
#endif

#ifdef HAVE_DL
/* 视频下载。taskinfo(0x440)= 抓包模板 + 4 个 std::string(+0x40 任务id/+0x58 cdnvideourl/+0x70 aeskey/
 * +0x88 保存路径)+ 总长(+DL_SIZEOFF)+ 事件监听 shared_ptr(+0/+8)。监听对象是假的:vtable 全是返回 0 的桩,
 * 控制块引用数设极大,永不释放;核心只调 OnProgress/OnFinish/日志等通知,桩吞掉即可。 */
static uint64_t dl_stub(void) { return 0; }
static void *g_dl_vta[64], *g_dl_vtb[64];
static unsigned char *g_dl_obj = NULL, *g_dl_ctrl = NULL;

static void dl_init_listener(void) {
    if (g_dl_obj) return;
    for (int i = 0; i < 64; i++) g_dl_vta[i] = g_dl_vtb[i] = (void *)dl_stub;
    g_dl_ctrl = calloc(1, 0x40);
    ((void **)g_dl_ctrl)[0] = g_dl_vta;
    *(uint64_t *)(g_dl_ctrl + 8) = 0x40000000ULL;
    *(uint64_t *)(g_dl_ctrl + 16) = 0x40000000ULL;
    g_dl_obj = calloc(1, 0x80);
    ((void **)g_dl_obj)[0] = g_dl_vtb;         /* 主 vtable */
    ((void **)g_dl_obj)[1] = g_dl_vta;         /* 次基类 vtable(taskinfo+0 指向这里) */
    ((void **)g_dl_obj)[2] = g_dl_obj;         /* enable_shared_from_this 的弱引用 */
    ((void **)g_dl_obj)[3] = g_dl_ctrl;
}

static void dl_set_str(unsigned char *dst, const char *s, size_t n) {
    char *p = ((new_fn)g_new)(n + 32);
    memcpy(p, s, n); p[n] = 0;
    ((uint64_t *)dst)[0] = (uint64_t)(n + 16) | 1;   /* libc++ 长串:cap|1 */
    ((uint64_t *)dst)[1] = n;
    ((uint64_t *)dst)[2] = (uint64_t)p;
}

static const char *do_dlvideo(const char *id, size_t id_n, const char *url, size_t url_n,
                              const char *aes, size_t aes_n, const char *path, size_t path_n,
                              uint64_t total, uint64_t *calls_out) {
    void *ex = executor();
    if (!logged_in(ex)) return "not_logged_in";
    dl_init_listener();
    unsigned char *ti = ((new_fn)g_new)(DL_SIZE);
    memset(ti, 0, DL_SIZE);
    static const struct { uintptr_t off; uint64_t val; } words[] = DL_WORDS;
    for (int i = 0; i < DL_NWORDS; i++) *(uint64_t *)(ti + words[i].off) = words[i].val;
    ((void **)ti)[0] = g_dl_obj + 8;
    ((void **)ti)[1] = g_dl_ctrl;
    dl_set_str(ti + 0x40, id, id_n);
    dl_set_str(ti + 0x58, url, url_n);
    dl_set_str(ti + 0x70, aes, aes_n);
    dl_set_str(ti + 0x88, path, path_n);
    *(uint64_t *)(ti + DL_SIZEOFF) = total;
    reset_slots();
    G[16] = 7;
    G[56] = (uint64_t)ti;                       /* 泄漏即可:核心可能异步持有 */
    struct bag g = {0};
    uint64_t c0 = G[3];
    launch(ex, NULL, &g);
    ring_push(&g);
    *calls_out = c0;
    return NULL;
}
#endif

/* ---------------- 初始化符号 ---------------- */
static int init_syms(void) {
    char exe[512]; ssize_t en = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (en <= 0) return 0;
    exe[en] = 0;
    const char *bn = strrchr(exe, '/'); bn = bn ? bn + 1 : exe;
    if (strcmp(bn, "wechat") != 0) return 0;            /* 只在微信主程序里起服务,辅助子进程不碰 */
    g_base = find_base();
    if (!g_base) return 0;
    if (*(uint32_t *)g_base != 0x464c457f) return 0;   /* "\x7fELF" 校验基址 */
    g_send = make_tramp((uintptr_t)A(OFF_SENDMESSAGE), 4);
    g_ta = make_tramp((uintptr_t)A(OFF_SVCA), 4);
    g_tb = make_tramp((uintptr_t)A(OFF_SVCB), 4);
    g_tc = make_tramp((uintptr_t)A(OFF_SVCC), 4);
    g_launch = make_tramp((uintptr_t)A(OFF_COLAUNCH), 4);
    g_tr = make_tramp((uintptr_t)A(RV_SVC), 4);
    g_mbl = make_tramp((uintptr_t)A(RV_MBL), 4);
    g_rv = make_tramp((uintptr_t)A(RV_BATCH), 4);
    g_cv = make_tramp((uintptr_t)A(RV_TOROW), 4);
#ifdef HAVE_PIN
    g_tp = make_tramp((uintptr_t)A(PIN_SVC), 4);
    g_settop = A(PIN_SETTOP);
#endif
#ifdef HAVE_DL
    g_dlstart = A(DL_START);
#endif
    g_rc = A(Q_ROWCOPY);
    g_sa = A(OFF_STRASSIGN);
    g_svcvt = A(OFF_SVCVT);
    g_rvvt = A(RV_SVCVT);
    g_new = A(OFF_OPNEW);
    g_ti = A(OFF_TYPEINFO);
    g_mk_text = make_tramp((uintptr_t)A(MK_TEXT), 4);
    g_mk_image = make_tramp((uintptr_t)A(MK_IMAGE), 4);
    g_mk_video = make_tramp((uintptr_t)A(MK_VIDEO), 4);
    g_mk_file = make_tramp((uintptr_t)A(MK_FILE), 4);
    g_mk_voice = make_tramp((uintptr_t)A(MK_VOICE), 5);   /* 语音 maker 的 x8 在第6参 */
    void *vt[9] = { (void *)f_dtor, (void *)f_dtor, (void *)f_clone0, (void *)f_clone1,
                    (void *)f_destroy, (void *)f_destroy, (void *)f_call,
                    (void *)f_target, (void *)f_target_type };
    memcpy(VT, vt, sizeof(vt));
    return 1;
}

/* ---------------- 协议(长度前缀 + 字段) ---------------- */
static int read_full(int fd, void *buf, size_t n) {
    char *p = buf; size_t got = 0;
    while (got < n) { ssize_t r = read(fd, p + got, n - got); if (r <= 0) return 0; got += r; }
    return 1;
}
static int write_full(int fd, const void *buf, size_t n) {
    const char *p = buf; size_t put = 0;
    while (put < n) { ssize_t r = write(fd, p + put, n - put); if (r <= 0) return 0; put += r; }
    return 1;
}

struct rd { const uint8_t *p; const uint8_t *end; int bad; };
static uint32_t rd_u32(struct rd *r) {
    if (r->p + 4 > r->end) { r->bad = 1; return 0; }
    uint32_t v = (r->p[0] << 24) | (r->p[1] << 16) | (r->p[2] << 8) | r->p[3]; r->p += 4; return v;
}
static uint64_t rd_u64(struct rd *r) {
    uint64_t hi = rd_u32(r); uint64_t lo = rd_u32(r); return (hi << 32) | lo;
}
/* 返回指向内部缓冲的字符串(不拷贝);*len 为长度。不保证以 0 结尾 → 调用方自行处理 */
static const char *rd_str(struct rd *r, size_t *len) {
    uint32_t n = rd_u32(r);
    if (r->bad || r->p + n > r->end) { r->bad = 1; *len = 0; return (const char *)r->end; }
    const char *s = (const char *)r->p; r->p += n; *len = n; return s;
}

struct wr { uint8_t *p; size_t n, cap; };
static void wr_raw(struct wr *w, const void *b, size_t n) {
    if (w->n + n > w->cap) { w->cap = (w->n + n) * 2 + 64; w->p = realloc(w->p, w->cap); }
    memcpy(w->p + w->n, b, n); w->n += n;
}
static void wr_u8(struct wr *w, uint8_t v) { wr_raw(w, &v, 1); }
static void wr_u32(struct wr *w, uint32_t v) { uint8_t b[4] = {v >> 24, v >> 16, v >> 8, v}; wr_raw(w, b, 4); }
static void wr_u64(struct wr *w, uint64_t v) { wr_u32(w, v >> 32); wr_u32(w, v); }
static void wr_str(struct wr *w, const char *s) { uint32_t n = strlen(s); wr_u32(w, n); wr_raw(w, s, n); }

static void reply_err(struct wr *w, const char *code) { w->n = 0; wr_u8(w, 1); wr_str(w, code); }

/* 复制一个长度带定界的字段成以 0 结尾的 C 串(到 g bag) */
static char *dup0(struct bag *g, const char *s, size_t n) {
    char *d = balloc(g, n + 1); memcpy(d, s, n); d[n] = 0; return d;
}

static void handle(const uint8_t *req, size_t rn, struct wr *w) {
    struct rd r = { req, req + rn, 0 };
    uint8_t op = (rn >= 1) ? req[0] : 0; r.p = req + 1;
    pthread_mutex_lock(&g_mx);
    if (op == 1) {   /* READY */
        void *ex = executor();
        w->n = 0; wr_u8(w, 0);
        wr_u8(w, logged_in(ex) ? 1 : 0); wr_u8(w, 1); wr_u8(w, g_mk_voice ? 1 : 0);
        wr_u8(w, 1); wr_u8(w, 1); wr_str(w, WX_PROFILE); wr_str(w, WX_SHA);
    } else if (op == 8) {   /* POLL */
        struct poll_r pr; poll_now(&pr);
        w->n = 0; wr_u8(w, 0); wr_u32(w, pr.step); wr_u64(w, pr.calls);
        wr_u64(w, pr.result); wr_u64(w, pr.raw0); wr_u64(w, pr.raw1); wr_u64(w, pr.raw2);
    } else if (op == 9) {   /* PIN: chat, on(u8) */
        size_t cn; const char *ch = rd_str(&r, &cn);
        uint8_t on = (r.p < r.end) ? *r.p++ : 0;
        const char *err = "pin_unsupported"; uint64_t calls = 0;
#ifdef HAVE_PIN
        struct bag tmp = {0};
        if (r.bad || !cn) err = "bad_param";
        else { char *ch0 = dup0(&tmp, ch, cn); err = do_pin(ch0, cn, on, &calls); }
        for (int i = 0; i < tmp.n; i++) free(tmp.p[i]);
        free(tmp.p);
#endif
        if (err) reply_err(w, err);
        else { w->n = 0; wr_u8(w, 0); wr_u64(w, calls); }
    } else if (op == 11) {   /* DLVIDEO: id, url, aeskey, path, total(u64) */
        size_t in_, un, an, pn;
        const char *id = rd_str(&r, &in_), *url = rd_str(&r, &un), *aes = rd_str(&r, &an), *pth = rd_str(&r, &pn);
        uint64_t total = rd_u64(&r);
        const char *err = "dlvideo_unsupported"; uint64_t calls = 0;
#ifdef HAVE_DL
        if (r.bad || !in_ || !un || !an || !pn) err = "bad_param";
        else err = do_dlvideo(id, in_, url, un, aes, an, pth, pn, total, &calls);
#endif
        if (err) reply_err(w, err);
        else { w->n = 0; wr_u8(w, 0); wr_u64(w, calls); }
    } else if (op == 10) {   /* FORWARD: to, chat, n(u32), [localid u64, createtime u64]*n */
        size_t tn, cn; const char *to = rd_str(&r, &tn); const char *ch = rd_str(&r, &cn);
        uint32_t n = rd_u32(&r);
        const char *err = "forward_unsupported"; uint64_t calls = 0;
#ifdef HAVE_FWD
        if (r.bad || !tn || !cn || n == 0 || n > 100) err = "bad_param";
        else {
            uint64_t *pairs = malloc(16 * (size_t)n);
            for (uint32_t i = 0; i < n; i++) { pairs[2 * i] = rd_u64(&r); pairs[2 * i + 1] = rd_u64(&r); }
            if (r.bad) err = "bad_param";
            else {
                struct bag tmp = {0};
                char *to0 = dup0(&tmp, to, tn), *ch0 = dup0(&tmp, ch, cn);
                err = do_forward(to0, tn, ch0, cn, pairs, n, &calls);
                for (int i = 0; i < tmp.n; i++) free(tmp.p[i]);
                free(tmp.p);
            }
            free(pairs);
        }
#endif
        if (err) reply_err(w, err);
        else { w->n = 0; wr_u8(w, 0); wr_u64(w, calls); }
    } else if (op >= 2 && op <= 7) {
        struct bag tmp = {0};
        const char *err = NULL; uint64_t calls = 0;
        if (op == 2) {   /* SEND: to, content, n_at, [wxid]*, has_quote, [qname,q_localid,q_createtime] */
            size_t tn, cn; const char *to = rd_str(&r, &tn); const char *ct = rd_str(&r, &cn);
            uint32_t n_at = rd_u32(&r);
            const char *ats[64]; size_t atl[64]; const char *atbuf[64];
            if (n_at > 64) n_at = 64;
            for (uint32_t i = 0; i < n_at; i++) { atbuf[i] = rd_str(&r, &atl[i]); }
            uint8_t hq = (r.p < r.end) ? *r.p++ : 0;
            const char *qn = NULL; size_t qnl = 0; uint64_t ql = 0, qc = 0;
            if (hq) { qn = rd_str(&r, &qnl); ql = rd_u64(&r); qc = rd_u64(&r); }
            if (r.bad) { reply_err(w, "bad_param"); goto out; }
            char *to0 = dup0(&tmp, to, tn), *ct0 = dup0(&tmp, ct, cn);
            for (uint32_t i = 0; i < n_at; i++) ats[i] = dup0(&tmp, atbuf[i], atl[i]);
            char *qn0 = qn ? dup0(&tmp, qn, qnl) : NULL;
            err = do_send(0, to0, tn, ct0, cn, 0, ats, n_at, hq, qn0, qnl, ql, qc, &calls);
        } else if (op >= 3 && op <= 5) {   /* IMAGE/VIDEO/FILE: to, path, size */
            size_t tn, pn; const char *to = rd_str(&r, &tn); const char *pa = rd_str(&r, &pn);
            uint64_t size = rd_u64(&r);
            if (r.bad) { reply_err(w, "bad_param"); goto out; }
            int kind = op - 2;   /* 3→image(1),4→video(2),5→file(3) */
            char *to0 = dup0(&tmp, to, tn), *pa0 = dup0(&tmp, pa, pn);
            err = do_send(kind, to0, tn, pa0, pn, size, NULL, 0, 0, NULL, 0, 0, 0, &calls);
        } else if (op == 6) {   /* VOICE: to, silkpath, ms */
            size_t tn, pn; const char *to = rd_str(&r, &tn); const char *pa = rd_str(&r, &pn);
            uint32_t ms = rd_u32(&r);
            if (r.bad) { reply_err(w, "bad_param"); goto out; }
            char *to0 = dup0(&tmp, to, tn), *pa0 = dup0(&tmp, pa, pn);
            err = do_voice(to0, tn, pa0, ms, &calls);
        } else {   /* op==7 REVOKE: chat, localid, createtime */
            size_t cn; const char *ch = rd_str(&r, &cn);
            uint64_t ql = rd_u64(&r), qc = rd_u64(&r);
            if (r.bad) { reply_err(w, "bad_param"); goto out; }
            char *ch0 = dup0(&tmp, ch, cn);
            err = do_revoke(ch0, cn, ql, qc, &calls);
        }
        if (err) reply_err(w, err);
        else { w->n = 0; wr_u8(w, 0); wr_u64(w, calls); }
out:
        for (int i = 0; i < tmp.n; i++) free(tmp.p[i]);
        free(tmp.p);
    } else {
        reply_err(w, "bad_op");
    }
    pthread_mutex_unlock(&g_mx);
}

/* ---------------- socket 服务 ---------------- */
static const char *sock_path(void) {
    const char *e = getenv("WXDIRECT_SOCK");
    return (e && *e) ? e : "/tmp/wxdirect.sock";
}

static void serve_conn(int fd) {
    for (;;) {
        uint8_t lenb[4];
        if (!read_full(fd, lenb, 4)) break;
        uint32_t len = (lenb[0] << 24) | (lenb[1] << 16) | (lenb[2] << 8) | lenb[3];
        if (len == 0 || len > (16u << 20)) break;
        uint8_t *buf = malloc(len);
        if (!buf || !read_full(fd, buf, len)) { free(buf); break; }
        struct wr w = {0};
        handle(buf, len, &w);
        free(buf);
        uint8_t ob[4] = { w.n >> 24, w.n >> 16, w.n >> 8, w.n };
        if (!write_full(fd, ob, 4) || !write_full(fd, w.p, w.n)) { free(w.p); break; }
        free(w.p);
    }
    close(fd);
}

static void *server_thread(void *arg) {
    (void)arg;
    /* 等微信把自己映射进来再解析基址;符号表在 exec 时已就位,这里直接试 */
    if (!init_syms()) {
        /* 基址没解析到(比如不是微信主程序):安静退出,不影响微信 */
        return NULL;
    }
    const char *path = sock_path();
    unlink(path);
    int srv = socket(AF_UNIX, SOCK_STREAM, 0);
    if (srv < 0) return NULL;
    struct sockaddr_un addr; memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, path, sizeof(addr.sun_path) - 1);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0) { close(srv); return NULL; }
    chmod(path, 0600);
    listen(srv, 4);
    for (;;) {
        int fd = accept(srv, NULL, NULL);
        if (fd < 0) continue;
        serve_conn(fd);
    }
    return NULL;
}

__attribute__((constructor))
static void wxdirect_init(void) {
    /* 只在微信主进程里起服务:其子进程/辅助进程 exe 名不同,init_syms 的 ELF 校验会挡掉 */
    pthread_t th;
    pthread_create(&th, NULL, server_thread, NULL);
    pthread_detach(th);
}
