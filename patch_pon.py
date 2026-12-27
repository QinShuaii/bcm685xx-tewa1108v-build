#!/usr/bin/env python3
"""
Patch crysister/bcm685xx-packages bcm6856-pon kernel driver for TEWA-1108V (GN28L97B):
1. bcm6856_pon_bob.c: Read Semtech GN28L97B live RX_LOS status from Page 0x80[0xA6]
   (0x00=lit, 0x01=dark) instead of A2h[0x6E] bit 1, and avoid false los_dark_fiber
   lockouts on TEWA-1108V GPIO 8 when Page 0x80[0xA6]=0 and rx_power >= 0.5 uW.
   Preserve fail-safe LOS when I2C fails, Page 0x80 is unreadable, or fiber is dark.
2. bcm6856_pon_serdes.c: Align auto_probe_step() optical-present gate with bob->los
   and Page 0x80 validity.
3. bcm6856_pon_main.c: Fix inverted auto_probe_step() trigger condition
   (!serdes_pll_lock -> active_mode == OFF) so AUTO mode actually runs passive
   wantypedet when Eagle ONU10G PLL is locked.
4. bcm6856_pon_ngpon.c: Align NGPON_RX PLOAM broadcast filter registers with
   stock ngponstack.ko so 0x3FE PLOAMs (Burst_Profile in O2) are not dropped:
   - NGPON_RX_PLOAM_TRFC(0) (+0x0090) = 0x400 (ONU-ID 0x000, FILT_EN=1)
   - NGPON_RX_PLOAM_TRFC(1) (+0x0094) = 0x7FE (ONU-ID 0x3FE, FILT_EN=1)
   - NGPON_RX_PLOAM_BCST    (+0x0098) = 0x7FF (ONU-ID 0x3FF, FILT_EN=1)
   - NGPON_RX_PLP2_BCST(0..1) (+0x00a8/+0x00ac) = 0 (NG-PON2 only)
5. bcm6856_pon_main.c: Expose NGPON_RX PONID/SFC/PLOAM-filter/PLP PM registers
   in /sys/kernel/debug/bcm6856_pon/regs for PLOAM reception diagnostics.
"""
import sys
from pathlib import Path

KMOD = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("openwrt/feeds/bcm685xx/bcm6856-pon/kmod")
assert KMOD.is_dir(), f"Missing {KMOD}"

# 1. Patch bcm6856_pon_bob.c
bob_path = KMOD / "bcm6856_pon_bob.c"
bob = bob_path.read_text(encoding="utf-8")

old_poll = """\tbob->soft_tx_disable = !!(bob->status_reg & GN28L97B_STATUS_SOFT_TX_DIS);
\tbob->tx_fault = !!(bob->status_reg & GN28L97B_STATUS_TX_FAULT);
\tbob->rx_los_i2c = !!(bob->status_reg & GN28L97B_STATUS_RX_LOS);

\t/* Read page 0x80[0x80..0x8F] for rogue latch status/inhibit */
\tbob->p80_valid = false;
\tif (!bob_i2c_write_u8(pon, GN28L97B_REG_PAGE_SEL, 0x80) &&
\t    !bob_i2c_read(pon, 0x80, p80, sizeof(p80))) {
\t\tmemcpy(bob->p80_raw, p80, sizeof(p80));
\t\tbob->p80_ctrl_reg = p80[GN28L97B_P80_REG_CTRL - 0x80];
\t\tbob->p80_status_reg = p80[GN28L97B_P80_REG_STATUS - 0x80];
\t\tbob->rogue_latch_inhibit = !!(bob->p80_ctrl_reg & GN28L97B_P80_ROGUE_INHIBIT);
\t\tbob->p80_valid = true;
\t}
\t(void)bob_i2c_write_u8(pon, GN28L97B_REG_PAGE_SEL, 0x00);

\t/*
\t * Combined LOS: dark fiber if GPIO 8 == 1 OR rx_power == 0 OR I2C RX_LOS == 1.
\t * Rogue ONU: detect unexpected continuous laser burst / TX while unarmed,
\t * OR hardware GN28L97B Page 0x80 fault/rogue latch when armed.
\t */
\tbob->los = bob->los_gpio || (bob->rx_power_0p1uw == 0) || bob->rx_los_i2c;"""

new_poll = """\tbob->soft_tx_disable = !!(bob->status_reg & GN28L97B_STATUS_SOFT_TX_DIS);
\tbob->tx_fault = !!(bob->status_reg & GN28L97B_STATUS_TX_FAULT);
\tbob->rx_los_i2c = true;

\t/* Read page 0x80[0x80..0x8F] for rogue latch and [0xA6] for live RX_LOS */
\tbob->p80_valid = false;
\tif (!bob_i2c_write_u8(pon, GN28L97B_REG_PAGE_SEL, 0x80) &&
\t    !bob_i2c_read(pon, 0x80, p80, sizeof(p80))) {
\t\tu8 p80_a6 = 0x01U;

\t\tmemcpy(bob->p80_raw, p80, sizeof(p80));
\t\tbob->p80_ctrl_reg = p80[GN28L97B_P80_REG_CTRL - 0x80];
\t\tbob->p80_status_reg = p80[GN28L97B_P80_REG_STATUS - 0x80];
\t\tbob->rogue_latch_inhibit = !!(bob->p80_ctrl_reg & GN28L97B_P80_ROGUE_INHIBIT);
\t\tif (!bob_i2c_read_u8(pon, 0xa6, &p80_a6)) {
\t\t\t/* Semtech GN28L97B live RX_LOS: Page 0x80[0xA6] (0x00=lit, 0x01=dark) */
\t\t\tbob->rx_los_i2c = !!(p80_a6 & 0x01U);
\t\t} else {
\t\t\tbob->rx_los_i2c = !!(bob->status_reg & GN28L97B_STATUS_RX_LOS);
\t\t}
\t\tbob->p80_valid = true;
\t} else {
\t\tbob->rx_los_i2c = !!(bob->status_reg & GN28L97B_STATUS_RX_LOS);
\t}
\t(void)bob_i2c_write_u8(pon, GN28L97B_REG_PAGE_SEL, 0x00);

\t/*
\t * Combined LOS: trust Semtech GN28L97B Page 0x80[0xA6] live RX_LOS and
\t * DDM rx_power (LoWarn = 0.5 uW / -33 dBm). On TEWA-1108V, GPIO 8 reads
\t * HIGH (1) while actively receiving 1577 nm light with Page 0x80[0xA6]=0,
\t * so fall back to los_gpio when Page 0x80 I2C read is unavailable.
\t */
\tbob->los = !bob->present || bob->rx_los_i2c ||
\t\t   (bob->rx_power_0p1uw < 5U) ||
\t\t   (!bob->p80_valid && bob->los_gpio);"""

old_interlock = "\tif (pon->bob.los || pon->bob.los_gpio || pon->bob.rx_power_0p1uw == 0) {"
new_interlock = "\tif (pon->bob.los || (!pon->bob.p80_valid && pon->bob.los_gpio) ||\n\t    pon->bob.rx_power_0p1uw < 5U) {"

assert old_poll in bob, "poll_ddm block not found in bcm6856_pon_bob.c"
assert old_interlock in bob, "interlock los check not found in bcm6856_pon_bob.c"
bob = bob.replace(old_poll, new_poll, 1).replace(old_interlock, new_interlock, 1)
bob_path.write_text(bob, encoding="utf-8")
print("[OK] Patched bcm6856_pon_bob.c (GN28L97B Page 0x80[0xA6] RX_LOS + TEWA-1108V los_gpio guard)")

# 2. Patch bcm6856_pon_serdes.c
serdes_path = KMOD / "bcm6856_pon_serdes.c"
serdes = serdes_path.read_text(encoding="utf-8")
old_serdes = "\tif (pon->bob.los || pon->bob.los_gpio || pon->bob.rx_power_0p1uw == 0)"
new_serdes = "\tif (pon->bob.los || (!pon->bob.p80_valid && pon->bob.los_gpio) ||\n\t    pon->bob.rx_power_0p1uw < 5U)"
assert old_serdes in serdes, "los gate not found in bcm6856_pon_serdes.c"
serdes = serdes.replace(old_serdes, new_serdes, 1)
serdes_path.write_text(serdes, encoding="utf-8")
print("[OK] Patched bcm6856_pon_serdes.c (auto_probe_step optical gate)")

# 3. Patch bcm6856_pon_main.c
main_path = KMOD / "bcm6856_pon_main.c"
main = main_path.read_text(encoding="utf-8")
old_main = """\t/* Optical carrier present: step AUTO passive RX probe if PLL unlocked */
\tif (pon->mode == BCM6856_PON_MODE_AUTO && !pon->serdes.serdes_pll_lock)
\t\tbcm6856_pon_serdes_auto_probe_step(pon);"""
new_main = """\t/* Optical carrier present: step AUTO passive RX probe until locked */
\tif (pon->mode == BCM6856_PON_MODE_AUTO &&
\t    pon->active_mode == BCM6856_PON_MODE_OFF)
\t\tbcm6856_pon_serdes_auto_probe_step(pon);"""
assert old_main in main, "auto_probe_step trigger not found in bcm6856_pon_main.c"
main = main.replace(old_main, new_main, 1)

# 5. Patch bcm6856_pon_main.c: add NGPON_RX PLOAM/SFC/PONID/PLP diagnostics in debugfs regs
old_dbg_ngpon = """\t\t} else if (pon->mac.hw_mode == BCM6856_PON_MODE_XGPON && pon->ngpon) {
\t\t\tseq_printf(s, "  NGPON    (0x82db4000): %08x %08x %08x %08x\\n",
\t\t\t\t   readl(pon->ngpon + 0x0), readl(pon->ngpon + 0x4),
\t\t\t\t   readl(pon->ngpon + 0x8), readl(pon->ngpon + 0xc));"""
new_dbg_ngpon = """\t\t} else if (pon->mac.hw_mode == BCM6856_PON_MODE_XGPON && pon->ngpon) {
\t\t\tseq_printf(s, "  NGPON    (0x82db4000): %08x %08x %08x %08x\\n",
\t\t\t\t   readl(pon->ngpon + 0x0), readl(pon->ngpon + 0x4),
\t\t\t\t   readl(pon->ngpon + 0x8), readl(pon->ngpon + 0xc));
\t\t\tseq_printf(s, "  NGPON_SYNC (+0x020..+0x02c): PONID_MS=%08x PONID_LS=%08x SFC_MS=%08x SFC_LS=%08x\\n",
\t\t\t\t   readl(pon->ngpon + 0x20), readl(pon->ngpon + 0x24),
\t\t\t\t   readl(pon->ngpon + 0x28), readl(pon->ngpon + 0x2c));
\t\t\tseq_printf(s, "  NGPON_PLOAM (+0x090..+0x0ac): TRFC0=%08x TRFC1=%08x BCST=%08x GENCFG=%08x PLP2_0=%08x PLP2_1=%08x\\n",
\t\t\t\t   readl(pon->ngpon + 0x90), readl(pon->ngpon + 0x94),
\t\t\t\t   readl(pon->ngpon + 0x98), readl(pon->ngpon + 0x9c),
\t\t\t\t   readl(pon->ngpon + 0xa8), readl(pon->ngpon + 0xac));
\t\t\tseq_printf(s, "  NGPON_PLOAM_PM (+0x103c..+0x1040): PLP_VALID_BCST=%08x PLP_MIC_ERR=%08x\\n",
\t\t\t\t   readl(pon->ngpon + 0x103c), readl(pon->ngpon + 0x1040));"""
assert old_dbg_ngpon in main, "dbg_regs_show NGPON block not found in bcm6856_pon_main.c"
main = main.replace(old_dbg_ngpon, new_dbg_ngpon, 1)
main_path.write_text(main, encoding="utf-8")
print("[OK] Patched bcm6856_pon_main.c (auto_probe_step trigger + NGPON_RX PLOAM debugfs)")

# 4. Patch bcm6856_pon_ngpon.c: align NGPON_RX PLOAM filter registers with stock ngponstack.ko
ngpon_path = KMOD / "bcm6856_pon_ngpon.c"
ngpon = ngpon_path.read_text(encoding="utf-8")
old_ploam_filt = """\t/* 6. Enable broadcast PLOAM filters: 0x3FF (XG-PON1) & 0x3FE (Combo) */
\twritel(0U, pon->ngpon + NGPON_RX_PLOAM_TRFC(0));
\twritel(0U, pon->ngpon + NGPON_RX_PLOAM_TRFC(1));
\twritel(NGPON_RX_PLOAM_FILT_EN | 0x3ffU,
\t       pon->ngpon + NGPON_RX_PLOAM_BCST);
\twritel(NGPON_RX_PLOAM_FILT_EN | 0x3feU,
\t       pon->ngpon + NGPON_RX_PLP2_BCST(0));
\twritel(0U, pon->ngpon + NGPON_RX_PLP2_BCST(1));
\twritel(NGPON_RX_PLOAM_GLOBAL_EN, pon->ngpon + NGPON_RX_PLOAM_GENCFG);"""
new_ploam_filt = """\t/*
\t * 6. Enable broadcast PLOAM filters matching stock ngponstack.ko
\t *    (sm_o1_1_ds_frame_sync_event / ngpon_link_activate / ngpon_link_reset):
\t *      PLOAM_TRFC(0) (+0x90) = 0x400 (ONU-ID 0x000, FILT_EN=1)
\t *      PLOAM_TRFC(1) (+0x94) = 0x7FE (ONU-ID 0x3FE, FILT_EN=1)
\t *      PLOAM_BCST    (+0x98) = 0x7FF (ONU-ID 0x3FF, FILT_EN=1)
\t *      PLOAM_GENCFG  (+0x9c) = 1 (PLOAM_FILT_EN)
\t *    PLP2_BCST(0..1) (+0xa8/+0xac) are NG-PON2-only; keep cleared.
\t */
\twritel(NGPON_RX_PLOAM_FILT_EN, pon->ngpon + NGPON_RX_PLOAM_TRFC(0));
\twritel(NGPON_RX_PLOAM_FILT_EN | 0x3feU, pon->ngpon + NGPON_RX_PLOAM_TRFC(1));
\twritel(NGPON_RX_PLOAM_FILT_EN | 0x3ffU, pon->ngpon + NGPON_RX_PLOAM_BCST);
\twritel(0U, pon->ngpon + NGPON_RX_PLP2_BCST(0));
\twritel(0U, pon->ngpon + NGPON_RX_PLP2_BCST(1));
\twritel(NGPON_RX_PLOAM_GLOBAL_EN, pon->ngpon + NGPON_RX_PLOAM_GENCFG);"""
assert old_ploam_filt in ngpon, "PLOAM filter block not found in bcm6856_pon_ngpon.c"
ngpon = ngpon.replace(old_ploam_filt, new_ploam_filt, 1)
ngpon_path.write_text(ngpon, encoding="utf-8")
print("[OK] Patched bcm6856_pon_ngpon.c (NGPON_RX PLOAM_TRFC(1)=0x7FE, PLP2_BCST(0)=0)")
