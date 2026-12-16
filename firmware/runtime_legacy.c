/* Historical GPL runtimes from this repository: v1.8.1 (V3l) and v1.10.1 (V4).
 * Only the differing lines are conditional. The complete patched App must
 * match the pinned historical release hash before it may be written. */
#if PATCH_VERSION != 3 && PATCH_VERSION != 4
#error Unsupported historical runtime
#endif
/* Freestanding Thumb-2 runtime. All protocol and display work runs in GUI context. */
#include <stdint.h>
#include <stddef.h>
#include "target_addrs.h"

#define RX_CAP 0x2a304u
#define RX ((uint8_t *)ADDR_RX)
#define CANVAS_W 480u
#define CANVAS_H 360u
#define RGB_BASE ADDR_RGB_BASE
#define RGB_BYTES (CANVAS_W * CANVAS_H * 2u)
/* The borrowed pool (capacity 0x7e900) behind the full canvas: region frames decode at its start, the
 * rest caches one JPEG per host page (shown at once when the knob turns to that page).
 */
#define REGION_RGB (RGB_BASE + RGB_BYTES)
#define REGION_BYTES 81920u
#define CACHE_BASE (REGION_RGB + REGION_BYTES)
#define CACHE_BYTES (0x7e900u - RGB_BYTES - REGION_BYTES)
#define CACHE_SLOTS 8u
#define TICK_ACTIVE 5u     /* GUI timer period while the slot is shown (stock: 10 ms) */
#define TICK_STOCK 10u
#define RING 32u
#define TX_RING 32u
#define HOST_TIMEOUT 10000u
#define FN(a, t) ((t)((a) | 1u))
#define U8(a) (*(volatile uint8_t *)(a))
#define U32(a) (*(volatile uint32_t *)(a))
#define BARRIER() __asm volatile("dmb" ::: "memory")
#if PATCH_VERSION == 4
#define REG_JPEG_CR 0x4000b004u /* SWM341 JPEG->CR; bit 3 (8) is self-clearing core reset */
#endif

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
    uint32_t canvas;        /* a full 480x360 frame is shown: region frames may update it */
    uint32_t region, rx, ry, rw, rh;   /* region: 0 full frame, 1 region frame, 2 cache upload */
    uint32_t cache_len[CACHE_SLOTS], cache_crc[CACHE_SLOTS], cache_page;
    uint32_t frame_tag;     /* start byte 8: 0 untagged, else 1 + the host page the frame shows */
    uint32_t takeover;      /* sub 07: knob turns only reported (21), never move a page */
    uint32_t pass;          /* steps the host asked for (sub 30) still to run as plain turns */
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

static void zero(void *p, uint32_t n) {
    uint8_t *d = p;
    while (n--) *d++ = 0;
}
#if PATCH_VERSION == 4
typedef uint32_t __attribute__((may_alias)) u32a;
#endif
static void copy(void *dst, const void *src, uint32_t n) {
    uint8_t *d = dst; const uint8_t *s = src;
    while (n--) *d++ = *s++;
#if PATCH_VERSION == 4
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
#endif
}
static uint32_t be16(const uint8_t *p) { return (uint32_t)p[0] * 256 + p[1]; }
static uint32_t be32(const uint8_t *p) { return (be16(p) << 16) | be16(p+2); }
static uint32_t le32(const uint8_t *p) {
    return p[0] | ((uint32_t)p[1]<<8) | ((uint32_t)p[2]<<16) | ((uint32_t)p[3]<<24);
}
static void put16(uint8_t *p, uint32_t x) { p[0]=x; p[1]=x>>8; }
static void put32(uint8_t *p, uint32_t x) { put16(p,x); put16(p+2,x>>16); }
static uint32_t ticks(void) { return U32(ADDR_TICKS); }

/* Replace the stock confirmation init entry with explicit runtime initialization. */
uint32_t rt_init(void) {
    zero(&rt, sizeof(rt));
    rt.magic = 0x3154534e;
    return 0;
}

/* Carve known external RAM from the stock GUI heap, preserving its upper bound. */
uint32_t rt_heap(uint32_t base, uint32_t size) {
    return FN(FN_HEAP_INIT,uint32_t (*)(uint32_t,uint32_t))(base+0x1200,size-0x1200);
}

static void enqueue(const uint8_t *p, uint32_t n) {
    uint32_t h = rt.head;
    if (n != 64 || h - rt.tail >= RING) { rt.overflow = 1; return; }
    copy(rt.reports[h & (RING-1)], p, 64);
    BARRIER(); rt.head = h+1;
}

/* HID producer: bounded report copy and flags only, with no stock upload calls. */
void rt_ba(const uint8_t *p, uint32_t n, uint32_t source) {
    if (rt.magic != 0x3154534e) return;
    if (source!=0xc) { if (!rt.active) stock_ba(p,n,source); return; }
    if (n >= 8 && p[0] == 0xba && p[1] == 6 && p[2] == 0xaa) {
        if (p[3] == 0x5a || p[3] == 0x5b) rt.route = 1;
        else if (!rt.active) rt.route = 0;
    }
    if (rt.route) rt.host_tick=ticks();
    if (rt.route || rt.active) enqueue(p,n);
    else stock_ba(p,n,source);
}
uint32_t rt_usb(uint32_t context, const uint8_t *p, uint32_t n) {
    if (p && n >= 2 && p[0] == 0xa5 && p[1] == 0x3b) {
        rt.host_tick=ticks();
        enqueue(p,n); return 0;
    }
    return stock_usb(context,p,n);
}
#if PATCH_VERSION == 4
#ifdef FN_A5_ROUTE
/* Nov 11 2026+ vtask_hid fast-paths 0xA5 reports directly to FN_A5_ROUTE (skipping
 * usb_parse). Intercept A5 3B on that BL in the same HID producer task.
 */
uint32_t rt_usb_a5(uint32_t a0, uint32_t a1, uint32_t a2, const uint8_t *p, uint32_t n, uint32_t a5, uint32_t a6) {
    if (p && n >= 2 && p[0] == 0xa5 && p[1] == 0x3b) {
        rt.host_tick=ticks();
        enqueue(p,n); return 0;
    }
    return FN(FN_A5_ROUTE,uint32_t (*)(uint32_t,uint32_t,uint32_t,const uint8_t *,uint32_t,uint32_t,uint32_t))(a0,a1,a2,p,n,a5,a6);
}
#endif
#endif

static uint8_t *new_tx(void) {
    if (rt.tx_head - rt.tx_tail >= TX_RING) return 0;
    uint8_t *p = rt.tx[rt.tx_head & (TX_RING-1)];
    zero(p,64); return p;
}
static void commit_tx(void) { rt.tx_head++; }
static void checksum(uint8_t *p, uint32_t end) {
    uint32_t s=0;
    for (uint32_t i=1; i<end; i++) s+=p[i];
    p[end]=(uint8_t)~s;
}
static void reply(const uint8_t *fields, uint32_t n) {
    uint8_t *p=new_tx();
    if (!p || n>57) return;
    p[0]=0xa5; p[1]=0x3b; p[3]=n+1;
    copy(p+5,fields,n); checksum(p,5+n); commit_tx();
}
static void visibility_event(uint32_t reason) {
    uint8_t f[3]={0x20,rt.active,reason}; reply(f,3);
}
static uint32_t page_count(void) { return rt.pages ? rt.pages : 1; }
static void page_event(void) {
    uint8_t f[3]={0x22,rt.page,page_count()}; reply(f,3);
}
static uint32_t slot_bytes(void) { return (CACHE_BYTES/page_count()) & ~3u; }
static uint8_t *slot(uint32_t page) { return (uint8_t *)(CACHE_BASE+page*slot_bytes()); }
static void forget_cache(void) { for (uint32_t i=0;i<CACHE_SLOTS;i++) rt.cache_len[i]=0; }
static void ack(uint32_t first) {
    uint8_t *p=new_tx(); if (!p) return;
    p[0]=0xba; p[1]=7; p[2]=0xa5; p[3]=rt.type;
    p[5]=2; p[6]=0xfe; p[7]=first;
    uint32_t s=p[3]+p[4]+p[5]+p[6]+p[7]; p[8]=(uint8_t)~s;
    commit_tx();
}
void rt_event(uint32_t status, uint32_t ms) {
    uint8_t f[6];
    rt.seq=(rt.seq+1)&65535;
    if (status==1) rt.ok++; else rt.errors++;
    rt.last_error = status==1 ? 0 : status; rt.decode_ms=ms>65535?65535:ms;
    f[0]=0x10; f[1]=status; put16(f+2,rt.seq); put16(f+4,rt.decode_ms);
    reply(f,6);
}
static void fail(uint32_t status) {
    rt.state=0; rt.total=rt.received=0; rt_event(status,0);
}

#if PATCH_VERSION == 4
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
#else
/* Reflected zlib CRC-32, maintained per full 4096-byte block. */
#endif
static uint32_t crc_update(uint32_t crc, const uint8_t *p, uint32_t n) {
#if PATCH_VERSION == 4
    while (n--) crc = (crc >> 8) ^ crc_table[(crc ^ *p++) & 0xffu];
#else
    while (n--) {
        crc^=*p++;
        for (uint32_t j=0;j<8;j++) crc=(crc>>1) ^ (0xedb88320u & (0u-(crc&1u)));
    }
#endif
    return crc;
}
void rt_receive(const uint8_t *p) {
    uint32_t n=p[1];
    if (p[0]!=0xba) return;
    if (n==6 && p[2]==0xaa && (p[3]==0x5a || p[3]==0x5b || p[3]==0xb0 || p[3]==0xfc)) {
        if (p[3]!=0x5a && p[3]!=0x5b) { rt_event(4,0); return; }
        if (!rt.active && !rt.armed) { rt_event(5,0); return; }
        /* Busy only while a complete frame is waiting for or in decode. A new start
         * while still receiving means the host abandoned that stream (it gave up
         * waiting); replace it without an event, so every frame-done the host sees
         * after its start belongs to that start. Hardware 2026-11-07.
         */
        if (rt.state>=2) { rt_event(4,0); return; }
        if (rt.state) rt.errors++;
        uint32_t total=be32(p+4);
        if (total<9 || total>RX_CAP) { rt_event(3,0); return; }
        rt.discard=!rt.active;
        rt.frame_tag=p[8];
        rt.type=p[3]; rt.total=total; rt.received=rt.block=0;
        rt.crc=0xffffffff; rt.state=1; ack(1); return;
    }
    if (rt.state!=1) return;
    if (!n || n>62) { fail(3); return; }
    uint32_t remain=rt.total-rt.received, room=4096-rt.block;
    if (n>room || n>remain) { fail(3); return; }
    uint32_t crc=crc_update(rt.crc,p+2,n);
    if (n==room) {
        /* Stock n counts data only; the CRC follows outside the length field. */
        if (n>58) { fail(3); return; }
        if ((crc^0xffffffff)!=le32(p+2+n)) { fail(3); return; }
    }
    /* Hidden streams retain stock ACK flow without borrowing any pixel/input RAM. */
    if (!rt.discard) copy(RX+rt.received,p+2,n);
    rt.crc=crc;
    rt.received+=n; rt.block+=n;
    if (rt.block==4096) { rt.block=0; rt.crc=0xffffffff; ack(0); }
    if (rt.received==rt.total) {
        if (rt.discard) { rt.state=0; rt_event(5,0); }
        else rt.state=2;
    }
}

/* Strict bounded baseline grammar protects the vendor's less defensive parser. */
uint32_t rt_jpeg(const uint8_t *p, uint32_t n, uint32_t w, uint32_t h) {
    if (n<4 || p[0]!=255 || p[1]!=0xd8 || p[n-2]!=255 || p[n-1]!=0xd9) return 0;
    uint32_t pos=2, sof=0, qt=0, dc=0, ac=0, dri=0;
    while (pos+4<=n) {
        if (p[pos++]!=255) return 0;
        uint32_t marker=p[pos++];
        uint32_t len=be16(p+pos);
        if (len<2 || len>n-pos) return 0;
        const uint8_t *q=p+pos+2; uint32_t size=len-2;
        if (marker==0xc0) {
            if (sof || size!=15 || q[0]!=8 || be16(q+1)!=h || be16(q+3)!=w || q[5]!=3
                || q[6]!=1 || (q[7]!=0x11 && q[7]!=0x21 && q[7]!=0x22) || q[8]!=0
                || q[9]!=2 || q[10]!=0x11 || q[11]!=1
                || q[12]!=3 || q[13]!=0x11 || q[14]!=1) return 0;
            sof=1;
        } else if (marker==0xdb) {
            uint32_t k=0;
            while (k<size) {
                if (size-k<65 || q[k]>1) return 0;
                qt|=1u<<q[k++];
                for (uint32_t j=0;j<64;j++) if (!q[k++]) return 0;
            }
        } else if (marker==0xc4) {
            uint32_t k=0;
            while (k<size) {
                if (size-k<17) return 0;
                uint32_t id=q[k++], count=0, slots=1;
                if (id!=0 && id!=1 && id!=0x10 && id!=0x11) return 0;
                for (uint32_t j=0;j<16;j++) {
                    slots*=2;
                    if (q[k+j]>=slots) return 0;
                    slots-=q[k+j]; count+=q[k+j];
                }
                k+=16;
#if PATCH_VERSION == 4
                /* Stock JPEG_Decode (0x9450) fills unused DC code slots from index 11 down to 2,
                 * skipping index 1: a 1-symbol DC table leaves code[1]=0 colliding with code[0].
                 */
                if (!count || (!(id&16u) && count<2u) || count>256 || count>size-k) return 0;
#else
                if (!count || count>256 || count>size-k) return 0;
#endif
                uint32_t seen[8]; zero(seen,sizeof(seen));
                for (uint32_t j=0;j<count;j++) {
                    uint32_t v=q[k+j];
                    if (!(id&16) ? v>11 : ((v&15)>10 || (!(v&15) && v!=0 && v!=0xf0))) return 0;
                    if (seen[v>>5] & (1u<<(v&31))) return 0;
                    seen[v>>5]|=1u<<(v&31);
                }
                k+=count;
                if (id&16) ac|=1u<<(id&1); else dc|=1u<<id;
            }
        } else if (marker==0xdd) {
            if (size!=2 || !be16(q)) return 0;
            dri=1;
        } else if (marker==0xda) {
            if (!sof || qt!=3 || dc!=3 || ac!=3 || size!=10 || q[0]!=3
                || q[1]!=1 || q[2]!=0 || q[3]!=2 || q[4]!=0x11 || q[5]!=3
                || q[6]!=0x11 || q[7]!=0 || q[8]!=63 || q[9]!=0) return 0;
            pos+=len;
            if (pos>=n-2) return 0;
            while (pos<n-2) {
                if (p[pos++]==255) {
                    if (pos>=n-2) return 0;
                    uint32_t v=p[pos++];
                    if (v && (!dri || v<0xd0 || v>0xd7)) return 0;
                }
            }
            return pos==n-2;
        } else if (marker==0xe0) {
            if (size<14 || q[0]!='J' || q[1]!='F' || q[2]!='I' || q[3]!='F' || q[4]
                || size!=14u+3u*q[12]*q[13]) return 0;
        } else if (marker!=0xfe) return 0;
        pos+=len;
    }
    return 0;
}

/* 'U','R', w, h, x, y (u16 BE), jpeg_len (u32 BE), JPEG: replaces a w x h rectangle of the shown
 * full frame. w and h are multiples of 16 (whole JPEG MCUs, no decoder padding), x and y even.
 */
static uint32_t validate_region(void) {
    if (rt.total<19) return 3;
    uint32_t w=be16(RX+2), h=be16(RX+4), x=be16(RX+6), y=be16(RX+8), n=be32(RX+10);
    if (!w || !h || (w&15) || (h&15) || (x&1) || (y&1) || x+w>CANVAS_W || y+h>CANVAS_H
        || w*h*2>REGION_BYTES || n!=rt.total-14) return 3;
    if (!rt.canvas) return 6;
    rt.region=1; rt.rx=x; rt.ry=y; rt.rw=w; rt.rh=h; rt.jpeg_len=n;
    return rt_jpeg(RX+14,n,w,h) ? 0 : 2;
}
/* 'U','C', page, 0, jpeg_len (u32 BE), JPEG of the whole 480x360 canvas: stored, not shown. */
static uint32_t validate_cache(void) {
    if (rt.total<17) return 3;
    uint32_t page=RX[2], n=be32(RX+4);
    if (RX[3] || page>=page_count() || n!=rt.total-8 || n>slot_bytes()) return 3;
    rt.region=2; rt.cache_page=page; rt.jpeg_len=n;
    return rt_jpeg(RX+8,n,CANVAS_W,CANVAS_H) ? 0 : 2;
}
uint32_t rt_validate(void) {
    rt.region=0;
    if (rt.total<9 || rt.total>RX_CAP || rt.received!=rt.total) return 3;
    if (rt.type==0x5a && RX[0]==0x55 && RX[1]==0x52) return validate_region();
    if (rt.type==0x5a && RX[0]==0x55 && RX[1]==0x43) return validate_cache();
    uint32_t w=be16(RX+2), h=be16(RX+4);
    if (!w || !h || w>CANVAS_W || h>CANVAS_H || ((w|h)&1) || RX[6] || RX[7]!=1 || RX[8]) return 3;
    rt.width=w; rt.height=h;
    if (rt.type==0x5b) return RX[0]==0x57 && RX[1]==0x51 && rt.total==9+w*h*2 ? 0 : 3;
    if (rt.type!=0x5a || RX[0]!=0x55 || RX[1]!=0x42 || rt.total<17) return 3;
    uint32_t n=be32(RX+9);
    if (n!=rt.total-13) return 3;
    rt.jpeg_len=n;
    return rt_jpeg(RX+13,n,w,h) ? 0 : 2;
}

static uint32_t enter(void) {
    if (rt.active) return 0;
    /* Do not steal the scratch area from an in-progress stock transfer. */
    if (U32(ADDR_UPLOAD_BUSY1) || U32(ADDR_UPLOAD_BUSY2)) return 4;
    /* Borrow the fixed resource JPEG pool (capacity 0x7e900), never static RGB. */
    rt.rgb=RGB_BASE;
    if (!rt.screen) {
        rt.screen=FN(FN_LV_OBJ_CREATE,uint32_t (*)(uint32_t))(0);
        if (!rt.screen) return 3;
        FN(FN_LV_OBJ_SET_SIZE,void (*)(uint32_t,uint32_t,uint32_t))(rt.screen,CANVAS_W,CANVAS_H);
        /* Explicit zero insets keep child coordinates relative to canvas (0,0). */
        FN(FN_LV_CLEAR_INSETS,void (*)(uint32_t))(rt.screen);
        FN(FN_LV_SET_SCROLLBAR,void (*)(uint32_t,uint32_t))(rt.screen,0);
        FN(FN_LV_SET_BG_OPA,void (*)(uint32_t,uint32_t,uint32_t))(rt.screen,255,0);
        FN(FN_LV_SET_BG_COLOR,void (*)(uint32_t,uint32_t,uint32_t))(rt.screen,0,0);
        FN(FN_LV_SET_BG_GRAD,void (*)(uint32_t,uint32_t,uint32_t))(rt.screen,0,0);
    }
    if (!rt.image) {
        rt.image=FN(FN_LV_IMG_CREATE,uint32_t (*)(uint32_t))(rt.screen);
        if (!rt.image) return 3;
        FN(FN_LV_OBJ_SET_POS,void (*)(uint32_t,uint32_t,uint32_t))(rt.image,0,0);
        FN(FN_LV_OBJ_SET_SIZE,void (*)(uint32_t,uint32_t,uint32_t))(rt.image,CANVAS_W,CANVAS_H);
    }
    /* A previous session's descriptor must not expose borrowed resource pixels. */
    FN(FN_LV_OBJ_ADD_FLAG,void (*)(uint32_t,uint32_t))(rt.image,1);
    rt.canvas=0;
    rt.previous=FN(FN_LV_SCR_ACT,uint32_t (*)(void))();
    rt.previous_page=U8(ADDR_CUR_PAGE);
    /* A stream started while hidden is being discarded; end it explicitly so the
     * host does not wait for ACKs that the reset below would otherwise swallow.
     */
    if (rt.state) rt_event(5,0);
    rt.state=0;
    rt.discard=0;
    rt.restoring=0;
    /* Guards become active before loading a screen or accepting frame packets. */
    rt.armed=1; rt.active=1; BARRIER();
    FN(FN_LV_SCR_LOAD,void (*)(uint32_t))(rt.screen);
    return 0;
}
static void hide(void) {
    if (rt.active) {
        if (rt.state) rt_event(5,0);
        rt.state=rt.total=rt.received=0;
        /* Keep the scope through the first stock poll after screen restoration.
         * That poll updates the live status UI before attempting to persist it.
         */
        rt.restoring=2;
        FN(FN_LV_OBJ_ADD_FLAG,void (*)(uint32_t,uint32_t))(rt.image,1);
        rt.canvas=0;   /* stock code may reuse the pool while hidden */
        /* Close cached file handles, not just the resource decoder's cookie.
         * The next stock draw must reopen and regenerate the borrowed pixels.
         * Static/animation RGB was never modified, so no settings path is used.
         */
        FN(FN_LV_CACHE_INVAL,void (*)(uint32_t))(0);
        FN(FN_CLOSE_COOKIE,void (*)(void))();
        U32(ADDR_RES_COOKIE)=0;
        BARRIER(); rt.active=0;
    }
}
static void restore_previous(void) {
    /* Neither the virtual slot nor this passive restoration creates a page-save timer.
     * A pending save from an earlier genuine stock selection remains untouched.
     */
    rt.restoring=2;
    U8(ADDR_CUR_PAGE)=rt.previous_page;
    FN(FN_LV_SCR_LOAD,void (*)(uint32_t))(rt.previous);
    FN(FN_LV_OBJ_INVAL,void (*)(uint32_t))(rt.previous);
}
static uint32_t leave(void) {
    /* Only a visible slot is replaced by its entry page. When hidden, the user
     * is already on a stock page of their own choosing; leave it in place
     * (same rule as the hidden timeout).
     */
    uint32_t was_visible=rt.active;
    hide();
    if (was_visible) {
        if (rt.state) rt_event(5,0);
        rt.state=rt.total=rt.received=0;
        restore_previous();
    }
    rt.armed=0; rt.takeover=rt.pass=0;
    return 0;
}
/* The original switch (0x3C128) stops the outgoing page's animation only when
 * that page is the active screen. Leaving the slot, our screen is active, so do
 * the same stop for the page that was shown before the slot. Otherwise the page
 * load functions (0x117D8/0x11ABC) zero the timer handle without deleting the
 * timer and create another one: every round trip added a live timer (faster
 * animation, leaked LVGL memory). Hardware 2026-11-07.
 */
#if PATCH_VERSION == 4
#ifndef OFF_ANIM3_SCR
#define OFF_ANIM3_SCR 0xe4u
#endif
#ifndef OFF_ANIM3_TMR
#define OFF_ANIM3_TMR 0x104u
#endif
#endif
static void stop_previous_animation(void) {
    uint32_t prev=rt.previous;
    if (prev && prev==U32(ADDR_GUI_CTX+0x10u) && U32(ADDR_GUI_CTX+0x3cu)) FN(FN_STOP_ANIM1,void (*)(uint32_t))(ADDR_GUI_CTX);
    if (prev && prev==U32(ADDR_GUI_CTX+0xa8u) && U32(ADDR_GUI_CTX+0xc8u)) FN(FN_STOP_ANIM2,void (*)(void))();
#if PATCH_VERSION == 4
    if (prev && prev==U32(ADDR_GUI_CTX+OFF_ANIM3_SCR) && U32(ADDR_GUI_CTX+OFF_ANIM3_TMR)) FN(FN_STOP_ANIM3,void (*)(uint32_t))(ADDR_GUI_CTX);
#else
    if (prev && prev==U32(ADDR_GUI_CTX+0xe4u) && U32(ADDR_GUI_CTX+0x104u)) FN(FN_STOP_ANIM3,void (*)(uint32_t))(ADDR_GUI_CTX);
#endif
}
/* Called only by the original GUI input callback (BL at key_gui_call).
 * UART/GPIO producers continue to use the original bounded key-message queue.
 */
static void show_cached(void);
void rt_key(uint32_t code) {
    uint32_t dir=(code==0x12 || code==0x13)?1:(code==0x11 || code==0x14)?255:0;
    if (!rt.armed || !dir) {
        FN(FN_STOCK_KEY,void (*)(uint32_t))(code); return;
    }
    uint8_t f[3]={0x21,dir,1};
    /* Takeover (sub 07): the host maps the turn to its own action, so it is only
     * reported, marked taken (third byte 1). A step the host asked for (sub 30,
     * e.g. its "next page" action) runs as a plain turn and is not reported, or
     * the host would map it again.
     */
    if (rt.takeover) {
        if (!rt.pass) { reply(f,3); return; }
        rt.pass--;
    } else reply(f,2);
    /* Match the original page gate, including its context-null exception.
     * The key handler has a weaker early gate; passing the original key here
     * also preserves its RAM-only index change when page switching is blocked.
     */
    if ((!(U8(ADDR_PAGE_GATE)&1) && U32(ADDR_GUI_CTX)) || U8(ADDR_PAGE_BUSY)) {
        FN(FN_STOCK_KEY,void (*)(uint32_t))(code); return;
    }
    if (rt.active) {
        /* Host pages (sub 06) behave like stock pages: a step moves between
         * them and only a step past either end leaves for the stock neighbour.
         * The last frame stays up until the host sends the new page's frame.
         */
        uint32_t next=dir==1 ? rt.page+1 : rt.page-1;
        if (next<page_count()) { rt.page=next; show_cached(); page_event(); return; }
        hide();
        stop_previous_animation();
        /* The slot has no factory index. Seed the predecessor and let the
         * original key and page code select/save the user's genuine neighbour.
         */
        U8(ADDR_CUR_PAGE)=dir==1?5:0;
        FN(FN_STOCK_KEY,void (*)(uint32_t))(code);
        visibility_event(1);
    } else if ((dir==1 && U8(ADDR_CUR_PAGE)==5) || (dir==255 && U8(ADDR_CUR_PAGE)==0)) {
        if (!enter()) {
            /* Clockwise from stock page 6 lands on the first host page,
             * counter-clockwise from page 1 on the last. */
            rt.page=dir==1 ? 0 : page_count()-1;
            show_cached();
            if (page_count()>1) page_event();
            visibility_event(1);
        } else FN(FN_STOCK_KEY,void (*)(uint32_t))(code);
    } else FN(FN_STOCK_KEY,void (*)(uint32_t))(code);
}
void rt_static_save(uint32_t key, uint32_t value) {
    if (rt.restoring!=1) FN(FN_STATIC_SAVE,void (*)(uint32_t,uint32_t))(key,value);
}
void rt_status_save(const void *data, uint32_t key, uint32_t size) {
    /* Only the passive status-cache save is redirected here.
     * The stock updater already refreshed its last-drawn RAM state, so later
     * unchanged timer polls will not retry the omitted persistence operation.
     */
    if (rt.restoring==2 && data==(const void *)ADDR_STATUS_SAVE_BUF && key==0x11 && size==2) return;
    FN(FN_STATUS_SAVE,void (*)(const void *,uint32_t,uint32_t))(data,key,size);
}
void rt_control(const uint8_t *p) {
    if (p[0]!=0xa5 || p[1]!=0x3b) return;
    uint32_t n=p[3];
    if (p[2] || p[4] || n<2 || n>59) return;
    uint32_t sum=0;
    for (uint32_t i=1;i<4+n;i++) sum+=p[i];
    if ((uint8_t)~sum!=p[4+n]) return;
    rt.host_tick=ticks();
    uint8_t f[32]; zero(f,32); f[0]=p[5];
    /* HELLO flags bit 0: a knob step from the PC (desktop app, CLI, unattended
     * hardware tests). It enters the stock key queue exactly as the UART `A5 39 01/02`
     * handler does, so the queue, the GUI read callback, rt_key and the stock page
     * code all run for real. Like a real turn onto a stock page, it leads to the
     * stock 2 s page save.
     */
    if (f[0]==0x30 && n==3) {
        uint8_t d=p[6];
        if (rt.takeover && (d==1 || d==0xff) && rt.pass<8) rt.pass++;
        if (d==1) FN(FN_KEY_PUSH,void (*)(uint32_t,uint32_t))(2,0);
        else if (d==0xff) FN(FN_KEY_PUSH,void (*)(uint32_t,uint32_t))(1,0);
        f[1]=(d==1 || d==0xff)?0:0xee; reply(f,2); return;
    }
    if (f[0]==7 && n==3) {
        /* Knob takeover while the session lasts: 1 = turns are only reported (event 21),
         * 0 = stock paging. Ends with the session (LEAVE, host timeout). RAM only. */
        uint32_t on=p[6];
        if (on>1 || !rt.armed) { f[1]=0xee; f[2]=rt.takeover; reply(f,3); return; }
        rt.takeover=on; if (!on) rt.pass=0;
        f[1]=0; f[2]=on; reply(f,3); return;
    }
    if (f[0]==6 && n==3) {
        /* Number of host pages the knob steps through inside the slot (1..8). */
        uint32_t count=p[6];
        if (count<1 || count>8) { f[1]=0xee; reply(f,2); return; }
        if (count!=page_count()) forget_cache();   /* slot sizes change */
        rt.pages=count; if (rt.page>=count) rt.page=count-1;
        f[1]=0; f[2]=rt.page; f[3]=count; put32(f+4,slot_bytes()); reply(f,8); return;
    }
    if (n!=2) { f[1]=0xee; reply(f,2); return; }
    if (f[0]==1) {
#if PATCH_VERSION == 4
        f[1]='N'; f[2]='S'; f[3]=2; put16(f+4,4);
#else
        f[1]='N'; f[2]='S'; f[3]=2; put16(f+4,3);
#endif
        put16(f+6,CANVAS_W); put16(f+8,CANVAS_H);
        put16(f+10,CANVAS_W); put16(f+12,CANVAS_H);
        f[14]=3; put32(f+15,RX_CAP); f[19]=1;
        /* flags bit 1: keyboard telemetry (sub 05); bit 2: host pages (sub 06);
         * bit 3: region frames ('UR'); bit 4: page cache ('UC'), pipelined starts, 5 ms tick;
         * bit 5: page-tagged frames (BA start byte 8); bit 6: knob takeover (sub 07) */
        f[20]=127;  /* flags bit 0: knob step from the PC (sub 0x30) */
        put16(f+21,HOST_TIMEOUT); reply(f,23);
    } else if (f[0]==2 || f[0]==3) {
        uint32_t visible=rt.active;
        f[1]=f[0]==2?enter():leave(); reply(f,2);
        if (visible!=rt.active) visibility_event(2);
    } else if (f[0]==4) {
        f[1]=rt.active ? rt.state+1 : 0; put32(f+2,rt.ok); put32(f+6,rt.errors);
        f[10]=rt.last_error; put16(f+11,rt.decode_ms);
        f[13]=rt.active; f[14]=rt.armed; f[15]=rt.page; f[16]=page_count(); reply(f,17);
    } else if (f[0]==5) {
        /* Read-only: the last keyboard status the stock A5 35 handler
         * copied to RAM. The stock status bar draws battery (+14), charge mode
         * (+13) and connection (+16) from it; nothing here touches that path.
         */
        copy(f+1,(const void *)ADDR_KB_TELEMETRY,26); reply(f,27);
    } else { f[1]=0xee; reply(f,2); }
}

static void show_canvas(void);
#if PATCH_VERSION == 4
/* Run stock hardware JPEG decode from RX into dst. On failure or 10-tick timeout, pulse
 * JPEG->CR bit 3 (self-clearing reset) so a stalled hardware decoder does not jam the next frame.
 */
static uint32_t jpeg_decode(uint32_t len, uint32_t dst, uint32_t cap) {
    BARRIER();
    /* The stock wait is 10 RTOS ticks. Completion is checked separately. */
    U8(ADDR_JPEG_DONE)=0;
    uint32_t result=FN(FN_JPEG_DECODE,uint32_t (*)(const void *,uint32_t,void *,uint32_t,uint32_t,uint32_t))
        (RX,len,0,dst,cap,1);
    if (!result || !U8(ADDR_JPEG_DONE)) {
        U32(REG_JPEG_CR)|=8u;
        BARRIER();
        return 0;
    }
    return 1;
}
#endif
static void display_region(void) {
    /* Decode beside the canvas, then copy whole words row by row into it: the
     * shown image never exposes a half-decoded rectangle, and LVGL redraws
     * only that rectangle (lv_obj_invalidate_area, int16 x1 y1 x2 y2).
     */
    copy(RX,RX+14,rt.jpeg_len);
#if PATCH_VERSION == 4
    if (!jpeg_decode(rt.jpeg_len,REGION_RGB,REGION_BYTES)) {
        rt.state=0; rt_event(2,ticks()-rt.frame_tick); return;
    }
#else
    BARRIER();
    U8(ADDR_JPEG_DONE)=0;
    uint32_t result=FN(FN_JPEG_DECODE,uint32_t (*)(const void *,uint32_t,void *,uint32_t,uint32_t,uint32_t))
        (RX,rt.jpeg_len,0,REGION_RGB,REGION_BYTES,1);
    if (!result || !U8(ADDR_JPEG_DONE)) { rt.state=0; rt_event(2,ticks()-rt.frame_tick); return; }
#endif
    const uint32_t *src=(const uint32_t *)REGION_RGB;
    for (uint32_t r=0;r<rt.rh;r++) {
        uint32_t *dst=(uint32_t *)(rt.rgb+((rt.ry+r)*CANVAS_W+rt.rx)*2);
        for (uint32_t k=0;k<rt.rw/2;k++) dst[k]=*src++;
    }
    BARRIER();
    int16_t area[4]={(int16_t)rt.rx,(int16_t)rt.ry,(int16_t)(rt.rx+rt.rw-1),(int16_t)(rt.ry+rt.rh-1)};
    FN(FN_LV_OBJ_INVAL_AREA,void (*)(uint32_t,const int16_t *))(rt.image,area);
    rt.state=0; rt_event(1,ticks()-rt.frame_tick);
}
static void display(void) {
    uint32_t status=1;
    if (rt.state==2) {
        rt.frame_tick=ticks();
        status=rt_validate();
        if (status) { fail(status); return; }
        /* A frame drawn for another host page: the knob moved after the host started it,
         * before the host saw the page event. Shown, it would flash the previous page.
         */
        if (rt.region!=2 && rt.frame_tag && rt.frame_tag-1!=rt.page) { fail(7); return; }
        if (rt.region==1) { display_region(); return; }
        if (rt.region==2) {
            uint8_t *dst=slot(rt.cache_page);
#if PATCH_VERSION == 4
            copy_aligned(dst,RX+8,rt.jpeg_len);
#else
            copy(dst,RX+8,rt.jpeg_len);
#endif
            rt.cache_len[rt.cache_page]=rt.jpeg_len;
            rt.cache_crc[rt.cache_page]=crc_update(0xffffffff,dst,rt.jpeg_len)^0xffffffff;
            rt.state=0; rt_event(1,ticks()-rt.frame_tick); return;
        }
        rt.canvas=0;   /* the canvas is rewritten from here on */
        /* GUI rendering cannot read the single output pool during mutation.
         * RGB copies span callbacks; the opaque black root remains visible.
         */
        FN(FN_LV_OBJ_ADD_FLAG,void (*)(uint32_t,uint32_t))(rt.image,1);
        FN(FN_LV_CACHE_INVAL,void (*)(uint32_t))(0);
        if (rt.type==0x5b) { rt.copy_offset=0; rt.state=3; return; }
        /* Match the aligned source used by all three stock JPEG paths. */
        copy(RX,RX+13,rt.jpeg_len);
#if PATCH_VERSION == 4
        if (!jpeg_decode(rt.jpeg_len,rt.rgb,RGB_BYTES)) {
#else
        BARRIER();
        /* The stock wait is 10 RTOS ticks. Completion is checked separately. */
        U8(ADDR_JPEG_DONE)=0;
        uint32_t result=FN(FN_JPEG_DECODE,uint32_t (*)(const void *,uint32_t,void *,uint32_t,uint32_t,uint32_t))
            (RX,rt.jpeg_len,0,rt.rgb,RGB_BYTES,1);
        if (!result || !U8(ADDR_JPEG_DONE)) {
#endif
            rt.state=0; rt_event(2,ticks()-rt.frame_tick); return;
        }
    } else if (rt.state==3) {
        uint32_t n=rt.width*rt.height*2-rt.copy_offset;
        if (n>4096) n=4096;
        copy((uint8_t *)rt.rgb+rt.copy_offset,RX+9+rt.copy_offset,n);
        rt.copy_offset+=n;
        if (rt.copy_offset<rt.width*rt.height*2) return;
    } else return;
    show_canvas();
    rt.state=0; rt_event(1,ticks()-rt.frame_tick);
}
/* Shared by the frame and cache paths: the decoded rt.width x rt.height pixels go on screen. */
static void show_canvas(void) {
    BARRIER();
    rt.descriptor.header=4u | (rt.width<<10) | (rt.height<<21);
    rt.descriptor.size=rt.width*rt.height*2; rt.descriptor.data=rt.rgb;
    FN(FN_LV_IMG_SET_SRC,void (*)(uint32_t,const Image *))(rt.image,&rt.descriptor);
    /* Packed decoder output needs no custom stride: center the frame object. */
    FN(FN_LV_OBJ_SET_SIZE,void (*)(uint32_t,uint32_t,uint32_t))(rt.image,rt.width,rt.height);
    FN(FN_LV_OBJ_SET_POS,void (*)(uint32_t,uint32_t,uint32_t))
        (rt.image,(CANVAS_W-rt.width)/2,(CANVAS_H-rt.height)/2);
    FN(FN_LV_OBJ_CLEAR_FLAG,void (*)(uint32_t,uint32_t))(rt.image,1);
    FN(FN_LV_OBJ_INVAL,void (*)(uint32_t))(rt.image);
    rt.canvas=rt.width==CANVAS_W && rt.height==CANVAS_H;
}
/* The knob reached host page rt.page (or entered the slot): show its cached JPEG at once. A stream
 * still arriving belongs to the previous page; it ends with frame-done 07 (superseded). The CRC
 * guards against stock code having reused the pool while the slot was hidden.
 */
static void show_cached(void) {
    uint32_t n=rt.cache_len[rt.page];
    if (!n || n>slot_bytes() || !rt.active) return;
    const uint8_t *src=slot(rt.page);
    if ((crc_update(0xffffffff,src,n)^0xffffffff)!=rt.cache_crc[rt.page]) { rt.cache_len[rt.page]=0; return; }
    if (rt.state) { rt.state=rt.total=rt.received=0; rt_event(7,0); }
    rt.frame_tick=ticks();
    rt.canvas=0;
    FN(FN_LV_OBJ_ADD_FLAG,void (*)(uint32_t,uint32_t))(rt.image,1);
    FN(FN_LV_CACHE_INVAL,void (*)(uint32_t))(0);
#if PATCH_VERSION == 4
    copy_aligned(RX,src,n);   /* the aligned source of the stock JPEG paths */
    if (!jpeg_decode(n,rt.rgb,RGB_BYTES)) {
        rt.cache_len[rt.page]=0;   /* drop undecodable entry so future turns do not stall again */
        return;                    /* stays hidden: black until the host's frame */
    }
#else
    copy(RX,src,n);   /* the aligned source of the stock JPEG paths */
    BARRIER();
    U8(ADDR_JPEG_DONE)=0;
    uint32_t result=FN(FN_JPEG_DECODE,uint32_t (*)(const void *,uint32_t,void *,uint32_t,uint32_t,uint32_t))
        (RX,n,0,rt.rgb,RGB_BYTES,1);
    if (!result || !U8(ADDR_JPEG_DONE)) return;   /* stays hidden: black until the host's frame */
#endif
    rt.width=CANVAS_W; rt.height=CANVAS_H;
    show_canvas();
    rt.decode_ms=ticks()-rt.frame_tick;
}

/* Called once per stock 10 ms GUI timer callback, including when mode is off. */
void rt_gui(void *timer) {
    if (rt.magic!=0x3154534e) return;
    /* lv_timer_t.period (offset 0): the GUI task loops every ~5 ms (osDelay 5 after each
     * lv_timer_handler, 0x3C5F8); run every loop while the slot is shown, stock 10 ms otherwise.
     */
    if (timer) U32(timer)=rt.active ? TICK_ACTIVE : TICK_STOCK;
    if (!rt.boot_seen) { rt.boot_seen=1; rt.boot_tick=ticks(); }
    rt.gui_ticks++;
    if (rt.overflow) {
        /* Overflow aborts the frame; never pass abandoned bytes to stock BA. Report
         * 04 only for a stream that was being received: an event with nothing in
         * progress reached the host as a stale reply to its next frame (hardware,
         * fast knob turns stalling the GUI task).
         */
        rt.tail=rt.head; rt.overflow=0;
        if (rt.state==1) fail(4);
    }
    uint32_t budget=16;
    while (budget-- && rt.tail!=rt.head && rt.tx_head-rt.tx_tail<TX_RING-2) {
        uint8_t *p=rt.reports[rt.tail & (RING-1)];
        BARRIER();
        /* Pipelining: the next frame's start may arrive before the previous one is shown.
         * Show it first (JPEG decodes complete in one call); an RGB copy still running
         * over ticks keeps the start queued for the next tick instead of refusing it.
         */
        if (p[0]==0xba && p[1]==6 && p[2]==0xaa && rt.state>=2) {
            if (rt.active && rt.state==2) display();
            if (rt.state>=2) break;
        }
        if (p[0]==0xba) rt_receive(p);
        else if (p[1]==0x3b) rt_control(p);
        /* Release a slot only after all reads from it have completed. */
        BARRIER(); rt.tail++;
    }
    if (rt.armed && ticks()-rt.host_tick>=HOST_TIMEOUT) {
        uint32_t visible=rt.active;
        if (visible) leave();
        else { rt.armed=0; rt.takeover=rt.pass=0; if (rt.state) fail(5); }
        if (visible) visibility_event(3);
    }
    if (rt.active && (rt.state==2 || rt.state==3)) display();
    if (rt.tx_head!=rt.tx_tail) {
        FN(FN_USB_SEND,void (*)(const void *))(rt.tx[rt.tx_tail & (TX_RING-1)]);
        rt.tx_tail++;
    }
#ifdef RELEASE
    /* 60 s of uptime is the stability test; 1000 callbacks only show the GUI task runs.
     * (6000 was not reached within 120 s on hardware: on stock animated pages the GUI
     * loop runs the 10 ms timer far less often than every 10 ms.)
     */
    if (!rt.confirmed && rt.gui_ticks>=1000 && ticks()-rt.boot_tick>=60000) {
        rt.confirmed=1;
        /* Only the original routine may erase the trial flag page. */
        FN(FN_TRIAL_CONFIRM,uint32_t (*)(void))();
    }
#endif
    if (!rt.active) {
        stock_poll(timer);
        rt.restoring=0;
    } else FN(FN_POLL_ACTIVE,void (*)(uint32_t))(0);
}

void rt_static(void *p) { if (!rt.active) stock_static(p); }
uint32_t rt_anim(uint32_t p) { return rt.active ? 0xffffffff : stock_anim(p); }
uint32_t rt_resource(const void *p) { return rt.active ? 2 : stock_resource(p); }
void rt_page(uint32_t p) { if (!rt.active) stock_page(p); }
