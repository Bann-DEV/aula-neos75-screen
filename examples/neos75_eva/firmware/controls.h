// SPDX-License-Identifier: GPL-3.0-only
#ifndef EVA_ALPHA2_CONTROLS_H
#define EVA_ALPHA2_CONTROLS_H
/* Shared by the stock stopwatch adapter and the Mac preview. The caller
   has already established that the stock stopwatch is neither running
   nor paused. Use its decoded commands, not host key codes. */
static inline int eva2_idle_key(Eva *e, unsigned cmd)
{
    if (e->state != EVA_READY) return 0;
    if (cmd == 1u) {
        e->timer = !e->timer;
        return 1;
    }
    if (cmd == 3u && !e->timer) {
        e->theme = (e->theme + 1u) & 3u;
        return 1;
    }
    return 0;
}
#endif
