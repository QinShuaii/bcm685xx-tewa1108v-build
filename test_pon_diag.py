"""从待编译的驱动提取代码，在主机上离线验证。测试数据均为合成数据。"""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zlib


def fixtures():
    payload = b"".join(
        f"A2,{page:02X},{reg:02X},{(reg + 1) & 255:02X}\n".encode()
        for page in [0, 128, 129, 130, 131]
        for reg in range(128 if page else 0, 256 if page else 128)
    )
    cases = []
    for digits in [7, 8]:
        for first in range(256):
            data = payload[:9] + f"{first:02X}".encode() + payload[11:]
            crc = f"{zlib.crc32(data) ^ 0xffffffff:x}"
            if len(crc) == digits:
                break
        else:
            raise ValueError("合成数据长度不符")
        def wrap(h):
            return f"<crc=0x{h}>".encode().ljust(20, b"\0") + data
        valid = wrap(crc)
        cases.extend([(True, valid), (True, wrap(crc.upper().zfill(8))),
                      (False, valid[:-3] + b"ZZ\n"), (False, wrap(crc[:-1])),
                      (False, wrap(crc + "0")), (False, wrap("+" + crc[1:])),
                      (False, wrap("G" + crc[1:])), (False, bytes([255]) * len(valid))])
    return cases


def harness(bob, ngpon):
    parser = bob[bob.index("static int parse_hex_byte"):bob.index("static int read_nvmem_blob")]
    flags = "\n".join(re.findall(
        r"^#define (?:MAC_IRQ_\w+|(?:N?GPON_TX_IRQ[12]_ROG_\w+))\s+BIT\(\d+\)$",
        ngpon, re.M))
    irq = re.findall(r"pending \|= MAC_IRQ_(?:N?GPON)_ROGUE\s*\|[^;]+;", ngpon)
    if len(irq) != 2:
        raise ValueError("保护事件路径已变化")
    args = ngpon.split('"TX forced OFF: ', 1)[1].split('",', 1)[1].split(";", 1)[0]
    return r'''
#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
typedef uint8_t u8;
typedef uint32_t u32;
#define BIT(n) (1U << (n))
#define GN28L97B_CAL_HDR_LEN 20
#define GN28L97B_NUM_PAGES 5
#define GN28L97B_PAGE_SIZE 128
struct bcm6856_bob_cal {
    u8 table_00[128], table_80[128], table_81[128], table_82[128], table_83[128];
};
static int hex_to_bin(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}
static int kstrtou32(const char *s, int base, u32 *out) {
    char *end;
    *out = strtoul(s, &end, base);
    return *end ? -EINVAL : 0;
}
static u32 crc32_le(u32 crc, const u8 *p, size_t n) {
    while (n--) {
        crc ^= *p++;
        for (int j=0; j<8; ++j)
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xedb88320U : 0);
    }
    return crc;
}
''' + parser + "\n" + flags + r'''
int main(int argc, char **argv) {
    if (argc != 2) return 1;
    FILE *f = fopen(argv[1], "rb");
    if (!f) return 2;
    u8 buf[8192];
    int expect;
    while ((expect = fgetc(f)) != EOF) {
        if (fread(buf,1,sizeof(buf),f) != sizeof(buf)) return 3;
        struct bcm6856_bob_cal cal;
        u32 value;
        if ((parse_bob_cal_blob(buf,sizeof(buf),&cal,&value,true)==0) != expect ||
            (bcm6856_pon_bob_validate_cal_blob(buf,sizeof(buf))==0) != expect) return 4;
    }
    fclose(f);
    for (unsigned i=0; i<16; i++) {
        unsigned ism = ((i & 3) << 12) | 7, isr2 = ((i >> 2) << 23) | 7;
        unsigned pending = MAC_IRQ_PLOAM_RX;
        if (i & 3) ''' + irq[0] + r'''
        if (i & 12) ''' + irq[1] + r'''
        if ((pending & 255) != (MAC_IRQ_PLOAM_RX | ((i & 3) ? MAC_IRQ_NGPON_ROGUE : 0) |
                                 ((i & 12) ? MAC_IRQ_GPON_ROGUE : 0))) return 5;
        int bits[] = {''' + args.rstrip()[:-1] + r'''};
        if (sizeof(bits)/sizeof(int) != 4) return 6;
        for (int n=0; n<4; n++)
            if (bits[n] != !!(i & BIT(n))) return 7;
    }
    return 0;
}
'''


def verify(kmod):
    bob = (kmod / "bcm6856_pon_bob.c").read_text(encoding="utf-8")
    ngpon = (kmod / "bcm6856_pon_ngpon.c").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        cfile, exe, data = folder/"test.c", folder/"test", folder/"cases"
        cfile.write_text(harness(bob, ngpon), encoding="utf-8")
        data.write_bytes(b"".join(bytes([valid]) + blob.ljust(8192, b"\xff")
                                  for valid, blob in fixtures()))
        subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", str(cfile), "-o", str(exe)], check=True)
        subprocess.run([str(exe), str(data)], check=True)
        print("[OK] 校准解析正反例及 16 组保护中断组合验证通过")


if __name__ == "__main__":
    verify(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("openwrt/feeds/bcm685xx/bcm6856-pon/kmod"))
