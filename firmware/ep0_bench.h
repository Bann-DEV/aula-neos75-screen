/* Optional, receive-only HID benchmark. Included by runtime.c only in the
 * experimental builds. Never route control-pipe data to stock upload or rt.head.
 * The original IRQ already checked SUCC and acknowledged the interrupt. */
#define EP0_TXCR    U32(0x40009400u)
#define EP0_TXLEN   U32(0x4000940cu)
#define EP0_RXCR    U32(0x40009500u)
#define EP0_RXSR    U32(0x4000961cu)
#define EP0_SETUP0  U32(0x40009700u)
#define EP0_SETUP1  U32(0x40009704u)
#define EP0_IDLE_MS 3000u
#define EP0_MAGIC   0x31423045u /* E0B1 */

#ifdef EP0_BULK
#include "usb_ms_os.h"
static void bulk_arm(void);
static void bulk_disarm(void);
#define LAB_BULK 8u
#endif

static void ep0_disable(void) {
    rt.ep0.enabled = 0;
    BARRIER();
    rt.ep0.pending = 0;
#ifdef EP0_BULK
    if (rt.ep0.mode == LAB_BULK) bulk_disarm();
#endif
}

#ifdef EP0_LAB
#ifdef EP0_WIDE
#define LAB_BLOCKS 32u
#else
#define LAB_BLOCKS 16u
#endif
#include "hid_feature.h"

enum { LAB_NORMAL = 1, LAB_EARLY, LAB_FEATURE, LAB_DUAL, LAB_EP2, LAB_FEATURE_LATE, LAB_FEATURE_DUAL };
#ifdef EP0_WIDE
#ifdef EP0_BULK
#define LAB_MAX_MODE LAB_BULK
#else
#define LAB_MAX_MODE LAB_FEATURE_DUAL
#endif
static int ep0_feature(uint32_t mode) { return mode == LAB_FEATURE || mode == LAB_FEATURE_LATE || mode == LAB_FEATURE_DUAL; }
static int ep0_has_side(void) { return rt.ep0.mode == LAB_DUAL || rt.ep0.mode == LAB_EP2 || rt.ep0.mode == LAB_FEATURE_DUAL; }
#else
#define LAB_MAX_MODE LAB_FEATURE_LATE
static int ep0_feature(uint32_t mode) { return mode == LAB_FEATURE || mode == LAB_FEATURE_LATE; }
static int ep0_has_side(void) { return rt.ep0.mode == LAB_DUAL || rt.ep0.mode == LAB_EP2; }
#endif

/* Interrupt OUT is delivered by the existing HID task via the GUI queue
 * in lab, and directly by the producer for wide. STOP follows in FIFO order.
 * Keep separate sequence numbers and CRCs, even when EP0 finishes first. */
static void ep0_side(const uint8_t *p) {
#ifdef EP0_WIDE
    if (rt.magic != 0x3154534eu || !rt.ep0.enabled) return;
    BARRIER();
    uint32_t last = rt.ep0.last;
    uint32_t sum = 0;
    for (unsigned i = 1; i < 64u; i++) sum += p[i];
    if (p[2] || p[4] || (uint8_t)sum != 0xffu) { rt.ep0.side_bad++; ep0_disable(); return; }
#endif
    if (!ep0_has_side() || !rt.ep0.enabled) return;
    if (p[3] != 59u || le32(p + 6) != EP0_MAGIC || le32(p + 10) != rt.ep0.cookie ||
        le32(p + 14) != rt.ep0.side_seen || rt.ep0.side_seen >= rt.ep0.limit ||
#ifdef EP0_WIDE
        ticks() - last >= EP0_IDLE_MS) {
#else
        ticks() - rt.ep0.last >= EP0_IDLE_MS) {
#endif
        rt.ep0.side_bad++;
        ep0_disable();
        return;
    }
    if (rt.ep0.mode == LAB_EP2) {
        uint32_t now = ticks();
        if (!rt.ep0.side_seen) rt.ep0.first = now;
        rt.ep0.last = now;
    }
    rt.ep0.side_crc = crc_update(rt.ep0.side_crc, p, 64u);
    rt.ep0.side_seen++;
    if (rt.ep0.mode == LAB_EP2 && rt.ep0.side_seen == rt.ep0.limit) ep0_disable();
}
#endif

static void ep0_expire(void) {
    uint32_t last = rt.ep0.last;
    if (rt.ep0.enabled && ticks() - last >= EP0_IDLE_MS && last == rt.ep0.last)
        ep0_disable();
}

#ifdef EP0_BULK
/* Consume a single FIFO copy, never a host-specified size or address. */
static void bulk_receive(const uint8_t *p, uint32_t n) {
    if (rt.magic != 0x3154534eu || !rt.ep0.enabled || rt.ep0.mode != LAB_BULK) return;
    uint32_t now = ticks(), seq = rt.ep0.seen;
    if (n != 64u || le32(p) != 0x3b003ba5u || p[4] || p[5] != 0x0du ||
        le32(p + 6) != EP0_MAGIC || le32(p + 10) != rt.ep0.cookie || le32(p + 14) != seq ||
        seq >= rt.ep0.limit || now - rt.ep0.last >= EP0_IDLE_MS) {
        rt.ep0.bad++;
        ep0_disable();
        return;
    }
    if (!seq) rt.ep0.first = now;
    rt.ep0.last = now;
    rt.ep0.crc = crc_update(rt.ep0.crc, p, 64u);
    rt.ep0.seen = seq + 1u;
    if (seq + 1u == rt.ep0.limit) ep0_disable();
}
#endif

/* EP2 commands run on the GUI task. Publish an initialized session last.
 * Closing it first freezes the counters before taking a snapshot. */
static void ep0_control(const uint8_t *p, uint8_t *f) {
    uint32_t op = p[10], cookie = le32(p + 11), limit = le32(p + 15);
    f[1] = 0xeeu;
    if (le32(p + 6) != EP0_MAGIC || !cookie || !limit || limit > 60000u) {
        reply(f, 2); return;
    }
    ep0_expire();
#ifdef EP0_LAB
    int start = op >= LAB_NORMAL && op <= LAB_MAX_MODE && (!ep0_feature(op) || !(limit & (LAB_BLOCKS - 1u)));
#else
    int start = op == 1u;
#endif
    if (start && p[3] == 15u && !rt.ep0.enabled && !rt.armed && !rt.active && !rt.state) {
#ifdef EP0_LAB
        rt.ep0.mode = op;
        rt.ep0.side_crc = 0xffffffffu;
        rt.ep0.side_seen = rt.ep0.side_bad = 0;
#endif
        rt.ep0.pending = 0;
        rt.ep0.cookie = cookie;
        rt.ep0.limit = limit;
        rt.ep0.seen = rt.ep0.bad = rt.ep0.first = 0;
        rt.ep0.crc = 0xffffffffu;
        rt.ep0.last = ticks();
        BARRIER();
        rt.ep0.enabled = 1;
#ifdef EP0_BULK
        if (op == LAB_BULK) bulk_arm();
#endif
    } else if (op == 0u && p[3] == 19u && cookie == rt.ep0.cookie && limit == rt.ep0.limit) {
        ep0_disable();
        if (limit >= 64u && rt.ep0.seen == limit && !rt.ep0.bad &&
#ifdef EP0_BULK
                rt.ep0.mode == LAB_BULK &&
#endif
#ifdef EP0_LAB
                !ep0_has_side() &&
#endif
                (rt.ep0.crc ^ 0xffffffffu) == le32(p + 19))
            rt.ep0.verified = 1;
    } else {
        reply(f, 2); return;
    }
    f[1] = 0;
    f[2] = (uint8_t)op;
    put32(f + 3, EP0_MAGIC);
    put32(f + 7, cookie);
    put32(f + 11, limit);
    put32(f + 15, rt.ep0.seen);
    put32(f + 19, rt.ep0.bad);
    put32(f + 23, rt.ep0.crc ^ 0xffffffffu);
    put32(f + 27, rt.ep0.first);
    put32(f + 31, rt.ep0.seen ? rt.ep0.last : 0);
#ifdef EP0_LAB
    if (ep0_has_side()) {
        if (rt.ep0.mode == LAB_EP2 && rt.ep0.side_seen) put32(f + 31, rt.ep0.last);
        put32(f + 35, rt.ep0.side_seen);
        put32(f + 39, rt.ep0.side_bad);
        put32(f + 43, rt.ep0.side_crc ^ 0xffffffffu);
        reply(f, 47);
        return;
    }
#endif
    reply(f, 35);
}

/* Every SETUP supersedes the previous data stage, including enumeration
 * after a reset. Leave all standard, vendor and other class requests alone. */
void rt_ep0_setup(void) {
#ifdef EP0_BULK
    if (ms_os_setup(EP0_SETUP0, EP0_SETUP1)) {
        if (rt.magic == 0x3154534eu) rt.ep0.pending = 0;
        return;
    }
#endif
#ifdef EP0_LAB
    if (EP0_SETUP0 == 0x22000681u && (EP0_SETUP1 & 0xffffu) == 0u) ep0_lab_descriptor();
    /* The original class handler would signal success without receiving
     * the new Feature. Only a live, bounded lab session can accept it. */
    if (EP0_SETUP0 == 0x03000921u) {
        if (rt.magic == 0x3154534eu && rt.ep0.enabled) {
            ep0_expire();
            if (rt.ep0.enabled && ep0_feature(rt.ep0.mode) && EP0_SETUP1 == (LAB_BLOCKS << 22) &&
                    rt.ep0.seen + LAB_BLOCKS <= rt.ep0.limit) {
                rt.ep0.pending = LAB_BLOCKS;
                rt.ep0.partial_crc = rt.ep0.crc;
                BARRIER();
                EP0_RXCR = 4u;
                EP0_RXCR = 8u;
                return;
            }
            ep0_disable();
        }
        EP0_TXCR |= 1u;
        EP0_RXCR |= 1u;
        return;
    }
#endif
    if (rt.magic == 0x3154534eu && rt.ep0.enabled) {
        rt.ep0.pending = 0;
        ep0_expire();
        uint32_t request = EP0_SETUP0;
        if (rt.ep0.enabled && request == 0x02000921u && EP0_SETUP1 == 0x00400000u
#ifdef EP0_BULK
                && rt.ep0.mode != LAB_BULK
#endif
#ifdef EP0_LAB
                && !ep0_feature(rt.ep0.mode) && rt.ep0.mode != LAB_EP2 && rt.ep0.seen < rt.ep0.limit
#endif
           ) {
            rt.ep0.pending = 1;
            BARRIER();
            EP0_RXCR = 4u;
            EP0_RXCR = 8u;
            return;
        }
        if (request == 0x01000680u) ep0_disable(); /* GET_DESCRIPTOR(Device) */
    }
    FN(FN_EP0_SETUP, void (*)(void))();
}

void rt_ep0_out(void) {
    if (rt.magic != 0x3154534eu || !rt.ep0.enabled || !rt.ep0.pending) {
        FN(FN_EP0_OUT, void (*)(void))();
        return;
    }
#ifdef EP0_LAB
    uint32_t left = rt.ep0.pending;
    uint32_t mode = rt.ep0.mode;
#endif
    rt.ep0.pending = 0;
    uint32_t sr = EP0_RXSR;
    uint32_t now = ticks();
    if ((sr >> 22) != 64u || (sr & 0x000f0001u) != 1u || now - rt.ep0.last >= EP0_IDLE_MS)
        goto invalid;

    /* The shared USB RX FIFO is word-addressed. Drain it once, in order. */
    for (uint32_t i = 0; i < 16u; i++) rt.ep0.words[i] = U32(0x40009000u + i * 4u);
    const uint8_t *p = (const uint8_t *)rt.ep0.words;
    uint32_t seq = rt.ep0.seen;
#ifdef EP0_LAB
    if (ep0_feature(mode)) seq += LAB_BLOCKS - left;
#endif
    if (rt.ep0.words[0] != 0x3b003ba5u || p[4] || p[5] != 0x0bu ||
        le32(p + 6) != EP0_MAGIC || le32(p + 10) != rt.ep0.cookie ||
        le32(p + 14) != seq || seq >= rt.ep0.limit)
        goto invalid;
    if (!seq) rt.ep0.first = now;
    rt.ep0.last = now;
#ifdef EP0_LAB
    if (left > 1u) {
        /* The FIFO is already copied. The same IRQ cannot preempt itself.
         * Only commit the accumulated CRC and count at the report boundary. */
        rt.ep0.pending = left - 1u;
        if (mode == LAB_FEATURE
#ifdef EP0_WIDE
                || mode == LAB_FEATURE_DUAL
#endif
           ) {
            BARRIER();
            EP0_RXCR = 4u;
            EP0_RXCR = 8u;
        }
        rt.ep0.partial_crc = crc_update(rt.ep0.partial_crc, p, 64u);
        if (mode == LAB_FEATURE_LATE) {
            BARRIER();
            EP0_RXCR = 4u;
            EP0_RXCR = 8u;
        }
        return;
    }
    if (mode == LAB_EARLY && seq + 1u < rt.ep0.limit) {
        /* Overlap intermediate status IN with the CRC of the private copy.
         * Keep the final acknowledgment after the count/CRC commit. */
        BARRIER();
        EP0_TXCR = 4u;
        EP0_TXLEN = 0;
        EP0_TXCR = 8u;
        rt.ep0.crc = crc_update(rt.ep0.crc, p, 64u);
        rt.ep0.seen = seq + 1u;
        return;
    }
    rt.ep0.crc = crc_update(ep0_feature(mode) ? rt.ep0.partial_crc : rt.ep0.crc, p, 64u);
    rt.ep0.seen = seq + 1u;
    if (seq + 1u == rt.ep0.limit && mode != LAB_DUAL
#ifdef EP0_WIDE
            && mode != LAB_FEATURE_DUAL
#endif
       ) rt.ep0.enabled = 0;
#else
    rt.ep0.crc = crc_update(rt.ep0.crc, p, 64u);
    rt.ep0.seen = seq + 1u;
    if (seq + 1u == rt.ep0.limit) rt.ep0.enabled = 0;
#endif
    BARRIER();
    /* Status IN after accounting. Do not call stock TX, which unmasks IRQs. */
    EP0_TXCR = 4u;
    EP0_TXLEN = 0;
    EP0_TXCR = 8u;
    return;
invalid:
    rt.ep0.bad++;
    ep0_disable();
    EP0_TXCR |= 1u;  /* STALL the failed control write, as the stock class handler does */
    EP0_RXCR |= 1u;
}
