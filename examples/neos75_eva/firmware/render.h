// SPDX-License-Identifier: GPL-3.0-only
#ifndef EVA_RENDER_H
#define EVA_RENDER_H
#include "eva.h"
enum { LCD_W=480, LCD_H=360, LCD_PIXELS=LCD_W*LCD_H };
typedef struct {
    uint16_t year;
    uint8_t month, day, weekday, hour, minute, second; /* Sunday = 0 */
    uint8_t battery, charging;                       /* 0..100 or 255 unknown */
} Calendar;
typedef struct { uint16_t x,y,w,h; } Region;
typedef struct {
    uint32_t lastStyle, lastFooter;
    uint16_t lastBar;
    uint8_t digits[6], initialized;
    Region dirty[16];
    uint8_t count, pending;
    uint32_t pixels;
} RenderCache;
/* Zero the cache once. The caller supplies a persistent RGB565 canvas.
   Only the rectangles in cache->dirty[0..count) need to be presented. */
void eva_render(uint16_t *canvas, RenderCache *cache, const Eva *e, const Calendar *c);
/* As above, with LCD_W * rows pixels of scratch and a synchronous output.
   pixels starts at the top-left of area. stride is in pixels. The callback
   must consume each strip before it returns. The destination retains pixels
   between calls. Use a zeroed cache on the first call or after losing output. */
typedef void (*EvaBlit)(void *ctx, Region area, const uint16_t *pixels, unsigned stride);
void eva_strips(uint16_t *scratch, unsigned rows, RenderCache *cache, const Eva *e,
                const Calendar *c, EvaBlit blit, void *ctx);
/* Bounded interactive variant. A palette change starts with the live digits
   and alarm. Call again while pending != 0, with up-to-date time and input.
   count, dirty and pixels describe just this invocation. */
void eva_step(uint16_t *scratch, unsigned rows, RenderCache *cache, const Eva *e,
              const Calendar *c, EvaBlit blit, void *ctx);
uint32_t eva_asset_bytes(void);
#endif
