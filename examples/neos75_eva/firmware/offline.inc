// SPDX-License-Identifier: GPL-3.0-only
static void sample_line(const volatile uint16_t *,const uint16_t *,unsigned);
/* This build WILL call the vendor confirmation routine once after a
   qualifying screen trial. This modifies persistent trial state. A failed
   trial cannot guarantee recovery or restore prior flash contents. */
#if defined(RELEASE) || !defined(DUAL_HID)
#error Only use the V6 development build
#endif
enum { NORMAL, PROBING, REQUEST, STOPPED, READ_BACK };
enum { BAD_ROW=1, GAP, EXPIRED, BAD_PIXELS, NO_ACK, OWNERSHIP, EARLY_CLEAR, BAD_TIME };
typedef struct {
    uint32_t stage, reason, start, last, calls, changes, good_since, good,
             prior_frames, last_change, request_ms, requests, mismatch, counted;
} Health;
/* Local development variant, included after the V6 runtime's ticks().
 * Only for factory_20260906_2318. Never write persistent configuration.
 * The stock stopwatch owns elapsed time, even across page changes. */
#include "workspace.h"
#include "eva.c"
#include "render.c"

#if ADDR_GUI_CTX != 0x2000349c || ADDR_TICKS != 0x20003a54 || PATCH_VERSION != 6
#error Unexpected source target
#endif
#ifdef RELEASE
#error Offline EVA Alpha 2 is a development build, not a release
#endif
#define E_PAGE    (ADDR_GUI_CTX + 0x74u)
#define E_COMMAND 0x2000c007u
#define E_RUNNING 0x2000bd84u
#define E_PAUSED  0x2000bd85u
#define E_RTC     0x20004744u
#define E_PERIOD  80u
#define E_GAP     1000u

/* GNU freestanding struct assignments may use these two helpers. */
void *memset(void *dest, int value, size_t n) {
    uint8_t *q = dest;
    while(n--) *q++ = (uint8_t)value;
    return dest;
}
void *memcpy(void *dest, const void *src, size_t n) {
    copy(dest, src, n);
    return dest;
}
typedef struct {
    Eva e;
    Calendar cal;
    EvaWorkspace *work;
    unsigned rows;
    uint32_t page, owned, dirty, lowmem;
    uint32_t last_draw, last_poll, elapsed, frames, pixels;
    uint32_t starts, drops, blocked, pauses;
} Offline;

Offline offline __attribute__((section(".bss.offline")));
_Static_assert(sizeof(Runtime) + sizeof(Offline) <= HEAP_RESERVE, "runtime reserve");
_Static_assert(sizeof(Eva) == 20 && sizeof(Calendar) == 10, "view layout");
_Static_assert(CANVAS_W==LCD_W && CANVAS_H==LCD_H, "canvas");
const uint32_t eva_layout[] = {
    0x31415645, sizeof(Offline), offsetof(Offline,work), offsetof(Offline,frames),
    sizeof(Runtime)+sizeof(Health), offsetof(Runtime,active), offsetof(Runtime,armed),
    offsetof(Runtime,takeover), offsetof(Runtime,gui_ticks), offsetof(Runtime,host_tick),
    offsetof(Runtime,front), sizeof(RenderCache), offsetof(RenderCache,pending)
};
static void offline_init(void) {
    zero(&offline, sizeof(offline));
    eva_init(&offline.e, ticks());
}
static uint32_t current_screen(void) {
    return FN(FN_LV_SCR_ACT, uint32_t (*)(void))();
}
static uint32_t offline_page(void) {
    if(rt.active || rt.takeover || U8(ADDR_CUR_PAGE)!=2u || U8(ADDR_PAGE_BUSY)
       || !(U8(ADDR_PAGE_GATE)&1u) || U32(REG_LCD_L0_ADDR)!=FB0_BASE
       || U32(ADDR_UPLOAD_BUSY1) || U32(ADDR_UPLOAD_BUSY2)) return 0;
    uint32_t p = U32(E_PAGE);
    return (p && current_screen()==p) ? p : 0;
}
static void offline_drop(int repaint) {
    uint32_t p = offline.page, visible = offline.owned;
    offline.page = offline.owned = offline.dirty = offline.lowmem = 0;
    offline.rows = 0;
    if(offline.work) {
        FN(0x26508u, void (*)(void *))(offline.work);
        offline.work = NULL;
        offline.drops++;
    }
    if(repaint && visible && !rt.active && p && p==U32(E_PAGE) && p==current_screen())
        FN(FN_LV_OBJ_INVAL,void (*)(uint32_t))(p);
}
static int offline_keep(void) {
    if(!offline.owned) return 0;
    if(offline.page && offline_page()==offline.page) {
        offline.blocked++;
        return 1;
    }
    /* A regular LVGL flush can now change FB0. Rebuild it on reacquisition. */
    offline.dirty = 1;
    return 0;
}
static void *offline_alloc(void *ctx,size_t bytes) {
    (void)ctx;
    return FN(0x2637cu, void *(*)(uint32_t))(bytes);
}
static void offline_present(void *ctx, Region area, const uint16_t *src, unsigned stride) {
    (void)ctx;
    volatile uint16_t *dst = (volatile uint16_t *)FB0_BASE + area.y*LCD_W + area.x;
    for(unsigned y=0; y<area.h; y++) {
        const uint16_t *line=src+y*stride;
        volatile uint16_t *out=dst+y*LCD_W;
        for(unsigned x=0; x<area.w; x++) out[x]=line[x];
        sample_line(out,line,area.w);
    }
}
static int offline_time(Calendar *c) {
    /* Read a coherent second, and compute weekday even while an RTC update is pending. */
    static const uint8_t md[]={31,28,31,30,31,30,31,31,30,31,30,31};
    static const uint8_t offsets[]={0,3,2,5,0,3,5,1,4,6,2,4};
    for(int retry=0;retry<3;retry++) {
        uint8_t second=U8(E_RTC+7);
        unsigned yr=*(volatile uint16_t *)E_RTC;
        if(yr<100) yr+=2000;
        unsigned mo=U8(E_RTC+2), day=U8(E_RTC+3);
        unsigned hour=U8(E_RTC+5), minute=U8(E_RTC+6);
        if(second!=U8(E_RTC+7) || yr<2000 || yr>2099 || mo<1 || mo>12 ||
           !day || day>md[mo-1]+(unsigned)(mo==2 && !(yr&3)) ||
           hour>=24 || minute>=60 || second>=60) continue;
        unsigned y=yr-(mo<3);
        *c=(Calendar){yr,mo,day,(y+y/4-y/100+y/400+offsets[mo-1]+day)%7,
                      hour,minute,second,255,0};
        uint8_t reported=0;
        for(unsigned i=0;i<26;i++) reported|=U8(ADDR_KB_TELEMETRY+i);
        uint8_t level=U8(ADDR_KB_TELEMETRY+14);
        if(reported && level<=100) {
            c->battery=level;
            c->charging=U8(ADDR_KB_TELEMETRY+13)==2;
        }
        return 1;
    }
    return 0;
}
#include "controls.h"

static uint32_t offline_before(void) {
    uint32_t cmd=U8(E_COMMAND);
    if(!cmd || !offline.work || offline_page()!=offline.page) return 0;
    if(cmd==2 && offline.e.state==EVA_ENDED) {
        /* Reset the original timer before it consumes the retained START. */
        FN(0x3d314u,void (*)(uint32_t))(ADDR_GUI_CTX);
    }
    return cmd;
}
static void offline_after(uint32_t cmd) {
    uint32_t now=ticks(), page=offline_page();
    if(offline.page && page!=offline.page) offline_drop(1);
    if(!page) return;
    if(offline.lowmem) return; /* retry only on page re-entry */
    Calendar cal;
    if(!offline_time(&cal)) { offline_drop(1); return; }
    if(!offline.work) {
        offline.page=page;
        offline.work=eva_acquire(offline_alloc,NULL,&offline.rows);
        if(!offline.work) { offline.lowmem=1; return; }
        offline.starts++;
        offline.dirty=1;
        offline.e.timer=0;
    }
    if(now-offline.last_poll>=E_GAP) offline.dirty=1;
    offline.last_poll=now;

    Eva *e=&offline.e;
    uint32_t used=FN(0x3d1a8u,uint32_t (*)(void))();
    int running=U8(E_RUNNING)!=0, paused=U8(E_PAUSED)!=0;
    int old=e->state, view=e->timer, red=(e->remaining_ms<=7000u);
    unsigned prior_theme=e->theme;
    offline.elapsed=used;
    if(running || paused) {
        e->timer=1;
        if(used>=e->duration_ms) {
            if(running) {
                FN(0x3d28cu,void (*)(void))();
                offline.pauses++;
            }
            e->remaining_ms=0;
            e->state=EVA_ENDED;
        } else {
            e->remaining_ms=e->duration_ms-used;
            e->state=running ? EVA_RUNNING : EVA_PAUSED;
        }
    } else {
        /* After a real reset, the old state is running, paused or ended.
           A later reset in READY is the view switch. The shared idle
           handler never changes a running or paused stopwatch. */
        if(old!=EVA_READY) e->timer=1;
        else (void)eva2_idle_key(e,cmd);
        e->remaining_ms=e->duration_ms;
        e->state=EVA_READY;
    }
    e->last_ms=now;
    if(U32(REG_DMA2D_CR)&1u) { offline.dirty=1; return; }
    RenderCache *cache=&offline.work->cache;
    int transition=prior_theme!=e->theme || old!=e->state || view!=e->timer || red!=(e->remaining_ms<=7000u);
    int date=offline.cal.year!=cal.year || offline.cal.month!=cal.month || offline.cal.day!=cal.day;
    int time=!e->timer && (offline.cal.hour!=cal.hour || offline.cal.minute!=cal.minute ||
                           offline.cal.second!=cal.second);
    int power=offline.cal.battery!=cal.battery || offline.cal.charging!=cal.charging;
    unsigned interval=cache->pending?20u:E_PERIOD;
    if(!offline.dirty && !transition && !date && !time && !power &&
        ((!cache->pending && e->state!=EVA_RUNNING) || now-offline.last_draw<interval)) return;
    if(offline.dirty) zero(cache,sizeof(*cache));
    offline.cal=cal;
    eva_step(offline.work->strip,offline.rows,cache,e,&offline.cal,offline_present,NULL);
    BARRIER();
    offline.owned=1;
    offline.dirty=0;
    offline.last_draw=now;
    offline.pixels=cache->pixels;
    if(cache->count) offline.frames++;
}

Health health __attribute__((section(".bss.health")));
_Static_assert(sizeof(Health)+sizeof(Offline)+sizeof(Runtime)<=HEAP_RESERVE, "trial state budget");
const uint32_t health_layout[] = {
    sizeof(Health), offsetof(Runtime,confirmed), offsetof(Runtime,dual.live),
    offsetof(Runtime,errors), offsetof(Runtime,overflow_count)
};

static uint32_t row_state(void) {
    const volatile uint32_t *p=(const volatile uint32_t *)0x7f00u;
    uint32_t a=p[0], b=p[1], c=p[2], d=p[3];
    if((a&b&c&d)==0xffffffffu) return NORMAL;
    if(a==0x55aaaa55u && !(b|c|d)) return PROBING;
    return STOPPED;
}
static void trial_init(void) {
    zero(&health,sizeof(health));
    health.stage=row_state();
    if(health.stage==STOPPED) health.reason=BAD_ROW;
}
static void trial_stop(uint32_t reason) {
    health.stage=STOPPED;
    health.reason=reason;
    health.good=0;
    /* Re-enable the stock page, but never claim that the image is restored. */
    if(offline.work || offline.owned || offline.page) offline_drop(1);
}
static void trial_before(void) {
    Health *h=&health;
    if(h->stage!=PROBING && h->stage!=REQUEST) return;
    uint32_t now=ticks();
    if(!h->calls) h->start=now;
    else if(now-h->last>1000u) { trial_stop(GAP); return; }
    h->calls++; h->last=now;
    uint32_t row=row_state();
    if(row==STOPPED) { trial_stop(BAD_ROW); return; }
    if(h->stage==PROBING && row!=PROBING) { trial_stop(EARLY_CLEAR); return; }
    if(now-h->start>=120000u) { trial_stop(EXPIRED); return; }
    if(h->stage==REQUEST && now-h->request_ms>=1500u) { trial_stop(NO_ACK); return; }
}
/* Volatile sample from the completed strip during trial. This cannot
   prove a working physical LCD or replace independent device recovery. */
static void sample_line(const volatile uint16_t *out, const uint16_t *src, unsigned n) {
    if((health.stage==PROBING || health.stage==REQUEST) && n &&
       (out[0]!=src[0] || out[n/2]!=src[n/2] || out[n-1]!=src[n-1])) health.mismatch=1;
}
static uint32_t eva2_time_value(void) {
    return offline.e.timer ? offline.e.remaining_ms : offline.cal.second;
}
static void trial_after(uint32_t prior_value) {
    Health *h=&health;
    if(h->stage!=PROBING && h->stage!=REQUEST) return;
    uint32_t now=ticks();
    if(h->mismatch) { trial_stop(BAD_PIXELS); return; }
    if(now-h->last>1000u || now-h->start>=120000u) { trial_stop(BAD_TIME); return; }
    int ok=offline.owned && offline.work && !offline.dirty && !offline.lowmem &&
           offline.page && offline_page()==offline.page && (offline.rows==16 || offline.rows==8) &&
           !rt.active && !rt.armed && !rt.takeover && !rt.dual.live && !rt.state &&
           !rt.errors && !rt.overflow_count && !rt.overflow && rt.head==rt.tail &&
           rt.tx_head==rt.tx_tail && !(U32(REG_DMA2D_CR)&1u);
    if(!ok) {
        if(h->stage==REQUEST) { trial_stop(OWNERSHIP); return; }
        h->good=h->counted=h->changes=0;
        h->prior_frames=offline.frames;
        return;
    }
    if(!h->good) {
        h->good=1; h->good_since=now; h->last_change=now;
    }
    h->counted++;
    if(h->prior_frames!=offline.frames) {
        h->prior_frames=offline.frames;
        if(prior_value!=eva2_time_value()) {
            h->changes++; h->last_change=now;
        }
    }
    /* Active clocks and running timers must continue to repaint. Intentional
       pauses cannot supply the dynamic evidence needed to qualify. */
    int dynamic=!offline.e.timer || offline.e.state==EVA_RUNNING;
    if(!dynamic || now-h->last_change>2000u) {
        if(h->stage==REQUEST) { trial_stop(OWNERSHIP); return; }
        h->good=h->counted=h->changes=0;
        return;
    }
    uint32_t row=row_state();
    if(row==STOPPED) { trial_stop(BAD_ROW); return; }
    if(h->stage==REQUEST) {
        if(row==NORMAL) {
            h->stage=READ_BACK;
            rt.confirmed=1;
        }
        return;
    }
    if(row!=PROBING) { trial_stop(EARLY_CLEAR); return; }
    if(!rt.confirmed && rt.boot_seen && rt.gui_ticks>=1000u && now-rt.boot_tick>=60000u &&
       now-h->start>=60000u && h->calls>=1000u && now-h->good_since>=5000u &&
       h->counted>=100u && h->changes>=3u && !offline.work->cache.pending) {
        h->stage=REQUEST; h->request_ms=now; h->requests++;
        /* One vendor confirmation. A subsequent GUI tick must observe
           the whole original row erased before setting rt.confirmed. */
#if FN_TRIAL_CONFIRM != 0x2e010
#error Unexpected stock confirmation address
#endif
        BARRIER();
        (void)FN(FN_TRIAL_CONFIRM, uint32_t (*)(void))();
        BARRIER();
    }
}
