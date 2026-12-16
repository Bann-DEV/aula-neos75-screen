/* Microsoft OS 1.0 descriptors for the vendor interface only. The stock
 * control IN routine handles fragmentation and the EP0 IN interrupts. */
static const uint8_t os_string[] __attribute__((aligned(4))) = {
    18, 3, 'M',0,'S',0,'F',0,'T',0,'1',0,'0',0,'0',0, 0x23,0
};
static const uint8_t os_compatible[40] __attribute__((aligned(4))) = {
    40,0,0,0, 0,1, 4,0, 1, 0,0,0,0,0,0,0,
    1,1, 'W','I','N','U','S','B',0,0
};
static const struct __attribute__((packed)) {
    uint32_t length;
    uint16_t version, index, count;
    uint32_t section_size, type;
    uint16_t name_size, name[21];
    uint32_t data_size;
    uint16_t data[40];
} os_properties __attribute__((aligned(4))) = {
    146, 0x100, 5, 1,
    136, 7, 42, u"DeviceInterfaceGUIDs",
    80, u"{C20F1463-1489-4514-A36E-7F4AC2194CD8}\0"
};
_Static_assert(sizeof(os_properties) == 146u, "bad extended properties length");

static int ms_os_setup(uint32_t req, uint32_t tail) {
    const void *src;
    uint32_t size, requested = tail >> 16;
    if (!requested) return 0;
    if (req == 0x03ee0680u) {
        src = os_string;
        size = sizeof(os_string);
    } else if (req == 0x000023c0u && (uint16_t)tail == 4u) {
        src = os_compatible;
        size = sizeof(os_compatible);
    } else if (req == 0x000123c1u && (uint16_t)tail == 5u) {
        src = &os_properties;
        size = sizeof(os_properties);
    } else if (req == 0x03030680u) {
        /* Separate PnP identity for composite enumeration. Keep the original
         * twelve hardware-derived characters, without touching the DFU ID. */
        static uint8_t serial[28] __attribute__((aligned(4)));
        const uint8_t *original = (const uint8_t *)(ADDR_LAB_REPORT + 0x70u);
        if (original[0] != 26u || original[1] != 3u) return 0;
        copy(serial, original, 26);
        serial[0] = sizeof(serial);
        serial[26] = 'B';
        serial[27] = 0;
        src = serial;
        size = sizeof(serial);
    } else return 0;
    FN(FN_EP0_SETUP - 0x1cu, void (*)(const void *, uint32_t))(src, requested < size ? requested : size);
    EP0_RXCR = 4u;
    EP0_RXCR = 8u;
    return 1;
}
