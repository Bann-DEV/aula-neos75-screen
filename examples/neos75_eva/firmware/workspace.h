// SPDX-License-Identifier: GPL-3.0-only
#ifndef EVA_WORKSPACE_H
#define EVA_WORKSPACE_H
#include <stddef.h>
#include "render.h"

/* The timer and calendar belong to the host and continue to live even if
   the display workspace cannot be allocated. Budget room for both when
   comparing with a stand-alone implementation. */
typedef struct {
    RenderCache cache;
    uint16_t strip[];
} EvaWorkspace;
_Static_assert(sizeof(EvaWorkspace)+sizeof(Eva)+sizeof(Calendar)+8*LCD_W*2 <= 8192,
               "8-row budget exceeded");
_Static_assert(sizeof(EvaWorkspace)+sizeof(Eva)+sizeof(Calendar)+16*LCD_W*2 <= 16384,
               "16-row budget exceeded");

typedef void *(*EvaAlloc)(void *ctx,size_t bytes);
static inline EvaWorkspace *eva_acquire(EvaAlloc alloc,void *ctx,unsigned *rows) {
    EvaWorkspace *w=alloc(ctx,16384);
    if(w) *rows=16;
    else {
        w=alloc(ctx,8192);
        *rows=w?8:0;
    }
    if(w) w->cache=(RenderCache){0};
    return w;
}
#endif
