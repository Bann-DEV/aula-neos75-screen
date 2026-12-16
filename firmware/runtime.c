/* Freestanding Thumb-2 runtime. EP0 receives the dual-HID prefix in the
 * USB IRQ. The GUI owns the EP2 queue, final validation and display. */
#include <stdint.h>
#include <stddef.h>
#include "target_addrs.h"

#define RX_CAP 0x2a304u
#define RX ((uint8_t *)ADDR_RX)
#define CANVAS_W 480u
#define CANVAS_H 360u
#define FB0_BASE 0x80001058u          /* Stock LCD Layer 0 scan-out framebuffer (protected by rt_flush_cb) */
#define FB1_BASE ADDR_RGB_BASE        /* Borrowed resource RGB pool start (0x800fe604) */
#define RGB_BYTES (CANVAS_W * CANVAS_H * 2u)
/* Direct double-buffered SDRAM map (all inside stock-verified SDRAM < 0x801ef0a0):
 * - FB0 (0x80001058, 345600 B) and FB1 (0x800fe604, 345600 B) form the hardware VSYNC double buffer.
 * - REGION_RGB (0x800a9e00, 172800 B = 86400 px) uses the idle secondary staging buffer while active.
 * - CACHE_BASE (0x80152c04, 172800 B) uses the entire remainder of the borrowed resource pool (0x7e900).
 */
#define REGION_RGB 0x800a9e00u
#define REGION_BYTES 172800u
#define CACHE_BASE (FB1_BASE + RGB_BYTES)
#define CACHE_BYTES (0x7e900u - RGB_BYTES)
#define CACHE_SLOTS 8u
#define MAX_BATCH_REGIONS 8u
#define MAX_FILL_RECTS 128u
#define HEAP_RESERVE 0x2400u
#define TICK_ACTIVE 5u     /* GUI timer period while the slot is shown (stock: 10 ms) */
#define TICK_STOCK 10u
#define RING 64u
#define TX_RING 32u
#define HOST_TIMEOUT 10000u
#define FN(a, t) ((t)((a) | 1u))
#define U8(a) (*(volatile uint8_t *)(a))
#define U32(a) (*(volatile uint32_t *)(a))
#define BARRIER() __asm volatile("dmb" ::: "memory")

/* SWM341 hardware peripheral registers (identical across all firmware targets). */
#define REG_LCD_CR      0x40002014u /* bit 15 (0x8000): shadow register reload on next VSYNC */
#define REG_LCD_L0_ADDR 0x4000204cu /* Layer 0 framebuffer base address */
#define REG_JPEG_CR     0x4000b004u /* JPEG->CR; bit 3 (8) is self-clearing core reset */
#define REG_DMA2D_CR    0x4000c008u /* bit 0: START/BUSY; bits [9:8]: 0=M2M copy, 3=R2M solid fill */
#define REG_DMA2D_FG    0x4000c010u /* FG source address */
#define REG_DMA2D_FGOFF 0x4000c014u /* FG line offset (src_stride - w, pixels) */
#define REG_DMA2D_FGPF  0x4000c018u /* FG pixel format (2 = RGB565) */
#define REG_DMA2D_OUT   0x4000c030u /* Output destination address */
#define REG_DMA2D_O_OFF 0x4000c034u /* Output line offset (dst_stride - w, pixels) */
#define REG_DMA2D_OCOL  0x4000c03cu /* Output solid color (RGB565 u16) */
#define REG_DMA2D_NLR   0x4000c040u /* ((w - 1) << 16) | (h - 1) */

/* HELLO v5 extended capability bits (flags2 u32 LE, present when HELLO.flags bit 7 is set). */
#define FLAG2_DIRECT_FB      0x00000001u
#define FLAG2_BATCH_REGION   0x00000002u
#define FLAG2_SOLID_FILL     0x00000004u
#define FLAG2_LIVE_BACKLIGHT 0x00000008u
#define FLAG2_BUTTON_EVENTS  0x00000010u
#define FLAG2_HW_DIAG        0x00000020u
#define FLAGS2_ALL (FLAG2_DIRECT_FB | FLAG2_BATCH_REGION | FLAG2_SOLID_FILL | \
                    FLAG2_LIVE_BACKLIGHT | FLAG2_BUTTON_EVENTS | FLAG2_HW_DIAG)

typedef struct { uint32_t header, size, data; } Image;
typedef struct {
    uint32_t magic;
    volatile uint32_t head, tail, overflow, route;
    uint8_t reports[RING][64];
    uint32_t tx_head, tx_tail;
    uint8_t tx[TX_RING][64];
    volatile uint32_t active;
    uint32_t state, type, total, received, crc, block;
    uint32_t ok, errors, seq, last_error, decode_ms;
    uint32_t width, height, jpeg_len;
    uint32_t screen, image, previous, rgb, copy_offset;
    uint32_t boot_tick, confirmed, boot_seen, gui_ticks, frame_tick, restoring;
    Image descriptor;
    uint32_t armed;
    volatile uint32_t host_tick;
    uint32_t previous_page, discard;
    uint32_t pages, page;   /* host pages in the slot (sub 06; 0 = 1) and the one shown */
    uint32_t canvas;        /* a full 480x360 frame is shown: region/batch/fill frames may update it */
    uint32_t region, rx, ry, rw, rh;   /* region: 0 full, 1 'UR', 2 'UC', 3 'UM' batch, 4 'UF' fill */
    uint32_t cache_len[CACHE_SLOTS], cache_crc[CACHE_SLOTS], cache_page;
    uint32_t frame_tag;     /* start byte 8: 0 untagged, else 1 + the host page the frame shows */
    uint32_t takeover;      /* sub 07: knob turns only reported (21), never move a page */
    uint32_t pass;          /* steps the host asked for (sub 30) still to run as plain turns */
    /* v5 direct display, alignment, live backlight & diagnostics state */
    uint32_t front, back;   /* active scan-out framebuffer and off-screen back framebuffer */
    uint32_t rx_off;        /* 0..3 byte alignment prefix inside RX so JPEG/RGB565 is 4-byte aligned */
    uint32_t bl_override;   /* 1 when sub 08 RAM-only PWM backlight override is active */
    uint32_t bl_percent;    /* active override percent (0..100) */
    uint32_t overflow_count, dma2d_ops, flips;
    uint32_t ring_peak, tx_peak;
#ifdef DUAL_HID
    struct {
        volatile uint32_t live, hidden, bad, pending, last, primary, index;
        uint32_t cookie, total, split, check, type, tag;
        uint32_t side, side_index, presenting, verified;
        uint32_t words[16];
    } dual;
#endif
#ifdef EP0_BENCH
    struct {
        volatile uint32_t enabled, pending, cookie, limit, seen, bad, crc, first, last;
        uint32_t verified;
        uint32_t words[16];
#ifdef EP0_LAB
        volatile uint32_t mode, partial_crc;
        uint32_t side_seen, side_crc, side_bad;
#endif
    } ep0;
#endif
} Runtime;

Runtime rt;

/* Trampolines replay the displaced, position-independent prologue. */
extern void stock_ba(const uint8_t *, uint32_t, uint32_t);
extern uint32_t stock_usb(uint32_t, const uint8_t *, uint32_t);
extern void stock_poll(void *);
extern void stock_static(void *);
extern uint32_t stock_anim(uint32_t);
extern uint32_t stock_resource(const void *);
extern void stock_page(uint32_t);
extern void stock_flush_cb(void *, const void *, void *);

static void zero(void *p, uint32_t n) {
    uint8_t *d = p;
    while (n--) *d++ = 0;
}
typedef uint32_t __attribute__((may_alias)) u32a;
static void copy(void *dst, const void *src, uint32_t n) {
    uint8_t *d = dst; const uint8_t *s = src;
    while (n--) *d++ = *s++;
}
/* Word copy for disjoint 4-byte-aligned buffers (e.g. RX <-> page cache slots). */
static void copy_aligned(void *dst, const void *src, uint32_t n) {
    if ((((uintptr_t)dst | (uintptr_t)src) & 3u) == 0u) {
        u32a *d = dst; const u32a *s = src;
        uint32_t words = n >> 2;
        while (words--) *d++ = *s++;
        copy(d, s, n & 3u);
        return;
    }
    copy(dst, src, n);
}
static uint32_t be16(const uint8_t *p) { return (uint32_t)p[0] * 256u + p[1]; }
static uint32_t be32(const uint8_t *p) { return (be16(p) << 16) | be16(p + 2); }
static uint32_t le32(const uint8_t *p) {
    return p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static void put16(uint8_t *p, uint32_t x) { p[0] = (uint8_t)x; p[1] = (uint8_t)(x >> 8); }
static void put32(uint8_t *p, uint32_t x) { put16(p, x); put16(p + 2, x >> 16); }
static uint32_t ticks(void) { return U32(ADDR_TICKS); }
static inline uint8_t *rx_buf(void) { return RX + rt.rx_off; }

/* Replace the stock confirmation init entry with explicit runtime initialization. */
uint32_t rt_init(void) {
    zero(&rt, sizeof(rt));
    rt.magic = 0x3154534eu;
    rt.front = FB0_BASE;
    rt.back = FB1_BASE;
    rt.rgb = FB0_BASE;
    return 0;
}

/* Carve known external RAM from the stock GUI heap, preserving its upper bound. */
uint32_t rt_heap(uint32_t base, uint32_t size) {
    return FN(FN_HEAP_INIT, uint32_t (*)(uint32_t, uint32_t))(base + HEAP_RESERVE, size - HEAP_RESERVE);
}

/* Hardware DMA2D primitives (SWM341 0x4000C008): synchronous busy-poll, zero osDelay(1) stalls. */
static void dma2d_wait(void) {
    uint32_t guard = 1000000u;
    while ((U32(REG_DMA2D_CR) & 1u) && guard--) {}
}
static void dma2d_copy(uint32_t dst, uint32_t src, uint32_t w, uint32_t h,
                       uint32_t dst_stride, uint32_t src_stride) {
    if (!w || !h) return;
    dma2d_wait();
    U32(REG_DMA2D_FG)    = src;
    U32(REG_DMA2D_FGOFF) = src_stride - w;
    U32(REG_DMA2D_FGPF)  = 2u;
    U32(REG_DMA2D_OUT)   = dst;
    U32(REG_DMA2D_O_OFF) = dst_stride - w;
    U32(REG_DMA2D_NLR)   = ((w - 1u) << 16) | (h - 1u);
    uint32_t cr = U32(REG_DMA2D_CR) & ~0x300u;
    U32(REG_DMA2D_CR)    = cr;
    U32(REG_DMA2D_CR)    = cr | 1u;
    dma2d_wait();
    rt.dma2d_ops++;
}
static void dma2d_fill(uint32_t dst, uint32_t rgb565, uint32_t w, uint32_t h, uint32_t dst_stride) {
    if (!w || !h) return;
    dma2d_wait();
    U32(REG_DMA2D_OCOL)  = rgb565 & 0xffffu;
    U32(REG_DMA2D_OUT)   = dst;
    U32(REG_DMA2D_O_OFF) = dst_stride - w;
    U32(REG_DMA2D_NLR)   = ((w - 1u) << 16) | (h - 1u);
    uint32_t cr = U32(REG_DMA2D_CR) & ~0x300u;
    U32(REG_DMA2D_CR)    = cr;
    U32(REG_DMA2D_CR)    = cr | 0x301u;
    dma2d_wait();
    rt.dma2d_ops++;
}

/* Hardware LCD Layer 0 framebuffer atomic VSYNC flip. */
static void lcd_set_fb(uint32_t addr) {
    BARRIER();
    U32(REG_LCD_L0_ADDR) = addr;
    U32(REG_LCD_CR) |= 0x8000u;
    BARRIER();
}
static void flip_fb(void) {
    uint32_t shown = rt.back;
    lcd_set_fb(shown);
    rt.back = rt.front;
    rt.front = shown;
    rt.rgb = shown;
    rt.flips++;
}
static void clear_and_flip(void) {
    dma2d_fill(rt.back, 0u, CANVAS_W, CANVAS_H, CANVAS_W);
    flip_fb();
    rt.canvas = 0;
}

/* RAM-only PWM backlight helpers (zero flash writes). */
static uint32_t saved_backlight_pct(void) {
    uint32_t pct = (uint32_t)U8(ADDR_BRIGHTNESS) * 10u;
    if (pct < 10u) pct = 10u;
    if (pct > 100u) pct = 100u;
    return pct;
}
static void restore_backlight(void) {
    if (rt.bl_override) {
        rt.bl_override = 0;
        uint32_t pct = saved_backlight_pct();
        rt.bl_percent = pct;
        FN(FN_BACKLIGHT_SET, void (*)(uint32_t))(pct);
    }
}

/* Intercept stock LVGL flush_cb while the direct realtime framebuffer is active. */
void rt_flush_cb(void *disp_drv, const void *area, void *color_p) {
    if (rt.magic == 0x3154534eu && rt.active) {
        FN(FN_LV_DISP_FLUSH_READY, void (*)(void *))(disp_drv);
        return;
    }
    stock_flush_cb(disp_drv, area, color_p);
}

static void enqueue(const uint8_t *p, uint32_t n) {
    uint32_t h = rt.head;
    uint32_t used = h - rt.tail;
    if (n != 64u || used >= RING) {
        rt.overflow = 1;
        rt.overflow_count++;
        return;
    }
    copy(rt.reports[h & (RING - 1u)], p, 64u);
    BARRIER();
    rt.head = h + 1u;
    if (used + 1u > rt.ring_peak) rt.ring_peak = used + 1u;
}

/* HID producer: bounded report copy and flags only, with no stock upload calls. */
#ifdef EP0_WIDE
static void ep0_side(const uint8_t *p);
#endif
void rt_ba(const uint8_t *p, uint32_t n, uint32_t source) {
    if (rt.magic != 0x3154534eu) return;
    if (source != 0xcu) { if (!rt.active) stock_ba(p, n, source); return; }
    if (n >= 8u && p[0] == 0xba && p[1] == 6 && p[2] == 0xaa) {
        if (p[3] == 0x5a || p[3] == 0x5b) rt.route = 1;
        else if (!rt.active) rt.route = 0;
    }
    if (rt.route) rt.host_tick = ticks();
    if (rt.route || rt.active) enqueue(p, n);
    else stock_ba(p, n, source);
}
uint32_t rt_usb(uint32_t context, const uint8_t *p, uint32_t n) {
    if (p && n >= 2u && p[0] == 0xa5 && p[1] == 0x3b) {
#ifdef EP0_WIDE
        if (n == 64u && p[5] == 0x0cu) { ep0_side(p); return 0; }
#endif
        rt.host_tick = ticks();
        enqueue(p, n);
        return 0;
    }
    return stock_usb(context, p, n);
}
#ifdef FN_A5_ROUTE
/* Nov 11 2026+ vtask_hid fast-paths 0xA5 reports directly to FN_A5_ROUTE (skipping
 * usb_parse). Intercept A5 3B on that BL in the same HID producer task.
 */
uint32_t rt_usb_a5(uint32_t a0, uint32_t a1, uint32_t a2, const uint8_t *p, uint32_t n, uint32_t a5, uint32_t a6) {
    if (p && n >= 2u && p[0] == 0xa5 && p[1] == 0x3b) {
#ifdef EP0_WIDE
        if (n == 64u && p[5] == 0x0cu) { ep0_side(p); return 0; }
#endif
        rt.host_tick = ticks();
        enqueue(p, n);
        return 0;
    }
    return FN(FN_A5_ROUTE, uint32_t (*)(uint32_t, uint32_t, uint32_t, const uint8_t *, uint32_t, uint32_t, uint32_t))
        (a0, a1, a2, p, n, a5, a6);
}
#endif

static uint8_t *new_tx(void) {
    if (rt.tx_head - rt.tx_tail >= TX_RING) return 0;
    uint8_t *p = rt.tx[rt.tx_head & (TX_RING - 1u)];
    zero(p, 64u);
    return p;
}
static void commit_tx(void) {
    rt.tx_head++;
    uint32_t used = rt.tx_head - rt.tx_tail;
    if (used > rt.tx_peak) rt.tx_peak = used;
}
static void checksum(uint8_t *p, uint32_t end) {
    uint32_t s = 0;
    for (uint32_t i = 1; i < end; i++) s += p[i];
    p[end] = (uint8_t)~s;
}
static void reply(const uint8_t *fields, uint32_t n) {
    uint8_t *p = new_tx();
    if (!p || n > 57u) return;
    p[0] = 0xa5; p[1] = 0x3b; p[3] = (uint8_t)(n + 1u);
    copy(p + 5, fields, n);
    checksum(p, 5u + n);
    commit_tx();
}
static void visibility_event(uint32_t reason) {
    uint8_t f[3] = {0x20, (uint8_t)rt.active, (uint8_t)reason};
    reply(f, 3u);
}
static uint32_t page_count(void) { return rt.pages ? rt.pages : 1u; }
static void page_event(void) {
    uint8_t f[3] = {0x22, (uint8_t)rt.page, (uint8_t)page_count()};
    reply(f, 3u);
}
static uint32_t slot_bytes(void) { return (CACHE_BYTES / page_count()) & ~3u; }
static uint8_t *slot(uint32_t page) { return (uint8_t *)(CACHE_BASE + page * slot_bytes()); }
static void forget_cache(void) { for (uint32_t i = 0; i < CACHE_SLOTS; i++) rt.cache_len[i] = 0; }
static void ack(uint32_t first) {
    uint8_t *p = new_tx();
    if (!p) return;
    p[0] = 0xba; p[1] = 7; p[2] = 0xa5; p[3] = (uint8_t)rt.type;
    p[5] = 2; p[6] = 0xfe; p[7] = (uint8_t)first;
    uint32_t s = p[3] + p[4] + p[5] + p[6] + p[7];
    p[8] = (uint8_t)~s;
    commit_tx();
}
void rt_event(uint32_t status, uint32_t ms) {
#ifdef DUAL_HID
    uint8_t f[10];
#else
    uint8_t f[6];
#endif
    rt.seq = (rt.seq + 1u) & 65535u;
    if (status == 1u) rt.ok++; else rt.errors++;
    rt.last_error = status == 1u ? 0u : status;
    rt.decode_ms = ms > 65535u ? 65535u : ms;
    f[0] = 0x10; f[1] = (uint8_t)status;
    put16(f + 2, rt.seq); put16(f + 4, rt.decode_ms);
#ifdef DUAL_HID
    if (rt.dual.presenting) {
        put32(f + 6, rt.dual.presenting);
        rt.dual.presenting = 0;
#if PATCH_VERSION == 5
        if (status == 1u && rt.region != 2u) rt.dual.verified = 1;
#endif
        reply(f, 10u);
        return;
    }
#endif
    reply(f, 6u);
}
static void fail(uint32_t status) {
    rt.state = 0; rt.total = rt.received = 0;
    rt_event(status, 0);
}

/* Reflected IEEE 802.3 / zlib CRC-32 table (polynomial 0xedb88320), placed in .rodata (.text). */
static const uint32_t crc_table[256] = {
    0x00000000u, 0x77073096u, 0xee0e612cu, 0x990951bau, 0x076dc419u, 0x706af48fu, 0xe963a535u, 0x9e6495a3u,
    0x0edb8832u, 0x79dcb8a4u, 0xe0d5e91eu, 0x97d2d988u, 0x09b64c2bu, 0x7eb17cbdu, 0xe7b82d07u, 0x90bf1d91u,
    0x1db71064u, 0x6ab020f2u, 0xf3b97148u, 0x84be41deu, 0x1adad47du, 0x6ddde4ebu, 0xf4d4b551u, 0x83d385c7u,
    0x136c9856u, 0x646ba8c0u, 0xfd62f97au, 0x8a65c9ecu, 0x14015c4fu, 0x63066cd9u, 0xfa0f3d63u, 0x8d080df5u,
    0x3b6e20c8u, 0x4c69105eu, 0xd56041e4u, 0xa2677172u, 0x3c03e4d1u, 0x4b04d447u, 0xd20d85fdu, 0xa50ab56bu,
    0x35b5a8fau, 0x42b2986cu, 0xdbbbc9d6u, 0xacbcf940u, 0x32d86ce3u, 0x45df5c75u, 0xdcd60dcfu, 0xabd13d59u,
    0x26d930acu, 0x51de003au, 0xc8d75180u, 0xbfd06116u, 0x21b4f4b5u, 0x56b3c423u, 0xcfba9599u, 0xb8bda50fu,
    0x2802b89eu, 0x5f058808u, 0xc60cd9b2u, 0xb10be924u, 0x2f6f7c87u, 0x58684c11u, 0xc1611dabu, 0xb6662d3du,
    0x76dc4190u, 0x01db7106u, 0x98d220bcu, 0xefd5102au, 0x71b18589u, 0x06b6b51fu, 0x9fbfe4a5u, 0xe8b8d433u,
    0x7807c9a2u, 0x0f00f934u, 0x9609a88eu, 0xe10e9818u, 0x7f6a0dbbu, 0x086d3d2du, 0x91646c97u, 0xe6635c01u,
    0x6b6b51f4u, 0x1c6c6162u, 0x856530d8u, 0xf262004eu, 0x6c0695edu, 0x1b01a57bu, 0x8208f4c1u, 0xf50fc457u,
    0x65b0d9c6u, 0x12b7e950u, 0x8bbeb8eau, 0xfcb9887cu, 0x62dd1ddfu, 0x15da2d49u, 0x8cd37cf3u, 0xfbd44c65u,
    0x4db26158u, 0x3ab551ceu, 0xa3bc0074u, 0xd4bb30e2u, 0x4adfa541u, 0x3dd895d7u, 0xa4d1c46du, 0xd3d6f4fbu,
    0x4369e96au, 0x346ed9fcu, 0xad678846u, 0xda60b8d0u, 0x44042d73u, 0x33031de5u, 0xaa0a4c5fu, 0xdd0d7cc9u,
    0x5005713cu, 0x270241aau, 0xbe0b1010u, 0xc90c2086u, 0x5768b525u, 0x206f85b3u, 0xb966d409u, 0xce61e49fu,
    0x5edef90eu, 0x29d9c998u, 0xb0d09822u, 0xc7d7a8b4u, 0x59b33d17u, 0x2eb40d81u, 0xb7bd5c3bu, 0xc0ba6cadu,
    0xedb88320u, 0x9abfb3b6u, 0x03b6e20cu, 0x74b1d29au, 0xead54739u, 0x9dd277afu, 0x04db2615u, 0x73dc1683u,
    0xe3630b12u, 0x94643b84u, 0x0d6d6a3eu, 0x7a6a5aa8u, 0xe40ecf0bu, 0x9309ff9du, 0x0a00ae27u, 0x7d079eb1u,
    0xf00f9344u, 0x8708a3d2u, 0x1e01f268u, 0x6906c2feu, 0xf762575du, 0x806567cbu, 0x196c3671u, 0x6e6b06e7u,
    0xfed41b76u, 0x89d32be0u, 0x10da7a5au, 0x67dd4accu, 0xf9b9df6fu, 0x8ebeeff9u, 0x17b7be43u, 0x60b08ed5u,
    0xd6d6a3e8u, 0xa1d1937eu, 0x38d8c2c4u, 0x4fdff252u, 0xd1bb67f1u, 0xa6bc5767u, 0x3fb506ddu, 0x48b2364bu,
    0xd80d2bdau, 0xaf0a1b4cu, 0x36034af6u, 0x41047a60u, 0xdf60efc3u, 0xa867df55u, 0x316e8eefu, 0x4669be79u,
    0xcb61b38cu, 0xbc66831au, 0x256fd2a0u, 0x5268e236u, 0xcc0c7795u, 0xbb0b4703u, 0x220216b9u, 0x5505262fu,
    0xc5ba3bbeu, 0xb2bd0b28u, 0x2bb45a92u, 0x5cb36a04u, 0xc2d7ffa7u, 0xb5d0cf31u, 0x2cd99e8bu, 0x5bdeae1du,
    0x9b64c2b0u, 0xec63f226u, 0x756aa39cu, 0x026d930au, 0x9c0906a9u, 0xeb0e363fu, 0x72076785u, 0x05005713u,
    0x95bf4a82u, 0xe2b87a14u, 0x7bb12baeu, 0x0cb61b38u, 0x92d28e9bu, 0xe5d5be0du, 0x7cdcefb7u, 0x0bdbdf21u,
    0x86d3d2d4u, 0xf1d4e242u, 0x68ddb3f8u, 0x1fda836eu, 0x81be16cdu, 0xf6b9265bu, 0x6fb077e1u, 0x18b74777u,
    0x88085ae6u, 0xff0f6a70u, 0x66063bcau, 0x11010b5cu, 0x8f659effu, 0xf862ae69u, 0x616bffd3u, 0x166ccf45u,
    0xa00ae278u, 0xd70dd2eeu, 0x4e048354u, 0x3903b3c2u, 0xa7672661u, 0xd06016f7u, 0x4969474du, 0x3e6e77dbu,
    0xaed16a4au, 0xd9d65adcu, 0x40df0b66u, 0x37d83bf0u, 0xa9bcae53u, 0xdebb9ec5u, 0x47b2cf7fu, 0x30b5ffe9u,
    0xbdbdf21cu, 0xcabac28au, 0x53b39330u, 0x24b4a3a6u, 0xbad03605u, 0xcdd70693u, 0x54de5729u, 0x23d967bfu,
    0xb3667a2eu, 0xc4614ab8u, 0x5d681b02u, 0x2a6f2b94u, 0xb40bbe37u, 0xc30c8ea1u, 0x5a05df1bu, 0x2d02ef8du
};
static uint32_t crc_update(uint32_t crc, const uint8_t *p, uint32_t n) {
    while (n--) crc = (crc >> 8) ^ crc_table[(crc ^ *p++) & 0xffu];
    return crc;
}
#ifdef DUAL_HID
#include "dual_hid.h"
#elif defined(EP0_BENCH)
#include "ep0_bench.h"
#ifdef EP0_BULK
#include "usb_bulk.h"
#endif
#endif
void rt_receive(const uint8_t *p) {
    uint32_t n = p[1];
    if (p[0] != 0xba) return;
#ifdef DUAL_HID
    if (rt.dual.live) {
        if (n != 6u || p[2] != 0xaau || (p[3] != 0x5au && p[3] != 0x5bu)) return;
        dual_cancel();
    }
#endif
    if (n == 6u && p[2] == 0xaa && (p[3] == 0x5a || p[3] == 0x5b || p[3] == 0xb0 || p[3] == 0xfc)) {
        if (p[3] != 0x5a && p[3] != 0x5b) { rt_event(4u, 0); return; }
        if (!rt.active && !rt.armed) { rt_event(5u, 0); return; }
        if (rt.state >= 2u) { rt_event(4u, 0); return; }
        if (rt.state) rt.errors++;
        uint32_t total = be32(p + 4);
        if (total < 9u || total > RX_CAP) { rt_event(3u, 0); return; }
        rt.discard = !rt.active;
        rt.frame_tag = p[8];
        rt.type = p[3]; rt.total = total; rt.received = rt.block = 0;
        rt.rx_off = 0;
        rt.crc = 0xffffffffu; rt.state = 1u; ack(1u); return;
    }
    if (rt.state != 1u) return;
    if (!n || n > 62u) { fail(3u); return; }
    uint32_t remain = rt.total - rt.received, room = 4096u - rt.block;
    if (n > room || n > remain) { fail(3u); return; }
    uint32_t crc = crc_update(rt.crc, p + 2, n);
    if (n == room) {
        if (n > 58u) { fail(3u); return; }
        if ((crc ^ 0xffffffffu) != le32(p + 2u + n)) { fail(3u); return; }
    }
    /* Align the payload inside RX on the first packet so JPEG/RGB565 starts on a 4-byte boundary. */
    if (!rt.discard) {
        if (rt.received == 0u && rt.total <= RX_CAP - 4u) {
            if (rt.type == 0x5b) rt.rx_off = 3u;
            else if (rt.type == 0x5a && n >= 2u) {
                if (p[2] == 0x55 && p[3] == 0x42) rt.rx_off = 3u;       /* 'UB' 13B hdr -> RX+16 */
                else if (p[2] == 0x55 && p[3] == 0x52) rt.rx_off = 2u;  /* 'UR' 14B hdr -> RX+16 */
            }
        }
        copy(RX + rt.rx_off + rt.received, p + 2, n);
    }
    rt.crc = crc;
    rt.received += n; rt.block += n;
    if (rt.block == 4096u) { rt.block = 0; rt.crc = 0xffffffffu; ack(0); }
    if (rt.received == rt.total) {
        if (rt.discard) { rt.state = 0; rt_event(5u, 0); }
        else rt.state = 2u;
    }
}

/* Strict bounded baseline grammar protects the vendor's less defensive parser. */
uint32_t rt_jpeg(const uint8_t *p, uint32_t n, uint32_t w, uint32_t h) {
    if (n < 4u || p[0] != 255u || p[1] != 0xd8u || p[n - 2u] != 255u || p[n - 1u] != 0xd9u) return 0;
    uint32_t pos = 2u, sof = 0, qt = 0, dc = 0, ac = 0, dri = 0;
    while (pos + 4u <= n) {
        if (p[pos++] != 255u) return 0;
        uint32_t marker = p[pos++];
        uint32_t len = be16(p + pos);
        if (len < 2u || len > n - pos) return 0;
        const uint8_t *q = p + pos + 2u; uint32_t size = len - 2u;
        if (marker == 0xc0u) {
            if (sof || size != 15u || q[0] != 8u || be16(q + 1u) != h || be16(q + 3u) != w || q[5] != 3u
                || q[6] != 1u || (q[7] != 0x11u && q[7] != 0x21u && q[7] != 0x22u) || q[8] != 0u
                || q[9] != 2u || q[10] != 0x11u || q[11] != 1u
                || q[12] != 3u || q[13] != 0x11u || q[14] != 1u) return 0;
            sof = 1u;
        } else if (marker == 0xdbu) {
            uint32_t k = 0;
            while (k < size) {
                if (size - k < 65u || q[k] > 1u) return 0;
                qt |= 1u << q[k++];
                for (uint32_t j = 0; j < 64u; j++) if (!q[k++]) return 0;
            }
        } else if (marker == 0xc4u) {
            uint32_t k = 0;
            while (k < size) {
                if (size - k < 17u) return 0;
                uint32_t id = q[k++], count = 0, slots = 1u;
                if (id != 0u && id != 1u && id != 0x10u && id != 0x11u) return 0;
                for (uint32_t j = 0; j < 16u; j++) {
                    slots *= 2u;
                    if (q[k + j] >= slots) return 0;
                    slots -= q[k + j]; count += q[k + j];
                }
                k += 16u;
                if (!count || (!(id & 16u) && count < 2u) || count > 256u || count > size - k) return 0;
                uint32_t seen[8]; zero(seen, sizeof(seen));
                for (uint32_t j = 0; j < count; j++) {
                    uint32_t v = q[k + j];
                    if (!(id & 16u) ? v > 11u : ((v & 15u) > 10u || (!(v & 15u) && v != 0u && v != 0xf0u))) return 0;
                    if (seen[v >> 5] & (1u << (v & 31u))) return 0;
                    seen[v >> 5] |= 1u << (v & 31u);
                }
                k += count;
                if (id & 16u) ac |= 1u << (id & 1u); else dc |= 1u << id;
            }
        } else if (marker == 0xddu) {
            if (size != 2u || !be16(q)) return 0;
            dri = 1u;
        } else if (marker == 0xdau) {
            if (!sof || qt != 3u || dc != 3u || ac != 3u || size != 10u || q[0] != 3u
                || q[1] != 1u || q[2] != 0u || q[3] != 2u || q[4] != 0x11u || q[5] != 3u
                || q[6] != 0x11u || q[7] != 0u || q[8] != 63u || q[9] != 0u) return 0;
            pos += len;
            if (pos >= n - 2u) return 0;
            while (pos < n - 2u) {
                if (p[pos++] == 255u) {
                    if (pos >= n - 2u) return 0;
                    uint32_t v = p[pos++];
                    if (v && (!dri || v < 0xd0u || v > 0xd7u)) return 0;
                }
            }
            return pos == n - 2u;
        } else if (marker == 0xe0u) {
            if (size < 14u || q[0] != 'J' || q[1] != 'F' || q[2] != 'I' || q[3] != 'F' || q[4]
                || size != 14u + 3u * q[12] * q[13]) return 0;
        } else if (marker != 0xfeu) return 0;
        pos += len;
    }
    return 0;
}

/* 'U','R', w, h, x, y (u16 BE), jpeg_len (u32 BE), JPEG: replaces one w x h rectangle. */
static uint32_t validate_region(void) {
    const uint8_t *buf = rx_buf();
    if (rt.total < 19u) return 3u;
    uint32_t w = be16(buf + 2u), h = be16(buf + 4u), x = be16(buf + 6u), y = be16(buf + 8u);
    uint32_t n = be32(buf + 10u);
    if (!w || !h || (w & 15u) || (h & 15u) || (x & 1u) || (y & 1u) || x + w > CANVAS_W || y + h > CANVAS_H
        || w * h * 2u > REGION_BYTES || n != rt.total - 14u) return 3u;
    if (!rt.canvas) return 6u;
    rt.region = 1u; rt.rx = x; rt.ry = y; rt.rw = w; rt.rh = h; rt.jpeg_len = n;
    return rt_jpeg(buf + 14u, n, w, h) ? 0u : 2u;
}
/* 'U','C', page, 0, jpeg_len (u32 BE), JPEG of the whole 480x360 canvas: stored, not shown. */
static uint32_t validate_cache(void) {
    const uint8_t *buf = rx_buf();
    if (rt.total < 17u) return 3u;
    uint32_t page = buf[2], n = be32(buf + 4u);
    if (buf[3] || page >= page_count() || n != rt.total - 8u || n > slot_bytes()) return 3u;
    rt.region = 2u; rt.cache_page = page; rt.jpeg_len = n;
    return rt_jpeg(buf + 8u, n, CANVAS_W, CANVAS_H) ? 0u : 2u;
}
/* 'U','M', count (1..8), flags (0), then count * (x,y,w,h u16 BE, len u32 BE, jpeg[len], pad_to_4). */
static uint32_t validate_batch(void) {
    const uint8_t *buf = rx_buf();
    if (rt.total < 20u) return 3u;
    uint32_t count = buf[2];
    if (!count || count > MAX_BATCH_REGIONS || buf[3]) return 3u;
    if (!rt.canvas) return 6u;
    uint32_t pos = 4u;
    for (uint32_t i = 0; i < count; i++) {
        if (pos + 12u > rt.total) return 3u;
        uint32_t x = be16(buf + pos), y = be16(buf + pos + 2u);
        uint32_t w = be16(buf + pos + 4u), h = be16(buf + pos + 6u);
        uint32_t len = be32(buf + pos + 8u);
        pos += 12u;
        uint32_t padded = (len + 3u) & ~3u;
        if (!w || !h || (w & 15u) || (h & 15u) || (x & 1u) || (y & 1u)
            || x + w > CANVAS_W || y + h > CANVAS_H
            || w * h * 2u > REGION_BYTES || !len || padded < len || pos + padded > rt.total) return 3u;
        for (uint32_t k = len; k < padded; k++) if (buf[pos + k]) return 3u;
        if (!rt_jpeg(buf + pos, len, w, h)) return 2u;
        pos += padded;
    }
    if (pos != rt.total) return 3u;
    rt.region = 3u;
    return 0u;
}
/* 'U','F', count (u16 BE, 1..128), then count * (x, y, w, h, rgb565 u16 BE). */
static uint32_t validate_fill(void) {
    const uint8_t *buf = rx_buf();
    if (rt.total < 14u) return 3u;
    uint32_t count = be16(buf + 2u);
    if (!count || count > MAX_FILL_RECTS || rt.total != 4u + count * 10u) return 3u;
    if (!rt.canvas) return 6u;
    for (uint32_t i = 0; i < count; i++) {
        const uint8_t *e = buf + 4u + i * 10u;
        uint32_t x = be16(e), y = be16(e + 2u), w = be16(e + 4u), h = be16(e + 6u);
        if (!w || !h || x + w > CANVAS_W || y + h > CANVAS_H) return 3u;
    }
    rt.region = 4u;
    return 0u;
}
uint32_t rt_validate(void) {
    const uint8_t *buf = rx_buf();
    rt.region = 0;
    if (rt.total < 9u || rt.total > RX_CAP || rt.received != rt.total) return 3u;
    if (rt.type == 0x5au && buf[0] == 0x55u) {
        if (buf[1] == 0x52u) return validate_region();
        if (buf[1] == 0x43u) return validate_cache();
        if (buf[1] == 0x4du) return validate_batch();
        if (buf[1] == 0x46u) return validate_fill();
    }
    uint32_t w = be16(buf + 2u), h = be16(buf + 4u);
    if (!w || !h || w > CANVAS_W || h > CANVAS_H || ((w | h) & 1u) || buf[6] || buf[7] != 1u || buf[8]) return 3u;
    rt.width = w; rt.height = h;
    if (rt.type == 0x5bu) return buf[0] == 0x57u && buf[1] == 0x51u && rt.total == 9u + w * h * 2u ? 0u : 3u;
    if (rt.type != 0x5au || buf[0] != 0x55u || buf[1] != 0x42u || rt.total < 17u) return 3u;
    uint32_t n = be32(buf + 9u);
    if (n != rt.total - 13u) return 3u;
    rt.jpeg_len = n;
    return rt_jpeg(buf + 13u, n, w, h) ? 0u : 2u;
}

static uint32_t enter(uint32_t clear_now) {
    if (rt.active) return 0;
    /* Do not steal the scratch area from an in-progress stock transfer. */
    if (U32(ADDR_UPLOAD_BUSY1) || U32(ADDR_UPLOAD_BUSY2)) return 4u;
    if (!rt.screen) {
        rt.screen = FN(FN_LV_OBJ_CREATE, uint32_t (*)(uint32_t))(0);
        if (!rt.screen) return 3u;
        FN(FN_LV_OBJ_SET_SIZE, void (*)(uint32_t, uint32_t, uint32_t))(rt.screen, CANVAS_W, CANVAS_H);
        FN(FN_LV_CLEAR_INSETS, void (*)(uint32_t))(rt.screen);
        FN(FN_LV_SET_SCROLLBAR, void (*)(uint32_t, uint32_t))(rt.screen, 0);
        FN(FN_LV_SET_BG_OPA, void (*)(uint32_t, uint32_t, uint32_t))(rt.screen, 255u, 0);
        FN(FN_LV_SET_BG_COLOR, void (*)(uint32_t, uint32_t, uint32_t))(rt.screen, 0, 0);
        FN(FN_LV_SET_BG_GRAD, void (*)(uint32_t, uint32_t, uint32_t))(rt.screen, 0, 0);
    }
    if (!rt.image) {
        rt.image = FN(FN_LV_IMG_CREATE, uint32_t (*)(uint32_t))(rt.screen);
        if (!rt.image) return 3u;
        FN(FN_LV_OBJ_SET_POS, void (*)(uint32_t, uint32_t, uint32_t))(rt.image, 0, 0);
        FN(FN_LV_OBJ_SET_SIZE, void (*)(uint32_t, uint32_t, uint32_t))(rt.image, CANVAS_W, CANVAS_H);
    }
    /* Keep rt.image hidden: v5 drives LCD->L[0].ADDR directly via DMA2D + hardware JPEG. */
    FN(FN_LV_OBJ_ADD_FLAG, void (*)(uint32_t, uint32_t))(rt.image, 1u);
    rt.canvas = 0;
    rt.front = FB0_BASE;
    rt.back = FB1_BASE;
    rt.rgb = FB0_BASE;
    rt.previous = FN(FN_LV_SCR_ACT, uint32_t (*)(void))();
    rt.previous_page = U8(ADDR_CUR_PAGE);
    if (rt.state) rt_event(5u, 0);
    rt.state = 0;
    rt.discard = 0;
    rt.restoring = 0;
    rt.armed = 1u; rt.active = 1u; BARRIER();
    FN(FN_LV_SCR_LOAD, void (*)(uint32_t))(rt.screen);
    if (clear_now) clear_and_flip();
    return 0;
}
static void hide(void) {
    if (rt.active) {
#ifdef DUAL_HID
        /* Drain an in-flight Feature without writing stock scratch memory once hidden. */
        if (rt.dual.live) { rt.dual.hidden = 1; BARRIER(); }
#endif
        if (rt.state) rt_event(5u, 0);
        rt.state = rt.total = rt.received = 0;
        restore_backlight();
        /* Preserve the last visible host frame on FB0 before restoring LCD scan-out to FB0,
         * preventing any brief flash of an older back buffer before LVGL repaints the stock page.
         */
        if (rt.front != FB0_BASE) {
            dma2d_copy(FB0_BASE, rt.front, CANVAS_W, CANVAS_H, CANVAS_W, CANVAS_W);
        }
        lcd_set_fb(FB0_BASE);
        rt.front = FB0_BASE;
        rt.back = FB1_BASE;
        rt.rgb = FB0_BASE;
        rt.restoring = 2u;
        FN(FN_LV_OBJ_ADD_FLAG, void (*)(uint32_t, uint32_t))(rt.image, 1u);
        rt.canvas = 0;
        FN(FN_LV_CACHE_INVAL, void (*)(uint32_t))(0);
        FN(FN_CLOSE_COOKIE, void (*)(void))();
        U32(ADDR_RES_COOKIE) = 0;
        BARRIER(); rt.active = 0;
    }
}
static void restore_previous(void) {
    rt.restoring = 2u;
    U8(ADDR_CUR_PAGE) = (uint8_t)rt.previous_page;
    FN(FN_LV_SCR_LOAD, void (*)(uint32_t))(rt.previous);
    FN(FN_LV_OBJ_INVAL, void (*)(uint32_t))(rt.previous);
}
static uint32_t leave(void) {
    uint32_t was_visible = rt.active;
    hide();
    restore_backlight();
    if (was_visible) {
        if (rt.state) rt_event(5u, 0);
        rt.state = rt.total = rt.received = 0;
        restore_previous();
    }
    rt.armed = 0; rt.takeover = rt.pass = 0;
    return 0;
}

#ifndef OFF_ANIM3_SCR
#define OFF_ANIM3_SCR 0xe4u
#endif
#ifndef OFF_ANIM3_TMR
#define OFF_ANIM3_TMR 0x104u
#endif
static void stop_previous_animation(void) {
    uint32_t prev = rt.previous;
    if (prev && prev == U32(ADDR_GUI_CTX + 0x10u) && U32(ADDR_GUI_CTX + 0x3cu))
        FN(FN_STOP_ANIM1, void (*)(uint32_t))(ADDR_GUI_CTX);
    if (prev && prev == U32(ADDR_GUI_CTX + 0xa8u) && U32(ADDR_GUI_CTX + 0xc8u))
        FN(FN_STOP_ANIM2, void (*)(void))();
    if (prev && prev == U32(ADDR_GUI_CTX + OFF_ANIM3_SCR) && U32(ADDR_GUI_CTX + OFF_ANIM3_TMR))
        FN(FN_STOP_ANIM3, void (*)(uint32_t))(ADDR_GUI_CTX);
}

/* Map stock key codes (non-turn) to canonical (button_id, action: 1=press, 2=hold). */
static void map_button(uint32_t code, uint32_t *btn, uint32_t *action) {
    switch (code) {
    case 0x0au: *btn = 3u; *action = 1u; break;
    case 0x02u: *btn = 3u; *action = 2u; break;
    case 0x1bu: *btn = 0u; *action = 2u; break;
    case 0x0bu: *btn = 1u; *action = 2u; break;
    case 0x09u: *btn = 2u; *action = 2u; break;
    case 0x08u: *btn = 4u; *action = 1u; break;
    case 0x03u: *btn = 4u; *action = 2u; break;
    case 0x04u: *btn = 5u; *action = 1u; break;
    case 0x05u: *btn = 6u; *action = 1u; break;
    case 0x06u: *btn = 7u; *action = 1u; break;
    case 0x53u: *btn = 9u; *action = 1u; break;
    default:    *btn = code & 0xffu; *action = 1u; break;
    }
}

static uint32_t has_valid_cache(uint32_t page);
static uint32_t show_cached(void);

void rt_key(uint32_t code) {
    uint32_t dir = (code == 0x12u || code == 0x13u) ? 1u : (code == 0x11u || code == 0x14u) ? 255u : 0u;
    if (!rt.armed) {
        FN(FN_STOCK_KEY, void (*)(uint32_t))(code);
        return;
    }
    if (!dir) {
        if (code) {
            uint32_t btn = 0, act = 1u;
            map_button(code, &btn, &act);
            uint32_t taken = (rt.active || rt.takeover) ? 1u : 0u;
            uint8_t bf[5] = {0x23, (uint8_t)btn, (uint8_t)act, (uint8_t)code, (uint8_t)taken};
            reply(bf, 5u);
            if (taken) return;
        }
        FN(FN_STOCK_KEY, void (*)(uint32_t))(code);
        return;
    }
    uint8_t f[3] = {0x21, (uint8_t)dir, 1u};
    if (rt.takeover) {
        if (!rt.pass) { reply(f, 3u); return; }
        rt.pass--;
    } else reply(f, 2u);
    if ((!(U8(ADDR_PAGE_GATE) & 1u) && U32(ADDR_GUI_CTX)) || U8(ADDR_PAGE_BUSY)) {
        FN(FN_STOCK_KEY, void (*)(uint32_t))(code);
        return;
    }
    if (rt.active) {
        uint32_t next = dir == 1u ? rt.page + 1u : rt.page - 1u;
        if (next < page_count()) {
            rt.page = next;
            if (rt.cache_len[rt.page]) show_cached();
            page_event();
            return;
        }
        hide();
        stop_previous_animation();
        U8(ADDR_CUR_PAGE) = dir == 1u ? 5u : 0u;
        FN(FN_STOCK_KEY, void (*)(uint32_t))(code);
        visibility_event(1u);
    } else if ((dir == 1u && U8(ADDR_CUR_PAGE) == 5u) || (dir == 255u && U8(ADDR_CUR_PAGE) == 0u)) {
        uint32_t target_page = dir == 1u ? 0u : page_count() - 1u;
        uint32_t cached = has_valid_cache(target_page);
        if (!enter(!cached)) {
            rt.page = target_page;
            if (cached && !show_cached()) clear_and_flip();
            if (page_count() > 1u) page_event();
            visibility_event(1u);
        } else FN(FN_STOCK_KEY, void (*)(uint32_t))(code);
    } else FN(FN_STOCK_KEY, void (*)(uint32_t))(code);
}
void rt_static_save(uint32_t key, uint32_t value) {
    if (rt.restoring != 1u) FN(FN_STATIC_SAVE, void (*)(uint32_t, uint32_t))(key, value);
}
void rt_status_save(const void *data, uint32_t key, uint32_t size) {
    if (rt.restoring == 2u && data == (const void *)ADDR_STATUS_SAVE_BUF && key == 0x11u && size == 2u) return;
    FN(FN_STATUS_SAVE, void (*)(const void *, uint32_t, uint32_t))(data, key, size);
}
void rt_control(const uint8_t *p) {
    if (p[0] != 0xa5 || p[1] != 0x3b) return;
    uint32_t n = p[3];
    if (p[2] || p[4] || n < 2u || n > 59u) return;
    uint32_t sum = 0;
    for (uint32_t i = 1u; i < 4u + n; i++) sum += p[i];
    if ((uint8_t)~sum != p[4u + n]) return;
    rt.host_tick = ticks();
#ifdef EP0_LAB
    if (p[5] == 0x0cu) { ep0_side(p); return; }
    uint8_t f[48];
#else
    uint8_t f[40];
#endif
    zero(f, sizeof(f)); f[0] = p[5];
#ifdef DUAL_HID
    if (dual_control(p, f)) return;
#endif
#ifdef EP0_BENCH
    if (f[0] == 0x0au) { ep0_control(p, f); return; }
    if (f[0] == 2u || f[0] == 3u) ep0_disable();
#endif
    if (f[0] == 0x30u && n == 3u) {
        uint8_t d = p[6];
        if (rt.takeover && (d == 1u || d == 0xffu) && rt.pass < 8u) rt.pass++;
        if (d == 1u) FN(FN_KEY_PUSH, void (*)(uint32_t, uint32_t))(2u, 0);
        else if (d == 0xffu) FN(FN_KEY_PUSH, void (*)(uint32_t, uint32_t))(1u, 0);
        f[1] = (d == 1u || d == 0xffu) ? 0u : 0xeeu;
        reply(f, 2u); return;
    }
    if (f[0] == 0x31u && n == 4u) {
        uint8_t kid = p[6], kstate = p[7];
        if (kid <= 9u && (kstate == 0u || kstate == 6u)) {
            FN(FN_KEY_PUSH, void (*)(uint32_t, uint32_t))(kid, kstate);
            f[1] = 0u;
        } else {
            f[1] = 0xeeu;
        }
        reply(f, 2u); return;
    }
    if (f[0] == 7u && n == 3u) {
        uint32_t on = p[6];
        if (on > 1u || !rt.armed) { f[1] = 0xeeu; f[2] = (uint8_t)rt.takeover; reply(f, 3u); return; }
        rt.takeover = on; if (!on) rt.pass = 0;
        f[1] = 0u; f[2] = (uint8_t)on; reply(f, 3u); return;
    }
    if (f[0] == 8u && n == 3u) {
        uint32_t arg = p[6];
        if (!rt.armed || (arg > 100u && arg != 0xffu)) {
            uint32_t eff = rt.bl_override ? rt.bl_percent : saved_backlight_pct();
            f[1] = 0xeeu; f[2] = (uint8_t)eff; f[3] = (uint8_t)rt.bl_override;
            reply(f, 4u); return;
        }
        if (arg == 0xffu) {
            restore_backlight();
            uint32_t pct = saved_backlight_pct();
            f[1] = 0u; f[2] = (uint8_t)pct; f[3] = 0u;
        } else {
            rt.bl_override = 1u;
            rt.bl_percent = arg;
            FN(FN_BACKLIGHT_SET, void (*)(uint32_t))(arg);
            f[1] = 0u; f[2] = (uint8_t)arg; f[3] = 1u;
        }
        reply(f, 4u); return;
    }
    if (f[0] == 6u && n == 3u) {
        uint32_t count = p[6];
        if (count < 1u || count > 8u) { f[1] = 0xeeu; reply(f, 2u); return; }
        if (count != page_count()) forget_cache();
        rt.pages = count; if (rt.page >= count) rt.page = count - 1u;
        f[1] = 0u; f[2] = (uint8_t)rt.page; f[3] = (uint8_t)count;
        put32(f + 4, slot_bytes()); reply(f, 8u); return;
    }
    if (n != 2u) { f[1] = 0xeeu; reply(f, 2u); return; }
    if (f[0] == 1u) {
        f[1] = 'N'; f[2] = 'S'; f[3] = 2u; put16(f + 4, PATCH_VERSION);
        put16(f + 6, CANVAS_W); put16(f + 8, CANVAS_H);
        put16(f + 10, CANVAS_W); put16(f + 12, CANVAS_H);
        f[14] = 3u; put32(f + 15, RX_CAP); f[19] = 1u;
        f[20] = 0xffu; /* bits 0..6 + bit 7 (v5 extended capabilities appended below) */
        put16(f + 21, HOST_TIMEOUT);
#ifdef DUAL_HID
        put32(f + 23, FLAGS2_ALL | 0x400u);
#elif defined(EP0_BULK)
        put32(f + 23, FLAGS2_ALL | 0x3c0u);
#elif defined(EP0_WIDE)
        put32(f + 23, FLAGS2_ALL | 0x1c0u);
#elif defined(EP0_LAB)
        put32(f + 23, FLAGS2_ALL | 0xc0u);
#elif defined(EP0_BENCH)
        put32(f + 23, FLAGS2_ALL | 0x40u);
#else
        put32(f + 23, FLAGS2_ALL);
#endif
        put32(f + 27, REGION_BYTES);
        put32(f + 31, CACHE_BYTES);
        f[35] = (uint8_t)RING;
        reply(f, 36u);
    } else if (f[0] == 2u || f[0] == 3u) {
        uint32_t visible = rt.active;
        f[1] = (uint8_t)(f[0] == 2u ? enter(1u) : leave());
        reply(f, 2u);
        if (visible != rt.active) visibility_event(2u);
    } else if (f[0] == 4u) {
        f[1] = (uint8_t)(rt.active ? rt.state + 1u : 0u);
        put32(f + 2, rt.ok); put32(f + 6, rt.errors);
        f[10] = (uint8_t)rt.last_error; put16(f + 11, rt.decode_ms);
        f[13] = (uint8_t)rt.active; f[14] = (uint8_t)rt.armed;
        f[15] = (uint8_t)rt.page; f[16] = (uint8_t)page_count();
        reply(f, 17u);
    } else if (f[0] == 5u) {
        copy(f + 1, (const void *)ADDR_KB_TELEMETRY, 26u);
        reply(f, 27u);
    } else if (f[0] == 9u) {
        uint32_t stock_pct = saved_backlight_pct();
        uint32_t eff_pct = rt.bl_override ? rt.bl_percent : stock_pct;
        f[1] = (uint8_t)(rt.active ? 1u : 0u);
        f[2] = (uint8_t)rt.bl_override;
        f[3] = (uint8_t)eff_pct;
        f[4] = (uint8_t)stock_pct;
        put32(f + 5, rt.overflow_count);
        put32(f + 9, rt.dma2d_ops);
        put32(f + 13, rt.flips);
        put32(f + 17, U32(REG_LCD_L0_ADDR));
        put32(f + 21, rt.front);
        f[25] = (uint8_t)(rt.ring_peak > 255u ? 255u : rt.ring_peak);
        f[26] = (uint8_t)(rt.tx_peak > 255u ? 255u : rt.tx_peak);
        reply(f, 27u);
    } else {
        f[1] = 0xeeu; reply(f, 2u);
    }
}

/* Run stock hardware JPEG decode from 4-byte-aligned src into dst. On failure or 10-tick timeout,
 * pulse JPEG->CR bit 3 (self-clearing core reset) so a stalled decoder never wedges the next frame.
 */
static uint32_t jpeg_decode(const uint8_t *src, uint32_t len, uint32_t dst, uint32_t cap) {
    if (((uintptr_t)src & 3u) != 0u) {
        copy(RX, src, len);
        src = RX;
    }
    BARRIER();
    U8(ADDR_JPEG_DONE) = 0;
    uint32_t result = FN(FN_JPEG_DECODE, uint32_t (*)(const void *, uint32_t, void *, uint32_t, uint32_t, uint32_t))
        (src, len, 0, dst, cap, 1u);
    if (!result || !U8(ADDR_JPEG_DONE)) {
        U32(REG_JPEG_CR) |= 8u;
        BARRIER();
        return 0;
    }
    return 1u;
}

static void record_descriptor(uint32_t w, uint32_t h, uint32_t fb) {
    rt.descriptor.header = 4u | (w << 10) | (h << 21);
    rt.descriptor.size = w * h * 2u;
    rt.descriptor.data = fb;
}

/* Fill the 4 black margin strips around a centered (ox, oy, w, h) rect on dst. */
static void fill_margins(uint32_t dst, uint32_t ox, uint32_t oy, uint32_t w, uint32_t h) {
    if (oy) dma2d_fill(dst, 0u, CANVAS_W, oy, CANVAS_W);
    if (oy + h < CANVAS_H)
        dma2d_fill(dst + (oy + h) * CANVAS_W * 2u, 0u, CANVAS_W, CANVAS_H - oy - h, CANVAS_W);
    if (ox)
        dma2d_fill(dst + oy * CANVAS_W * 2u, 0u, ox, h, CANVAS_W);
    if (ox + w < CANVAS_W)
        dma2d_fill(dst + (oy * CANVAS_W + ox + w) * 2u, 0u, CANVAS_W - ox - w, h, CANVAS_W);
}

static void display_region(void) {
    const uint8_t *buf = rx_buf();
    if (!jpeg_decode(buf + 14u, rt.jpeg_len, REGION_RGB, REGION_BYTES)) {
        rt.state = 0; rt_event(2u, ticks() - rt.frame_tick); return;
    }
    uint32_t dst = rt.front + (rt.ry * CANVAS_W + rt.rx) * 2u;
    dma2d_copy(dst, REGION_RGB, rt.rw, rt.rh, CANVAS_W, rt.rw);
    rt.state = 0; rt_event(1u, ticks() - rt.frame_tick);
}

static void display_batch(void) {
    const uint8_t *buf = rx_buf();
    uint32_t count = buf[2], pos = 4u;
    for (uint32_t i = 0; i < count; i++) {
        uint32_t x = be16(buf + pos), y = be16(buf + pos + 2u);
        uint32_t w = be16(buf + pos + 4u), h = be16(buf + pos + 6u);
        uint32_t len = be32(buf + pos + 8u);
        pos += 12u;
        rt.rx = x; rt.ry = y; rt.rw = w; rt.rh = h;
        if (!jpeg_decode(buf + pos, len, REGION_RGB, REGION_BYTES)) {
            rt.state = 0; rt_event(2u, ticks() - rt.frame_tick); return;
        }
        uint32_t dst = rt.front + (y * CANVAS_W + x) * 2u;
        dma2d_copy(dst, REGION_RGB, w, h, CANVAS_W, w);
        pos += (len + 3u) & ~3u;
    }
    rt.state = 0; rt_event(1u, ticks() - rt.frame_tick);
}

static void display_fill(void) {
    const uint8_t *buf = rx_buf();
    uint32_t count = be16(buf + 2u);
    for (uint32_t i = 0; i < count; i++) {
        const uint8_t *e = buf + 4u + i * 10u;
        uint32_t x = be16(e), y = be16(e + 2u), w = be16(e + 4u), h = be16(e + 6u);
        uint32_t color = be16(e + 8u);
        dma2d_fill(rt.front + (y * CANVAS_W + x) * 2u, color, w, h, CANVAS_W);
    }
    rt.state = 0; rt_event(1u, ticks() - rt.frame_tick);
}

static void display(void) {
    if (rt.state != 2u) return;
    rt.frame_tick = ticks();
    uint32_t status = rt_validate();
    if (status) { fail(status); return; }
    if (rt.region != 2u && rt.frame_tag && rt.frame_tag - 1u != rt.page) { fail(7u); return; }
    if (rt.region == 1u) { display_region(); return; }
    if (rt.region == 3u) { display_batch(); return; }
    if (rt.region == 4u) { display_fill(); return; }
    if (rt.region == 2u) {
        uint8_t *dst = slot(rt.cache_page);
        copy_aligned(dst, rx_buf() + 8u, rt.jpeg_len);
        rt.cache_len[rt.cache_page] = rt.jpeg_len;
        rt.cache_crc[rt.cache_page] = crc_update(0xffffffffu, dst, rt.jpeg_len) ^ 0xffffffffu;
        rt.state = 0; rt_event(1u, ticks() - rt.frame_tick); return;
    }
    const uint8_t *buf = rx_buf();
    uint32_t w = rt.width, h = rt.height;
    uint32_t ox = (CANVAS_W - w) / 2u, oy = (CANVAS_H - h) / 2u;
    uint32_t bytes = w * h * 2u;
    if (rt.type == 0x5bu) {
        /* RGB565 frame (<= RX_CAP - 9 <= REGION_BYTES): blit centered onto off-screen back buffer and flip. */
        const uint8_t *pix = buf + 9u;
        uint32_t src_addr = (uint32_t)(uintptr_t)pix;
        if ((src_addr & 3u) != 0u) {
            copy((void *)REGION_RGB, pix, bytes);
            src_addr = REGION_RGB;
        }
        fill_margins(rt.back, ox, oy, w, h);
        dma2d_copy(rt.back + (oy * CANVAS_W + ox) * 2u, src_addr, w, h, CANVAS_W, w);
        flip_fb();
        rt.canvas = (w == CANVAS_W && h == CANVAS_H) ? 1u : 0u;
        record_descriptor(w, h, rt.front);
        rt.state = 0; rt_event(1u, ticks() - rt.frame_tick); return;
    }
    /* Full-canvas 480x360 JPEG: hardware decode straight into off-screen back buffer and atomic VSYNC flip! */
    if (w == CANVAS_W && h == CANVAS_H) {
        if (!jpeg_decode(buf + 13u, rt.jpeg_len, rt.back, RGB_BYTES)) {
            rt.state = 0; rt_event(2u, ticks() - rt.frame_tick); return;
        }
        flip_fb();
        rt.canvas = 1u;
        record_descriptor(w, h, rt.front);
        rt.state = 0; rt_event(1u, ticks() - rt.frame_tick); return;
    }
    /* Smaller JPEG: decode to REGION_RGB if it fits, else packed into rt.back, then center via DMA2D. */
    if (bytes <= REGION_BYTES) {
        if (!jpeg_decode(buf + 13u, rt.jpeg_len, REGION_RGB, REGION_BYTES)) {
            rt.state = 0; rt_event(2u, ticks() - rt.frame_tick); return;
        }
        fill_margins(rt.back, ox, oy, w, h);
        dma2d_copy(rt.back + (oy * CANVAS_W + ox) * 2u, REGION_RGB, w, h, CANVAS_W, w);
        flip_fb();
    } else {
        if (!jpeg_decode(buf + 13u, rt.jpeg_len, rt.back, RGB_BYTES)) {
            rt.state = 0; rt_event(2u, ticks() - rt.frame_tick); return;
        }
        fill_margins(rt.front, ox, oy, w, h);
        dma2d_copy(rt.front + (oy * CANVAS_W + ox) * 2u, rt.back, w, h, CANVAS_W, w);
    }
    rt.canvas = 0;
    record_descriptor(w, h, rt.front);
    rt.state = 0; rt_event(1u, ticks() - rt.frame_tick);
}

static uint32_t has_valid_cache(uint32_t page) {
    uint32_t n = rt.cache_len[page];
    if (!n || n > slot_bytes()) return 0;
    const uint8_t *src = slot(page);
    if ((crc_update(0xffffffffu, src, n) ^ 0xffffffffu) != rt.cache_crc[page]) {
        rt.cache_len[page] = 0;
        return 0;
    }
    return 1u;
}

static uint32_t show_cached(void) {
    uint32_t n = rt.cache_len[rt.page];
    if (!n || n > slot_bytes() || !rt.active) return 0;
    const uint8_t *src = slot(rt.page);
    if ((crc_update(0xffffffffu, src, n) ^ 0xffffffffu) != rt.cache_crc[rt.page]) {
        rt.cache_len[rt.page] = 0;
        return 0;
    }
    if (rt.state) { rt.state = rt.total = rt.received = 0; rt_event(7u, 0); }
    rt.frame_tick = ticks();
    rt.width = CANVAS_W; rt.height = CANVAS_H;
    /* slot(rt.page) is 4-byte-aligned in SDRAM: decode straight into off-screen rt.back and VSYNC flip. */
    if (!jpeg_decode(src, n, rt.back, RGB_BYTES)) {
        rt.cache_len[rt.page] = 0;
        return 0;
    }
    flip_fb();
    rt.canvas = 1u;
    record_descriptor(CANVAS_W, CANVAS_H, rt.front);
    rt.decode_ms = ticks() - rt.frame_tick;
    return 1u;
}

/* Called once per stock 10 ms GUI timer callback, including when mode is off. */
void rt_gui(void *timer) {
    if (rt.magic != 0x3154534eu) return;
    if (timer) U32(timer) = rt.active ? TICK_ACTIVE : TICK_STOCK;
    if (!rt.boot_seen) { rt.boot_seen = 1u; rt.boot_tick = ticks(); }
    rt.gui_ticks++;
#ifdef DUAL_HID
    if (rt.dual.live && dual_expired()) dual_cancel();
#endif
    if (rt.overflow) {
#ifdef DUAL_HID
        dual_cancel();
#endif
        rt.tail = rt.head; rt.overflow = 0;
        if (rt.state == 1u) fail(4u);
    }
    uint32_t budget = 32u;
    while (budget-- && rt.tail != rt.head && rt.tx_head - rt.tx_tail < TX_RING - 2u) {
        uint8_t *p = rt.reports[rt.tail & (RING - 1u)];
        BARRIER();
        if (p[0] == 0xba && p[1] == 6u && p[2] == 0xaa && rt.state >= 2u) {
            if (rt.active && rt.state == 2u) display();
            if (rt.state >= 2u) break;
        }
        if (p[0] == 0xba) rt_receive(p);
        else if (p[1] == 0x3b) rt_control(p);
        BARRIER(); rt.tail++;
    }
    if (rt.armed && ticks() - rt.host_tick >= HOST_TIMEOUT) {
        uint32_t visible = rt.active;
        if (visible) leave();
        else {
            restore_backlight();
            rt.armed = 0; rt.takeover = rt.pass = 0;
            if (rt.state) fail(5u);
        }
        if (visible) visibility_event(3u);
    }
    if (rt.active && rt.state == 2u) display();
    if (rt.tx_head != rt.tx_tail) {
        FN(FN_USB_SEND, void (*)(const void *))(rt.tx[rt.tx_tail & (TX_RING - 1u)]);
        rt.tx_tail++;
    }
#ifdef RELEASE
#ifdef EP0_BENCH
    ep0_expire();
#endif
    if (!rt.confirmed && rt.gui_ticks >= 1000u && ticks() - rt.boot_tick >= 60000u
#ifdef DUAL_HID
#if PATCH_VERSION == 5
            && rt.dual.verified
#endif
            && !rt.dual.live
#endif
#ifdef EP0_BENCH
            && rt.ep0.verified && !rt.ep0.enabled
#endif
       ) {
        rt.confirmed = 1u;
        FN(FN_TRIAL_CONFIRM, uint32_t (*)(void))();
    }
#endif
    if (!rt.active) {
        stock_poll(timer);
        rt.restoring = 0;
    } else FN(FN_POLL_ACTIVE, void (*)(uint32_t))(0);
}

void rt_static(void *p) { if (!rt.active) stock_static(p); }
uint32_t rt_anim(uint32_t p) { return rt.active ? 0xffffffffu : stock_anim(p); }
uint32_t rt_resource(const void *p) { return rt.active ? 2u : stock_resource(p); }
void rt_page(uint32_t p) { if (!rt.active) stock_page(p); }
