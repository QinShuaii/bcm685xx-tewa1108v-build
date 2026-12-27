#!/usr/bin/env python3
"""
Patch crysister/bcm685xx-uboot for TEWA-1108V:
1. Repack net/lwip/httpd-page.html as plain uncompressed UTF-8 HTML (fixes the
   1-byte truncated gzip stream that causes ERR_CONTENT_DECODING_FAILED blank page).
2. Add cold-boot diagnostic reason (tewa_boot_diag) exposed via /api/device
   and ensure loadaddr defaults to >= 0x08000000 when booting FIT owrt.
"""
from pathlib import Path

# 1. Repack httpd-page.html as plain UTF-8 HTML
src = Path("net/lwip/httpd-page-src.html").read_bytes()
head = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: text/html; charset=utf-8\r\n"
    "Cache-Control: no-store\r\n"
    "Connection: close\r\n"
    f"Content-Length: {len(src)}\r\n\r\n"
).encode("ascii")
Path("net/lwip/httpd-page.html").write_bytes(head + src)
print(f"[OK] Packed plain UTF-8 httpd-page.html: header={len(head)} B, body={len(src)} B")

# 2. Patch bcm685xx_boot.c with diagnostic tracking + safe loadaddr
bp = Path("board/broadcom/bcmbca/bcm685xx_boot.c")
bs = bp.read_text(encoding="utf-8")

diag_decl = (
    'static char tewa_boot_diag_buf[192] = "cold-or-direct";\n\n'
    'const char *tewa_boot_diag(void)\n'
    '{\n'
    '\treturn tewa_boot_diag_buf;\n'
    '}\n\n'
    'static void tewa_set_diag(const char *fmt, ...)\n'
    '{\n'
    '\tva_list ap;\n'
    '\tva_start(ap, fmt);\n'
    '\tvsnprintf(tewa_boot_diag_buf, sizeof(tewa_boot_diag_buf), fmt, ap);\n'
    '\tva_end(ap);\n'
    '\tprintf("TEWA boot diag: %s\\n", tewa_boot_diag_buf);\n'
    '}\n'
)

if "tewa_boot_diag_buf" not in bs:
    assert "#include <linux/string.h>" in bs
    bs = bs.replace(
        "#include <linux/string.h>",
        "#include <linux/string.h>\n#include <stdarg.h>",
        1,
    )
    assert "static enum tewa_led_state tewa_led_cur = TEWA_LED_OFF;" in bs
    bs = bs.replace(
        "static enum tewa_led_state tewa_led_cur = TEWA_LED_OFF;",
        diag_decl + "\nstatic enum tewa_led_state tewa_led_cur = TEWA_LED_OFF;",
        1,
    )

# Safe loadaddr + step-by-step error diagnostics inside tewa_boot_openwrt()
replacements = [
    (
        '\tulong addr = env_get_ulong("loadaddr", 16, TEWA_DEFAULT_LOADADDR);\n'
        '\tphys_addr_t safe_end = min_t(phys_addr_t,\n'
        '\t\t\t\t     gd->ram_base + gd->ram_size,\n'
        '\t\t\t\t     gd->start_addr_sp);\n'
        '\tsize_t used_bytes = 0;\n'
        '\tvoid *buf;\n'
        '\tint ret;\n\n'
        '\tret = tewa_ubi_attach_image();\n'
        '\tif (ret) {\n'
        '\t\tprintf("UBI attach \'%s\' failed (%d).\\n", TEWA_UBI_PART, ret);\n'
        '\t\treturn ret;\n'
        '\t}\n\n'
        '\tif (!ubi_volume_exists(TEWA_VOL_OWRT)) {\n'
        '\t\tprintf("OpenWrt volume \'%s\' does not exist.\\n", TEWA_VOL_OWRT);\n'
        '\t\treturn -ENOENT;\n'
        '\t}\n\n'
        '\tret = ubi_volume_get_size(TEWA_VOL_OWRT, &used_bytes, NULL);\n'
        '\tif (ret || !used_bytes) {\n'
        '\t\tprintf("Cannot determine size of volume \'%s\' (%d).\\n",\n'
        '\t\t       TEWA_VOL_OWRT, ret);\n'
        '\t\treturn ret ? tewa_ubi_norm_err(ret) : -ENOENT;\n'
        '\t}\n\n'
        '\tif (addr < TEWA_UPLOAD_MIN_ADDR ||\n'
        '\t    (phys_addr_t)addr + used_bytes < (phys_addr_t)addr ||\n'
        '\t    (phys_addr_t)addr + used_bytes > safe_end) {\n'
        '\t\tprintf("Volume \'%s\' (%zu bytes) does not fit at loadaddr 0x%lx.\\n",\n'
        '\t\t       TEWA_VOL_OWRT, used_bytes, addr);\n'
        '\t\treturn -ENOMEM;\n'
        '\t}\n\n'
        '\tbuf = map_sysmem(addr, used_bytes);\n'
        '\tret = ubi_volume_read((char *)TEWA_VOL_OWRT, (char *)buf, 0,\n'
        '\t\t\t      used_bytes);\n'
        '\tif (ret) {\n'
        '\t\tunmap_sysmem(buf);\n'
        '\t\tprintf("Failed to read \'%s\' (%d).\\n", TEWA_VOL_OWRT, ret);\n'
        '\t\treturn tewa_ubi_norm_err(ret);\n'
        '\t}\n\n'
        '\tret = fit_check_format(buf, used_bytes);\n'
        '\tunmap_sysmem(buf);\n'
        '\tif (ret) {\n'
        '\t\tprintf("Volume \'%s\' is not a valid FIT image (%d).\\n",\n'
        '\t\t       TEWA_VOL_OWRT, ret);\n'
        '\t\treturn -EINVAL;\n'
        '\t}\n\n'
        '\ttewa_led_apply(TEWA_LED_OFF);\n'
        '#if IS_ENABLED(CONFIG_DM_ETH) || IS_ENABLED(CONFIG_NET)\n'
        '\teth_halt();\n'
        '#endif\n'
        '\tprintf("Booting OpenWrt FIT from \'%s\' at 0x%lx (%zu bytes)...\\n",\n'
        '\t       TEWA_VOL_OWRT, addr, used_bytes);\n'
        '\tret = run_commandf("bootm 0x%lx", addr);\n'
        '\treturn ret ? -EIO : 0;',
        '\tulong addr = env_get_ulong("loadaddr", 16, TEWA_DEFAULT_LOADADDR);\n'
        '\tphys_addr_t safe_end = min_t(phys_addr_t,\n'
        '\t\t\t\t     gd->ram_base + gd->ram_size,\n'
        '\t\t\t\t     gd->start_addr_sp);\n'
        '\tsize_t used_bytes = 0;\n'
        '\tvoid *buf;\n'
        '\tint ret;\n\n'
        '\tif (addr < TEWA_DEFAULT_LOADADDR)\n'
        '\t\taddr = TEWA_DEFAULT_LOADADDR;\n\n'
        '\tret = tewa_ubi_attach_image();\n'
        '\tif (ret) {\n'
        '\t\ttewa_set_diag("owrt:ubi_attach=%d", ret);\n'
        '\t\tprintf("UBI attach \'%s\' failed (%d).\\n", TEWA_UBI_PART, ret);\n'
        '\t\treturn ret;\n'
        '\t}\n\n'
        '\tif (!ubi_volume_exists(TEWA_VOL_OWRT)) {\n'
        '\t\ttewa_set_diag("owrt:no_vol");\n'
        '\t\tprintf("OpenWrt volume \'%s\' does not exist.\\n", TEWA_VOL_OWRT);\n'
        '\t\treturn -ENOENT;\n'
        '\t}\n\n'
        '\tret = ubi_volume_get_size(TEWA_VOL_OWRT, &used_bytes, NULL);\n'
        '\tif (ret || !used_bytes) {\n'
        '\t\ttewa_set_diag("owrt:get_size=%d", ret);\n'
        '\t\tprintf("Cannot determine size of volume \'%s\' (%d).\\n",\n'
        '\t\t       TEWA_VOL_OWRT, ret);\n'
        '\t\treturn ret ? tewa_ubi_norm_err(ret) : -ENOENT;\n'
        '\t}\n\n'
        '\tif (addr < TEWA_UPLOAD_MIN_ADDR ||\n'
        '\t    (phys_addr_t)addr + used_bytes < (phys_addr_t)addr ||\n'
        '\t    (phys_addr_t)addr + used_bytes > safe_end) {\n'
        '\t\ttewa_set_diag("owrt:oom addr=0x%lx sz=%zu end=0x%llx", addr, used_bytes, (unsigned long long)safe_end);\n'
        '\t\tprintf("Volume \'%s\' (%zu bytes) does not fit at loadaddr 0x%lx.\\n",\n'
        '\t\t       TEWA_VOL_OWRT, used_bytes, addr);\n'
        '\t\treturn -ENOMEM;\n'
        '\t}\n\n'
        '\tbuf = map_sysmem(addr, used_bytes);\n'
        '\tret = ubi_volume_read((char *)TEWA_VOL_OWRT, (char *)buf, 0,\n'
        '\t\t\t      used_bytes);\n'
        '\tif (ret) {\n'
        '\t\tunmap_sysmem(buf);\n'
        '\t\ttewa_set_diag("owrt:ubi_read=%d", ret);\n'
        '\t\tprintf("Failed to read \'%s\' (%d).\\n", TEWA_VOL_OWRT, ret);\n'
        '\t\treturn tewa_ubi_norm_err(ret);\n'
        '\t}\n\n'
        '\tret = fit_check_format(buf, used_bytes);\n'
        '\tunmap_sysmem(buf);\n'
        '\tif (ret) {\n'
        '\t\ttewa_set_diag("owrt:bad_fit=%d", ret);\n'
        '\t\tprintf("Volume \'%s\' is not a valid FIT image (%d).\\n",\n'
        '\t\t       TEWA_VOL_OWRT, ret);\n'
        '\t\treturn -EINVAL;\n'
        '\t}\n\n'
        '\ttewa_led_apply(TEWA_LED_OFF);\n'
        '#if IS_ENABLED(CONFIG_DM_ETH) || IS_ENABLED(CONFIG_NET)\n'
        '\teth_halt();\n'
        '#endif\n'
        '\tprintf("Booting OpenWrt FIT from \'%s\' at 0x%lx (%zu bytes)...\\n",\n'
        '\t       TEWA_VOL_OWRT, addr, used_bytes);\n'
        '\tret = run_commandf("bootm 0x%lx", addr);\n'
        '\tif (ret)\n'
        '\t\ttewa_set_diag("owrt:bootm=%d addr=0x%lx", ret, addr);\n'
        '\treturn ret ? -EIO : 0;',
    ),
    (
        'void board_autoboot_fail(void)\n'
        '{\n'
        '\tputs("Autoboot failed -> entering TEWA Web Recovery\\n");\n'
        '\ttewa_run_recovery();\n'
        '}',
        'void board_autoboot_fail(void)\n'
        '{\n'
        '\ttewa_set_diag("autoboot_fail");\n'
        '\tputs("Autoboot failed -> entering TEWA Web Recovery\\n");\n'
        '\ttewa_run_recovery();\n'
        '}',
    ),
    (
        '\t\tprintf("Reset button detected (GPIO82=%d, raw=0x%08x, latched=%d) -> entering TEWA Web Recovery\\n",\n'
        '\t\t       (raw & BIT(TEWA_GPIO_BTN_RESET % 32)) ? 1 : 0,\n'
        '\t\t       raw, was_latched ? 1 : 0);',
        '\t\ttewa_set_diag("reset_btn gpio82=%d raw=0x%08x latched=%d",\n'
        '\t\t\t      (raw & BIT(TEWA_GPIO_BTN_RESET % 32)) ? 1 : 0,\n'
        '\t\t\t      raw, was_latched ? 1 : 0);\n'
        '\t\tprintf("Reset button detected (GPIO82=%d, raw=0x%08x, latched=%d) -> entering TEWA Web Recovery\\n",\n'
        '\t\t       (raw & BIT(TEWA_GPIO_BTN_RESET % 32)) ? 1 : 0,\n'
        '\t\t       raw, was_latched ? 1 : 0);',
    ),
    (
        '\treturn tewa_run_recovery() ? CMD_RET_FAILURE : CMD_RET_SUCCESS;\n'
        '}',
        '\ttewa_set_diag("default_target=%s", target);\n'
        '\treturn tewa_run_recovery() ? CMD_RET_FAILURE : CMD_RET_SUCCESS;\n'
        '}',
    ),
]
for old, new in replacements:
    assert old in bs, f"Pattern not found in bcm685xx_boot.c:\n{old[:120]}"
    bs = bs.replace(old, new, 1)

bp.write_text(bs, encoding="utf-8")
print("[OK] Patched board/broadcom/bcmbca/bcm685xx_boot.c")

# 3. Expose tewa_boot_diag() in bcm685xx_recovery.h & bcm685xx_httpd.c
hp = Path("board/broadcom/bcmbca/bcm685xx_recovery.h")
hs = hp.read_text(encoding="utf-8")
if "tewa_boot_diag" not in hs:
    assert "int tewa_run_recovery(void);" in hs
    hs = hs.replace("int tewa_run_recovery(void);", "int tewa_run_recovery(void);\nconst char *tewa_boot_diag(void);", 1)
    hp.write_text(hs, encoding="utf-8")

cp = Path("board/broadcom/bcmbca/bcm685xx_httpd.c")
cs = cp.read_text(encoding="utf-8")
if "last_boot_diag" not in cs:
    needle = 'json_printf(json, ",\\"project_version\\":");'
    assert needle in cs
    cs = cs.replace(
        needle,
        'json_printf(json, ",\\"last_boot_diag\\":"); json_string(json, tewa_boot_diag());\n\t' + needle,
        1,
    )
    cp.write_text(cs, encoding="utf-8")
print("[OK] Exposed last_boot_diag in /api/device")
