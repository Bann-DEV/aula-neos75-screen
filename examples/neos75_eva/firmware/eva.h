// SPDX-License-Identifier: GPL-3.0-only
#ifndef EVA_H
#define EVA_H

#include <stdint.h>

enum { EVA_READY, EVA_RUNNING, EVA_PAUSED, EVA_ENDED };
enum {
    EVA_TOGGLE, EVA_START, EVA_PAUSE, EVA_RESET, EVA_VIEW,
    EVA_CLOCK, EVA_NEXT, EVA_PREV, EVA_FORMAT, EVA_DEMO
};

typedef struct {
    uint32_t duration_ms, remaining_ms, last_ms;
    uint8_t state;
    uint8_t timer;   /* 0 显示时钟，1 显示倒计时 */
    uint8_t theme;   /* eoe / roe / unit05 / field */
    uint8_t hours12;
    uint8_t warning; /* 是否启用最后七秒警戒 */
    uint8_t demo;    /* 演示使用 9 秒，保留 duration_ms */
} Eva;

/* now 为单调递增的毫秒计数，允许 32 位计数器回绕。 */
void eva_init(Eva *e, uint32_t now);
void eva_tick(Eva *e, uint32_t now);
void eva_action(Eva *e, int action, uint32_t now);
void eva_duration(Eva *e, uint32_t duration_ms, uint32_t now);

#endif
