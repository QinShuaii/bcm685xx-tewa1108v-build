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


def latch_test(main, ngpon):
    """直接测试候选 C 逻辑。用桩函数代替硬件，模拟不同到达顺序。"""
    def cut(src, start, end):
        pos = src.index(start)
        return src[pos:src.index(end, pos)]
    helper = cut(ngpon, "static void tewa_latch_tx_fault_locked(", "void bcm6856_pon_ngpon_stop(")
    stop = cut(ngpon, "void bcm6856_pon_ngpon_stop(", "memzero_explicit(pon->mac.ploam_ik")
    tail = cut(stop, "tewa_latch_tx_fault_locked(pon,", "\n")
    worker = cut(main, "static void bcm6856_pon_mac_irq_work_fn(", "static void bcm6856_pon_epon_poll_work_fn(")
    if (stop.rindex("synchronize_irq(") > stop.index(tail) or
            worker.index("bcm6856_pon_take_tx_fault_locked(") > worker.index("bcm6856_pon_ngpon_rx_ploam(")):
        raise ValueError("保护锁存顺序异常")
    store = cut(main, "static ssize_t laser_tx_allow_store(", "static struct kobj_attribute attr_laser_tx_allow")
    action = cut(store, "if (allow && bcm6856_pon_take_tx_fault_locked", "\n\tmutex_unlock")
    rx = cut(ngpon, "void bcm6856_pon_ngpon_rx_ploam(", "\n}\n") + "\n}\n"
    return r'''
struct bcm6856_pon_dev {
    struct { bool rogue_latched, rogue_onu; } bob;
    struct { u32 laser_inhibit_mask, hw_mode; } mac;
    unsigned safety_trips, mac_irq_pending, logs, dispatched, writes, enable_requests;
    int state;
    bool safe, off, inject;
    char laser_interlock_reason[64];
};
#define PON_LASER_INH_FAULT_ROGUE BIT(7)
#define BCM6856_PON_MODE_XGPON 2
#define BCM6856_PON_MODE_GPON 1
#define GPON_PLOAMD_DISABLE_SN 6
#define XGPON_PLOAMD_DISABLE_SN 6
#define atomic_read(p) (*(p))
static unsigned atomic_fetch_andnot(unsigned mask, unsigned *p) {
    unsigned old = *p; *p &= ~mask; return old;
}
static unsigned atomic_xchg(unsigned *p, unsigned v) {
    unsigned old = *p; *p = v; return old;
}
#define strscpy(dst, src, n) snprintf(dst, n, "%s", src)
#define ngpon_regs_safe(p) ((p)->safe && (p)->mac.hw_mode == 2)
#define BCM6856_PON_MODE_XGSPON 3
static inline bool pon_mode_is_ngpon(unsigned mode) {
    return mode == BCM6856_PON_MODE_XGPON || mode == BCM6856_PON_MODE_XGSPON;
}
#define gpon_regs_safe(p) ((p)->safe && (p)->mac.hw_mode == 1)
#define ngpon_set_tx_enable(p, on) do { if (on) abort(); (p)->writes++; } while (0)
#define gpon_set_tx_enable(p, on, rng) ngpon_set_tx_enable(p, on)
#define bcm6856_pon_bob_force_laser_off(p) ((p)->off = true)
#define bcm6856_pon_sync_laser_gate_locked(p) ((void)0)
#define bcm6856_pon_apply_carrier_locked(p, up, speed) ((void)0)
#define bcm6856_pon_log_event(p, ...) ((p)->logs++)
#define ngpon_rx_ploam_xgpon(p, d, n) ((p)->dispatched++)
#define ngpon_rx_ploam_gpon(p, d, n) ((p)->dispatched++)
static int bcm6856_pon_bob_set_tx_allow(struct bcm6856_pon_dev *p, bool allow) {
    p->enable_requests += allow;
    p->off = !allow;
    if (p->inject) p->mac_irq_pending |= MAC_IRQ_NGPON_ROGUE | NGPON_TX_IRQ1_ROG_LEN;
    return 0;
}
''' + helper + rx + r'''
static int request(struct bcm6856_pon_dev *pon, bool allow) {
    int ret;
    ''' + action + r'''
    return ret;
}
static void stop(struct bcm6856_pon_dev *pon) {
    pon->safe = false;
    ''' + tail + r'''
}
static void check_latch(void) {
    for (unsigned mode=1; mode<=2; mode++) {
        const unsigned f = mode == 2 ? MAC_IRQ_NGPON_ROGUE | NGPON_TX_IRQ1_ROG_DIF :
                                       MAC_IRQ_GPON_ROGUE | GPON_TX_IRQ2_ROG_LVL;
        struct bcm6856_pon_dev p = {.safe=true, .mac.hw_mode=mode};
        u8 msg[40] = {0};
        unsigned ordinary = MAC_IRQ_NGPON_RX_SYNC | MAC_IRQ_PLOAM_RX;
        p.mac_irq_pending = ordinary;
        bcm6856_pon_ngpon_rx_ploam(&p,msg,sizeof(msg));
        if (p.dispatched!=1 || p.mac_irq_pending!=ordinary || p.logs) abort();
        p.mac_irq_pending |= f;
        bcm6856_pon_ngpon_rx_ploam(&p,msg,sizeof(msg));
        if (p.dispatched!=1 || !p.off || !p.bob.rogue_latched ||
            p.mac_irq_pending!=ordinary || p.logs!=1 || p.writes!=1) abort();
        msg[mode]=6;
        bcm6856_pon_ngpon_rx_ploam(&p,msg,1);
        if (p.dispatched!=1) abort();
        bcm6856_pon_ngpon_rx_ploam(&p,msg,sizeof(msg));
        if (p.dispatched!=2 || request(&p,true)!=-EPERM || p.enable_requests) abort();
        if (request(&p,false) || !p.off) abort();
        stop(&p);
        if (p.logs!=1 || p.safety_trips!=1 || p.mac_irq_pending) abort();
        p=(struct bcm6856_pon_dev){.safe=true,.mac.hw_mode=mode,.mac_irq_pending=f|ordinary};
        stop(&p);
        if (p.writes || p.logs!=1 || !p.off || !p.bob.rogue_latched || p.mac_irq_pending) abort();
        if (!bcm6856_pon_take_tx_fault_locked(&p) || p.logs!=1) abort();
        p=(struct bcm6856_pon_dev){.safe=true,.mac.hw_mode=mode,.mac_irq_pending=f};
        if (request(&p,true)!=-EPERM || p.enable_requests || !p.off || p.logs!=1) abort();
    }
    struct bcm6856_pon_dev t = {.inject=true};
    if (request(&t,true)!=-EPERM || !t.off || t.logs!=1 || t.enable_requests!=1) abort();
    if (request(&t,true)!=-EPERM || t.enable_requests!=1 || !t.bob.rogue_latched) abort();
}
'''


def harness(bob, ngpon, main):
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
typedef uint16_t u16;
#define FH_BOB_MAGIC_LEN 16U
enum bcm6856_bob_cal_fmt { BCM6856_CAL_FMT_NONE=0, BCM6856_CAL_FMT_GN28L97B_ASCII=1, BCM6856_CAL_FMT_FH_BINARY=2 };
#define BIT(n) (1U << (n))
#define GN28L97B_CAL_HDR_LEN 20
#define GN28L97B_NUM_PAGES 5
#define GN28L97B_PAGE_SIZE 128
struct bcm6856_bob_cal {
    u8 table_00[128], table_80[128], table_81[128], table_82[128], table_83[128];
    enum bcm6856_bob_cal_fmt fmt;
};
static int parse_fh_bob_cal_blob(const u8 *r, size_t n, struct bcm6856_bob_cal *c,
                                  u32 *o, bool p) { (void)r;(void)n;(void)c;(void)o;(void)p; return -EINVAL; }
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
''' + parser + "\n" + flags + "\n" + latch_test(main, ngpon) + r'''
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
    check_latch();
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
    main = (kmod / "bcm6856_pon_main.c").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        cfile, exe, data = folder/"test.c", folder/"test", folder/"cases"
        cfile.write_text(harness(bob, ngpon, main), encoding="utf-8")
        data.write_bytes(b"".join(bytes([valid]) + blob.ljust(8192, b"\xff")
                                  for valid, blob in fixtures()))
        subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", str(cfile), "-o", str(exe)], check=True)
        subprocess.run([str(exe), str(data)], check=True)
        print("[OK] 校准解析、16 组中断组合、停机锁存和发射请求时序测试通过")


if __name__ == "__main__":
    verify(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("openwrt/feeds/bcm685xx/bcm6856-pon/kmod"))
