/* dds_payload_20261117: extends dds_bench_20261116/pcapcap.c with optional SNAPLEN (argv[4]).
 * snaplen < 65535: kernel/libpcap still capture whole frames; the callback writes pcap records with caplen=min(snaplen,caplen) and len = ORIGINAL frame length
 * (byte accounting lossless), plus a sidecar <out.pcap>.side with, per record in the same order: u64 FNV-1a hash of the FULL frame + the last TAILN bytes of the full frame
 * (right-aligned; lets the analyzer see trailing RTPS submessages and keep hash-based conservation sensitivity).
 * NOTE: pcap global-header snaplen field stays 65535 (records are truncated in user space). 
 * NIC-level capture with libpcap (libpcap.so.0.8, no -dev headers: prototypes declared here).
 * usage: pcapcap <iface> <out.pcap> <out.stats> <snaplen> <outer_deadline_mono>
 * SIGTERM/SIGINT -> bounded reconciliation with genuine pcap_stats. */
#include <stdio.h>
#include <stdlib.h>
#include <signal.h>
#include <sys/time.h>
#include <unistd.h>
#include <string.h>
#include <time.h>
#include <math.h>
typedef struct pcap pcap_t; typedef struct pcap_dumper pcap_dumper_t;
struct pcap_pkthdr { struct timeval ts; unsigned int caplen; unsigned int len; };
struct pcap_stat { unsigned int ps_recv, ps_drop, ps_ifdrop; };
extern pcap_t* pcap_create(const char*, char*);
extern int pcap_set_snaplen(pcap_t*, int);
extern int pcap_set_promisc(pcap_t*, int);
extern int pcap_set_timeout(pcap_t*, int);
extern int pcap_set_buffer_size(pcap_t*, int);
extern int pcap_set_immediate_mode(pcap_t*, int);
extern int pcap_activate(pcap_t*);
extern int pcap_setnonblock(pcap_t*, int, char*);
extern int pcap_datalink(pcap_t*);
extern pcap_dumper_t* pcap_dump_open(pcap_t*, const char*);
extern void pcap_dump(unsigned char*, const struct pcap_pkthdr*, const unsigned char*);
extern int pcap_dump_flush(pcap_dumper_t*);
extern FILE* pcap_dump_file(pcap_dumper_t*);
extern void pcap_dump_close(pcap_dumper_t*);
extern int pcap_dispatch(pcap_t*, int, void (*)(unsigned char*, const struct pcap_pkthdr*, const unsigned char*), unsigned char*);
extern int pcap_stats(pcap_t*, struct pcap_stat*);
extern void pcap_breakloop(pcap_t*);
extern char* pcap_geterr(pcap_t*);
extern void pcap_close(pcap_t*);
#define TAILN 96
static volatile sig_atomic_t stop = 0;
static int SNAP = 65535; static FILE* side = NULL; static pcap_dumper_t* dmp = NULL;
static unsigned long long saved_records = 0;
static int write_failed = 0;
static void cb(unsigned char* u, const struct pcap_pkthdr* h, const unsigned char* b) {
    (void)u;
    if (SNAP >= 65535) {
        pcap_dump((unsigned char*)dmp, h, b);
        if (ferror(pcap_dump_file(dmp))) write_failed = 1;
        else ++saved_records;
        return;
    }
    unsigned long long x = 1469598103934665603ULL; for (unsigned i = 0; i < h->caplen; i++) { x ^= b[i]; x *= 1099511628211ULL; }
    struct pcap_pkthdr h2 = *h; if (h2.caplen > (unsigned)SNAP) h2.caplen = SNAP;
    pcap_dump((unsigned char*)dmp, &h2, b);
    if (ferror(pcap_dump_file(dmp))) write_failed = 1;
    else ++saved_records;
    unsigned char tail[TAILN]; memset(tail, 0, TAILN); unsigned n = h->caplen < TAILN ? h->caplen : TAILN; memcpy(tail + (TAILN - n), b + (h->caplen - n), n);
    if (fwrite(&x, 8, 1, side) != 1 || fwrite(tail, 1, TAILN, side) != TAILN) write_failed = 1;
}

static void onsig(int s) { (void)s; stop = 1; }
static double mono(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) return INFINITY;
    return t.tv_sec + t.tv_nsec / 1e9;
}
/* R19 9-E-16: consume the existing outer absolute deadline, never restart it.
 * A zero dispatch is not proof of an empty capture queue. Nonblocking dispatch
 * is essential: libpcap's read timeout alone is not a wall-clock drain bound.
 * Re-snapshot after each target is drained so arrivals during draining are also
 * written. No callback/frame is filtered and ps_recv is never synthesized. */
/* R22-B (2026-11-26): the drain gets its OWN finite bound, separate from the outer
 * absolute deadline. Before this, a single undrained frame consumed the whole outer
 * watchdog: in DEV session s2_on_rep1 the vc21 handle waited ~741 s for 1 frame
 * (saved=4620 ps_recv=4621) and burned the full T_kill=810 s. Exceeding this cap sets
 * drain_timeout=1 -> capture_ok=0 -> the session is recorded INVALID and cleaned up;
 * it is NOT turned into a success. NEW DESIGN VALUE, fixed before any R22 measurement. */
#define G2_DRAIN_CAP_S 5.0

/* ── 2026-11-27: 종료 처리는 동결 C3 와 동일하다. 진단 기록만 추가했다 ───────────
 * 철회한 시도: "ps_recv·saved_records 가 약 0.5 s(빈 dispatch 25회) 움직이지 않으면
 *   전달 불가 잔류로 보고 즉시 종료" 분기. 이 분기는 **틀렸다** — 빈 dispatch 가
 *   이어진다고 해서 더 가져올 프레임이 없다는 증거가 아니다(위 R19 주석 그대로).
 *   정지 요청 1 s 뒤(300 ms 선배수 포함)에 전달되는 기록은 정상 프레임인데, 그 분기는
 *   0.8 s 시점에 멈춰 그 프레임을 버리고 실패를 냈다(test_pcapcap.py 의 delayed 회귀).
 * 따라서 finish_capture 의 제어 흐름·반환 사유·pcap_stats 표본 주기·20 ms 낮잠·
 *   5 s 상한은 pcapcap.c.c3_frozen 과 한 줄도 다르지 않게 되돌렸다. 빈 dispatch 에서
 *   안쪽 루프를 빠져나가지 않는다(C3 동일). 고정 잔류가 있으면 C3 와 똑같이 상한까지
 *   기다린 뒤 drain_deadline 으로 실패한다.
 * 추가한 것은 진단 값 두 개뿐이며 어느 쪽도 종료 시점·capture_ok 에 영향이 없다:
 *   drain_residue     = 마지막 pcap_stats 표본의 ps_recv − saved_records (음수면 0)
 *   drain_empty_polls = 종료 직전까지 연속된 빈 dispatch 횟수. 전달(n>0)이 있으면 0 으로 리셋.
 * 이 두 값은 "전달 불가 잔류"를 판정하지 않는다. 판정은 기록을 보고 따로 한다.
 * ───────────────────────────────────────────────────────────────────────────── */
static const char* finish_capture(pcap_t* p, double deadline, struct pcap_stat* st,
                                  int* stats_valid, int* drain_timeout,
                                  unsigned long long* empty_polls) {
    char err[256];
    if (pcap_setnonblock(p, 1, err) < 0) return "nonblock";
    for (;;) {
        if (pcap_stats(p, st) < 0) return "stats";
        *stats_valid = 1;
        if (mono() >= deadline) { *drain_timeout = 1; return "drain_deadline"; }
        if (write_failed) return "write";
        if (st->ps_drop || st->ps_ifdrop) return "capture_loss";
        if (saved_records > st->ps_recv) return "count_mismatch";
        if (saved_records == st->ps_recv) return NULL;
        while (saved_records < st->ps_recv) {
            if (mono() >= deadline) { *drain_timeout = 1; return "drain_deadline"; }
            unsigned long long remaining = st->ps_recv - saved_records;
            int n = pcap_dispatch(p, remaining < 1024 ? (int)remaining : 1024,
                                  cb, (unsigned char*)dmp);
            if (n < 0) return "dispatch";
            if (write_failed) return "write";
            if (n) *empty_polls = 0;      /* diagnostic only: reset after delivery */
            if (!n) {
                ++*empty_polls;           /* diagnostic only */
                double left = deadline - mono();
                if (left > 0) {
                    /* Existing pcap_set_timeout = 20 ms; cap by remaining budget. */
                    double nap = left < 20 / 1000.0 ? left : 20 / 1000.0;
                    struct timespec t = {0, (long)(nap * 1e9)};
                    nanosleep(&t, NULL);
                }
            }
        }
    }
}
int main(int argc, char** argv) {
    if (argc != 6) return 1;
    char* end; double deadline = strtod(argv[5], &end);
    if (!*argv[5] || *end || !isfinite(deadline) || deadline <= mono()) return 1;
    char err[256]; pcap_t* p = pcap_create(argv[1], err);
    if (!p) { fprintf(stderr, "pcap_create: %s\n", err); return 2; }
    SNAP = atoi(argv[4]); pcap_set_snaplen(p, 65535); pcap_set_promisc(p, 0); pcap_set_timeout(p, 20); pcap_set_buffer_size(p, 32 * 1024 * 1024); pcap_set_immediate_mode(p, 1);
    int r = pcap_activate(p); if (r < 0) { fprintf(stderr, "activate(%d): %s\n", r, pcap_geterr(p)); return 3; }
    pcap_dumper_t* d = pcap_dump_open(p, argv[2]); if (!d) { fprintf(stderr, "dump_open: %s\n", pcap_geterr(p)); return 4; }
    dmp = d; if (SNAP < 65535) { char sp[1024]; snprintf(sp, sizeof sp, "%s.side", argv[2]); side = fopen(sp, "wb"); if (!side) return 5; }
    struct sigaction sa; sa.sa_handler = onsig; sigemptyset(&sa.sa_mask); sa.sa_flags = 0; sigaction(SIGTERM, &sa, 0); sigaction(SIGINT, &sa, 0);
    FILE* rf = fopen(argv[3], "w");
    if (!rf) return 1;
    int ready_ok = fprintf(rf, "ready\n") >= 0;
    if (fclose(rf)) ready_ok = 0;
    if (!ready_ok) return 1;   /* signals that capture is active */
    const char* failure = NULL;
    while (!stop) {
        if (pcap_dispatch(p, 1024, cb, (unsigned char*)d) < 0) { failure = "dispatch"; break; }
        if (write_failed) { failure = "write"; break; }
    }
    usleep(300000);   /* let the ring's open block retire (read timeout 20 ms) */
    struct pcap_stat st = {0}; int stats_valid = 0, drain_timeout = 0;
    /* R22-B: min(now + cap, outer deadline). The outer bound is never exceeded and
     * never restarted; the cap only makes the drain terminate sooner. */
    double drain_start = mono();
    double drain_deadline = drain_start + G2_DRAIN_CAP_S;
    int drain_cap_binds = drain_deadline < deadline;
    if (!drain_cap_binds) drain_deadline = deadline;
    unsigned long long drain_empty_polls = 0;
    const char* drain_failure = finish_capture(p, drain_deadline, &st, &stats_valid,
                                               &drain_timeout, &drain_empty_polls);
    double drain_elapsed = mono() - drain_start;
    /* Diagnostic only, computed after the drain has already ended. */
    unsigned long long drain_residue =
        stats_valid && st.ps_recv > saved_records ? st.ps_recv - saved_records : 0;
    if (!failure) failure = drain_failure;
    if (pcap_dump_flush(d) < 0 || ferror(pcap_dump_file(d))) failure = "flush";
    pcap_dump_close(d);
    if (side && fclose(side)) failure = "side_close";
    rf = fopen(argv[3], "w");
    if (!rf) { pcap_close(p); return 1; }
    int status_ok = 1;
    /* No invented ps_recv on a failed stats read: missing fields fail analysis. */
    if (stats_valid && fprintf(rf, "ps_recv %u\nps_drop %u\nps_ifdrop %u\n",
                              st.ps_recv, st.ps_drop, st.ps_ifdrop) < 0) status_ok = 0;
    if (fprintf(rf, "datalink %d\nsaved_records %llu\nstats_valid %d\ndrain_timeout %d\ncapture_ok %d\n",
                pcap_datalink(p), saved_records, stats_valid, drain_timeout, !failure) < 0) status_ok = 0;
    /* R22-B: integer ms only -- analyze_bench.py:620 casts every stats value with int(). */
    if (fprintf(rf, "drain_cap_ms %d\ndrain_elapsed_ms %d\ndrain_cap_binds %d\n",
                (int)(G2_DRAIN_CAP_S * 1000.0), (int)(drain_elapsed * 1000.0), drain_cap_binds) < 0) status_ok = 0;
    /* 2026-11-27: 진단 전용 필드. capture_ok·종료 사유·종료 시점에 영향이 없다.
     * 정수만 쓴다 -- analyze_bench.py:620 이 모든 값을 int() 로 캐스팅한다. */
    if (fprintf(rf, "drain_residue %llu\ndrain_empty_polls %llu\n",
                drain_residue, drain_empty_polls) < 0) status_ok = 0;
    if (fclose(rf)) status_ok = 0;
    if (!status_ok) failure = "stats_write";
    if (failure) fprintf(stderr, "capture FAIL: %s (saved=%llu ps_recv=%u valid=%d drain_ms=%d cap_ms=%d cap_binds=%d)\n",
                         failure, saved_records, st.ps_recv, stats_valid,
                         (int)(drain_elapsed * 1000.0), (int)(G2_DRAIN_CAP_S * 1000.0), drain_cap_binds);
    pcap_close(p); return failure ? 1 : 0;
}
