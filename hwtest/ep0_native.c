/* Single-threaded EP0 benchmark sender. Runs only in bench_ep0's supervised worker.
 * The caller owns the handle, controls the session and checks every report with PacketGuard. */
#define WIN32_LEAN_AND_MEAN
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0602
#endif
#include <windows.h>
#include <winioctl.h>
#include <hidclass.h>
#include <hidsdi.h>
#include <stdint.h>
#include <string.h>

#define MAX_REPORT_BYTES (1 + 2048)  /* zero report ID + largest lab Feature */

static uint64_t ticks(void) {
    LARGE_INTEGER now;
    QueryPerformanceCounter(&now);
    return (uint64_t)now.QuadPart;
}

static DWORD failure(void) {
    DWORD err = GetLastError();
    return err ? err : ERROR_GEN_FAILURE;
}

/* Reject the entire batch before any native call if the wrong stream was passed. */
static int valid(const uint8_t *packets, uint32_t count, uint32_t blocks) {
    const uint8_t header[] = {0xa5, 0x3b, 0, 59, 0, 0x0b, 'E', '0', 'B', '1'};
    uint32_t cookie, first;
    memcpy(&cookie, packets + 10, 4);
    memcpy(&first, packets + 14, 4);
    if (!cookie || first > 60000 - count || first % blocks || count % blocks) return 0;
    for (uint32_t i = 0; i < count; ++i) {
        const uint8_t *p = packets + 64 * i;
        uint32_t seq;
        memcpy(&seq, p + 14, 4);
        if (memcmp(header, p, sizeof(header)) || memcmp(packets + 10, p + 10, 4) || seq != first + i) return 0;
        uint8_t sum = 0;
        for (int j = 1; j < 64; ++j) sum += p[j];
        if (sum != 255) return 0;
    }
    return 1;
}

static DWORD synchronous(HANDLE dev, const uint8_t *packets, uint32_t count, DWORD width,
                         uint64_t *elapsed, uint64_t *latency, uint32_t *completed) {
    uint8_t packet[MAX_REPORT_BYTES] = {0};
    uint64_t start = ticks();
    for (uint32_t i = 0; i < count; ++i) {
        memcpy(packet + 1, packets + width * i, width);
        uint64_t before = ticks();
        BOOL ok = width == 64 ? HidD_SetOutputReport(dev, packet, width + 1)
                              : HidD_SetFeature(dev, packet, width + 1);
        if (!ok) return failure();
        latency[i] = ticks() - before;
        *completed = i + 1;
    }
    *elapsed = ticks() - start;
    return ERROR_SUCCESS;
}

typedef struct {
    OVERLAPPED ov;
    uint8_t packet[MAX_REPORT_BYTES];
    uint64_t before;
    BOOL pending;
} Request;

/* Submit and retire in order on one thread. A successful IOCTL can return zero bytes.
 * The firmware's counters and CRC are the end-to-end check, including USB delivery order. */
static DWORD queued(HANDLE dev, const uint8_t *packets, uint32_t count, DWORD width, uint32_t depth,
                    uint64_t *elapsed, uint64_t *latency, uint32_t *completed) {
    Request slots[8] = {0};
    DWORD code = width == 64 ? IOCTL_HID_SET_OUTPUT_REPORT : IOCTL_HID_SET_FEATURE;
    DWORD rc = ERROR_SUCCESS, transferred;
    uint32_t next = 0;
    for (uint32_t i = 0; i < depth; ++i) {
        slots[i].ov.hEvent = CreateEventW(NULL, TRUE, FALSE, NULL);
        if (!slots[i].ov.hEvent) { rc = failure(); goto cleanup; }
    }
    uint64_t start = ticks();
    while (*completed < count) {
        while (next < count && next - *completed < depth) {
            Request *s = &slots[next % depth];
            HANDLE event = s->ov.hEvent;
            memset(&s->ov, 0, sizeof(s->ov));
            s->ov.hEvent = event;
            if (!ResetEvent(event)) { rc = failure(); goto cleanup; }
            memcpy(s->packet + 1, packets + width * next, width);
            s->before = ticks();
            if (DeviceIoControl(dev, code, s->packet, width + 1,
                                NULL, 0, NULL, &s->ov)) {
                latency[next] = ticks() - s->before;
            } else {
                DWORD err = failure();
                if (err != ERROR_IO_PENDING) { rc = err; goto cleanup; }
                s->pending = TRUE;
            }
            ++next;
        }
        Request *s = &slots[*completed % depth];
        if (s->pending) {
            if (!GetOverlappedResultEx(dev, &s->ov, &transferred, 1500, FALSE)) {
                rc = failure();
                goto cleanup;
            }
            latency[*completed] = ticks() - s->before;
            s->pending = FALSE;
        }
        ++*completed;
    }
    *elapsed = ticks() - start;

cleanup:
    /* Cancel only these writes, never the transport's pending ReadFile on the same handle.
     * Keep OVERLAPPEDs and buffers alive until canceled requests complete. The parent
     * watchdog terminates the worker if a broken driver blocks cancellation. */
    for (uint32_t i = 0; i < depth; ++i)
        if (slots[i].pending) CancelIoEx(dev, &slots[i].ov);
    for (uint32_t i = 0; i < depth; ++i) {
        if (slots[i].pending) GetOverlappedResult(dev, &slots[i].ov, &transferred, TRUE);
        if (slots[i].ov.hEvent) CloseHandle(slots[i].ov.hEvent);
    }
    return rc;
}

static DWORD send_blocks(HANDLE dev, const uint8_t *packets, uint32_t count, uint32_t depth, uint32_t blocks,
                         uint64_t *elapsed, uint64_t *latency, uint32_t *completed) {
    *completed = 0;
    if (!dev || dev == INVALID_HANDLE_VALUE || !count || count > 60000 || !valid(packets, count, blocks)
            || (depth != 0 && depth != 1 && depth != 2 && depth != 4 && depth != 8))
        return ERROR_INVALID_PARAMETER;
    /* Every 64-byte block was validated. Timing and completion now count whole HID requests. */
    count /= blocks;
    DWORD width = 64 * blocks;
    LARGE_INTEGER frequency;
    QueryPerformanceFrequency(&frequency);
    DWORD rc = depth ? queued(dev, packets, count, width, depth, elapsed, latency, completed)
                     : synchronous(dev, packets, count, width, elapsed, latency, completed);
    if (rc) return rc;
    double ns_per_tick = 1e9 / (double)frequency.QuadPart;
    *elapsed = (uint64_t)(*elapsed * ns_per_tick);
    for (uint32_t i = 0; i < count; ++i) latency[i] = (uint64_t)(latency[i] * ns_per_tick);
    return ERROR_SUCCESS;
}

__declspec(dllexport) DWORD ep0_send(HANDLE dev, const uint8_t *packets, uint32_t count, uint32_t depth,
                                    uint64_t *elapsed, uint64_t *latency, uint32_t *completed) {
    return send_blocks(dev, packets, count, depth, 1, elapsed, latency, completed);
}

__declspec(dllexport) DWORD ep0_send_feature(HANDLE dev, const uint8_t *packets, uint32_t count, uint32_t depth,
                                            uint64_t *elapsed, uint64_t *latency, uint32_t *completed) {
    return send_blocks(dev, packets, count, depth, 16, elapsed, latency, completed);
}

__declspec(dllexport) DWORD ep0_send_feature_2048(HANDLE dev, const uint8_t *packets, uint32_t count, uint32_t depth,
                                                 uint64_t *elapsed, uint64_t *latency, uint32_t *completed) {
    return send_blocks(dev, packets, count, depth, 32, elapsed, latency, completed);
}
