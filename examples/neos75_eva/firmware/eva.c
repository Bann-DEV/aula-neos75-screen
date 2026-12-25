// SPDX-License-Identifier: GPL-3.0-only
#include "eva.h"

static void reset_timer(Eva *e, uint32_t now)
{
    e->last_ms = now;
    e->remaining_ms = e->duration_ms;
    e->state = EVA_READY;
    e->demo = 0;
}

void eva_init(Eva *e, uint32_t now)
{
    e->duration_ms = 300000u;
    e->timer = 0;
    e->theme = 0;
    e->hours12 = 0;
    e->warning = 1;
    reset_timer(e, now);
}

void eva_tick(Eva *e, uint32_t now)
{
    /* 无符号差值允许跨过一次回绕，切换画面和跳帧都按实际间隔计时。 */
    uint32_t elapsed = now - e->last_ms;
    e->last_ms = now;
    if (e->state != EVA_RUNNING)
        return;
    if (elapsed >= e->remaining_ms) {
        e->remaining_ms = 0;
        e->state = EVA_ENDED;
    } else {
        e->remaining_ms -= elapsed;
    }
}

void eva_duration(Eva *e, uint32_t duration_ms, uint32_t now)
{
    if (duration_ms < 1000u)
        duration_ms = 1000u;
    if (duration_ms > 5999000u)
        duration_ms = 5999000u;
    e->duration_ms = duration_ms;
    reset_timer(e, now);
    e->timer = 1;
}

void eva_action(Eva *e, int action, uint32_t now)
{
    eva_tick(e, now);
    if (action == EVA_TOGGLE)
        action = e->state == EVA_RUNNING ? EVA_PAUSE : EVA_START;
    switch (action) {
    case EVA_START:
        if (e->state == EVA_ENDED)
            reset_timer(e, now);
        e->timer = 1;
        e->state = EVA_RUNNING;
        break;
    case EVA_PAUSE:
        if (e->state == EVA_RUNNING) {
            e->timer = 1;
            e->state = EVA_PAUSED;
        }
        break;
    case EVA_RESET:
        reset_timer(e, now);
        e->timer = 1;
        break;
    case EVA_VIEW:
        e->timer = !e->timer;
        break;
    case EVA_CLOCK:
        e->timer = 0;
        break;
    case EVA_NEXT:
        e->theme = (e->theme + 1u) % 4u;
        break;
    case EVA_PREV:
        e->theme = (e->theme + 3u) % 4u;
        break;
    case EVA_FORMAT:
        e->hours12 = !e->hours12;
        e->timer = 0;
        break;
    case EVA_DEMO:
        e->demo = 1;
        e->timer = 1;
        e->remaining_ms = 9000u;
        e->state = EVA_RUNNING;
        break;
    }
}
