/* Experimental receiver, included only in the bulk build. The stock driver
 * walks the configuration at startup. Keep HID on IF0 and add a single
 * 64-byte Full-Speed Bulk OUT on vendor IF1. All replies still use HID. */
#define BULK_RXCR   U32(0x40009530u)
#define USB_DEVIF   U32(0x40009608u)
#define USB_EPIF    U32(0x40009624u)
#define OUTEP3      (1u << 19)

/* At the intercepted BL, r0 holds USBD_Info. Use a read-only replacement
 * config rather than growing the 41-byte original into the device descriptor.
 * The serial string is filled by stock code immediately after this returns. */
void rt_bulk_init(uint32_t info) {
    static const uint8_t config[] __attribute__((aligned(4))) = {
        9, 2, 57, 0, 2, 1, 0, 0x80, 50,
        9, 4, 0, 0, 2, 3, 0, 0, 0,
        9, 0x21, 0x10, 1, 0, 1, 0x22, 34, 0,
        7, 5, 0x82, 3, 64, 0, 1,
        7, 5, 0x02, 3, 64, 0, 1,
        9, 4, 1, 0, 1, 0xff, 0, 0, 0,
        7, 5, 0x03, 2, 64, 0, 0
    };
    uint32_t device = U32(info + 4u);
    /* Odd-addressed device descriptor: update bcdDevice bytewise in RAM. */
    U8(device + 12u) = 1u;
    U8(device + 13u) = 6u;
    U32(info + 8u) = (uint32_t)config;
    BARRIER();
    FN(FN_USBD_INIT, void (*)(void))();
}

static int bulk_active(void) {
    return rt.magic == 0x3154534eu && rt.ep0.enabled && rt.ep0.mode == LAB_BULK;
}

static void bulk_disarm(void) {
    BULK_RXCR = 0u;
    BARRIER();
}

static void bulk_arm(void) {
    /* Do not let a USB reset interrupt the GUI task between the session
     * check and enabling reception. Preserve the caller's interrupt mask. */
    uint32_t mask;
    __asm volatile("mrs %0, primask\n cpsid i" : "=r"(mask) :: "memory");
    if (bulk_active()) {
        BULK_RXCR = 4u;
        BULK_RXCR = 8u;
    }
    __asm volatile("msr primask, %0" :: "r"(mask) : "memory");
}

static void bulk_out(uint32_t sr) {
    uint32_t words[16];
    int live = bulk_active();
    uint32_t n = sr >> 22;
    /* OUT endpoints share RXBUF and RXSR. Finish copying before clearing
     * DONE or making another transfer eligible. Never read a short packet. */
    if (live && (sr & 1u) && n == sizeof(words)) {
        for (unsigned i = 0; i < 16u; i++) words[i] = U32(0x40009000u + 4u * i);
        BARRIER();
    }
    EP0_RXSR = 2u;
    if (!live) {
        bulk_disarm();
        return;
    }
    if (sr & 1u) {
        if (n != sizeof(words)) {
            rt.ep0.bad++;
            ep0_disable();
            return;
        }
        bulk_receive((const uint8_t *)words, n);
    }
    /* Failed bus transactions can be retried. Invalid application data or
     * reaching the session limit must leave the endpoint unarmed. */
    if (bulk_active()) bulk_arm();
    else bulk_disarm();
}

void rt_bulk_irq(void) {
    uint32_t dev = USB_DEVIF;
    if (dev & 9u) {  /* reset or SET_CONFIGURATION */
        if (bulk_active()) ep0_disable();
    } else if (USB_EPIF & OUTEP3) {
        uint32_t sr = EP0_RXSR;
        if ((sr & 0x000f0002u) == 0x00030002u) {
            bulk_out(sr);
            return;
        }
    }
    /* Stock still owns SETUP, endpoint zero and both HID directions. */
    FN(FN_USBD_IRQ, void (*)(void))();
}
