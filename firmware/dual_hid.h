/* GUI owns admission, EP2 tail, CRC and display. The USB IRQ writes only
 * the disjoint prefix. Offset 3 aligns full JPEG and RGB565 directly. */
#define LAB_BLOCKS 32u
#include "hid_feature.h"
#define DUAL_IDLE_MS 3000u
#define DUAL_RX (RX + 3u)
#define DUAL_TXCR U32(0x40009400u)
#define DUAL_TXLEN U32(0x4000940cu)
#define DUAL_RXCR U32(0x40009500u)
#define DUAL_RXSR U32(0x4000961cu)
#define DUAL_SETUP0 U32(0x40009700u)
#define DUAL_SETUP1 U32(0x40009704u)

static void dual_cancel(void) {
    rt.dual.live = 0;
    BARRIER();
    /* An abandoned data stage can still produce a late OUT. Keep it away
     * from the stock callback until the next SETUP supersedes that stage. */
    if (rt.dual.pending) rt.dual.pending = LAB_BLOCKS + 1u;
}
static uint32_t dual_expired(void) {
    uint32_t last = rt.dual.last;
    return ticks() - last >= DUAL_IDLE_MS && last == rt.dual.last;
}
static void dual_stall(void) {
    if (rt.magic == 0x3154534eu) {
        rt.dual.pending = 0;
        if (rt.dual.live) rt.dual.bad = 1;
    }
    DUAL_TXCR |= 1u;
    DUAL_RXCR |= 1u;
}

void rt_ep0_setup(void) {
    uint32_t req = DUAL_SETUP0, tail = DUAL_SETUP1;
    if (req == 0x22000681u && (tail & 0xffffu) == 0u) ep0_lab_descriptor();
    if (rt.magic == 0x3154534eu) {
        if (rt.dual.pending && rt.dual.pending <= LAB_BLOCKS && rt.dual.live) rt.dual.bad = 1;
        rt.dual.pending = 0;
        if (req == 0x01000680u) dual_cancel();
    }
    if (req != 0x03000921u) {
        FN(FN_EP0_SETUP, void (*)(void))();
        return;
    }
    if (rt.magic != 0x3154534eu || tail != 0x08000000u || !rt.dual.live ||
        rt.dual.bad || dual_expired() || rt.dual.primary >= rt.dual.split) {
        dual_stall();
        return;
    }
    rt.dual.pending = LAB_BLOCKS;
    BARRIER();
    DUAL_RXCR = 4u;
    DUAL_RXCR = 8u;
}

void rt_ep0_out(void) {
    if (rt.magic != 0x3154534eu || !rt.dual.pending) {
        FN(FN_EP0_OUT, void (*)(void))();
        return;
    }
    uint32_t sr = DUAL_RXSR, left = rt.dual.pending;
    if (left > LAB_BLOCKS) {
        rt.dual.pending = 0;
        DUAL_TXCR |= 1u;
        DUAL_RXCR |= 1u;
        return;
    }
    if (!rt.dual.live || rt.dual.bad || (sr >> 22) != 64u ||
        (sr & 0x000f0001u) != 1u || dual_expired()) {
        dual_stall();
        return;
    }
    for (unsigned i = 0; i < 16u; ++i)
        rt.dual.words[i] = U32(0x40009000u + i * 4u);
    uint32_t skip = 0;
    if (left == LAB_BLOCKS) {
        if (rt.dual.words[0] != 0x31464844u || rt.dual.words[1] != rt.dual.cookie ||
            rt.dual.words[2] != rt.dual.index) {
            dual_stall();
            return;
        }
        skip = 12u;
    }
    uint32_t pos = rt.dual.primary, size = 64u - skip;
    if (pos > rt.dual.split) { dual_stall(); return; }
    if (size > rt.dual.split - pos) size = rt.dual.split - pos;
    const uint8_t *p = (const uint8_t *)rt.dual.words;
    for (unsigned i = skip + size; i < 64u; ++i) {
        if (p[i]) { dual_stall(); return; }
    }
    if (!rt.dual.hidden && rt.active) copy(DUAL_RX + pos, p + skip, size);
    rt.dual.primary = pos + size;
    rt.dual.last = ticks();
    rt.dual.pending = left - 1u;
    if (left > 1u) {
        BARRIER();
        DUAL_RXCR = 4u;
        DUAL_RXCR = 8u;
    } else {
        rt.dual.index++;
        BARRIER();
        DUAL_TXCR = 4u;
        DUAL_TXLEN = 0;
        DUAL_TXCR = 8u;
    }
}

static void dual_start(const uint8_t *p, uint8_t *f) {
    uint32_t cookie = le32(p + 10), total = le32(p + 14), tail = le32(p + 22);
    put32(f + 2, cookie);
    f[1] = 3u;
    if (!rt.active || !rt.armed) f[1] = 5u;
    else if (rt.state || rt.dual.live) f[1] = 4u;
    else if (p[3] == 24u && le32(p + 6) == 0x31444844u && cookie &&
             total >= 9u && total <= RX_CAP - 4u && tail && tail < total &&
             (p[26] == 0x5au || p[26] == 0x5bu) && p[27] <= CACHE_SLOTS) {
        rt.dual.cookie = cookie;
        rt.dual.total = total;
        rt.dual.split = total - tail;
        rt.dual.check = le32(p + 18);
        rt.dual.type = p[26];
        rt.dual.tag = p[27];
        rt.dual.bad = rt.dual.hidden = 0;
        rt.dual.side = rt.dual.side_index = 0;
        rt.dual.primary = rt.dual.index = 0;
        rt.dual.last = ticks();
        BARRIER();
        rt.dual.live = 1;
        f[1] = 0;
    }
    reply(f, 6u);
}

static void dual_side(const uint8_t *p) {
    if (!rt.dual.live || le32(p + 6) != rt.dual.cookie) return;
    uint32_t remain = rt.dual.total - rt.dual.split - rt.dual.side;
    uint32_t size = remain > 51u ? 51u : remain;
    if (!size || p[3] != size + 8u || dual_expired() ||
        (p[10] | ((uint32_t)p[11] << 8)) != rt.dual.side_index) {
        rt.dual.bad = 1;
        return;
    }
    if (!rt.dual.hidden && rt.active)
        copy(DUAL_RX + rt.dual.split + rt.dual.side, p + 12, size);
    rt.dual.side += size;
    rt.dual.side_index++;
    rt.dual.last = ticks();
}

static void dual_commit(uint32_t cookie) {
    if (!rt.dual.live || cookie != rt.dual.cookie) {
        if (cookie && !rt.dual.presenting) {
            rt.dual.presenting = cookie;
            rt_event(3u, 0);
        }
        return;
    }
    dual_cancel(); /* freeze the prefix before checking both lengths */
    rt.dual.presenting = cookie;
    if (rt.dual.hidden || !rt.active) { rt_event(5u, 0); return; }
    if (rt.dual.bad || rt.dual.pending || dual_expired() || rt.state ||
        rt.dual.index != (rt.dual.split + 2035u) / 2036u ||
        rt.dual.primary != rt.dual.split || rt.dual.side != rt.dual.total - rt.dual.split ||
        (crc_update(0xffffffffu, DUAL_RX, rt.dual.total) ^ 0xffffffffu) != rt.dual.check) {
        rt_event(3u, 0);
        return;
    }
    rt.type = rt.dual.type;
    rt.frame_tag = rt.dual.tag;
    rt.total = rt.received = rt.dual.total;
    rt.rx_off = 3u;
    if (rt.type == 0x5au && DUAL_RX[0] == 'U' && DUAL_RX[1] != 'B') {
        /* UR needs two bytes of alignment, UM and UC need none. Forward
         * byte copy is safe because the destination precedes the source. */
        rt.rx_off = DUAL_RX[1] == 'R' ? 2u : 0u;
        copy(rx_buf(), DUAL_RX, rt.total);
    }
    rt.discard = 0;
    rt.state = 2u;
}

static int dual_control(const uint8_t *p, uint8_t *f) {
    uint32_t sub = p[5];
    if (sub == 0x0eu) dual_start(p, f);
    else if (sub == 0x0fu) dual_side(p);
    else if (sub == 0x11u && p[3] == 6u) dual_commit(le32(p + 6));
    else if (sub == 0x12u && p[3] == 6u) {
        uint32_t cookie = le32(p + 6);
        if (rt.dual.live && rt.dual.cookie != cookie) f[1] = 4u;
        else dual_cancel();
        put32(f + 2, cookie);
        reply(f, 6u);
    } else return 0;
    return 1;
}
