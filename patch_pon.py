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
main_path.write_text(main, encoding="utf-8")
print("[OK] Patched bcm6856_pon_main.c (auto_probe_step trigger condition)")
