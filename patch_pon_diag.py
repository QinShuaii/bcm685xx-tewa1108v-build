"""兼容天翼原厂校准头，并保留 PON 发射保护的具体中断来源。"""
import re


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise RuntimeError(f"上游 PON 代码变化，需重新核对 {old!r}")
    return text.replace(old, new, 1)


def patch_cal_header(source):
    # 原厂主表省略了一个前导零，负载仍从第 20 字节开始。
    # 只接受已观察到的两种头部形式，拒绝符号、非十六进制及缺少结束符。
    old = r'''	/* Header: "<crc=0xXXXXXXXX>" in bytes 0..15, NUL padding in 16..19 */
	if (memcmp(raw, "<crc=0x", 7) != 0 || raw[15] != '>')
		return -EINVAL;

	memcpy(hdr_hex, raw + 7, 8);
	hdr_hex[8] = '\0';'''
    new = r'''	/* 固定 20 字节校准头，兼容 7 位和 8 位十六进制 CRC。 */
	if (memcmp(raw, "<crc=0x", 7))
		return -EINVAL;
	if (raw[14] == '>' && raw[15] == '\0') {
		hdr_hex[0] = '0';
		memcpy(hdr_hex + 1, raw + 7, 7);
	} else if (raw[15] == '>') {
		memcpy(hdr_hex, raw + 7, 8);
	} else {
		return -EINVAL;
	}
	for (pos = 0; pos < 8; pos++)
		if (hex_to_bin(hdr_hex[pos]) < 0)
			return -EINVAL;
	hdr_hex[8] = '\0';'''
    return replace_once(source, old, new)


def patch_rogue_irq(source):
    # 保留已读取的中断原因位。先执行原有硬件关断，合并到同一次 atomic_or，
    # 仅在工作队列中记录。禁止额外读清寄存器或延迟紧急关断。
    flags = re.findall(r"^#define MAC_IRQ_\w+\s+BIT\((\d+)\)", source, re.M)
    if sorted(map(int, flags)) != list(range(8)) or source.count("#define MAC_IRQ_") != 8:
        raise RuntimeError("复核 PON 待处理事件位是否冲突")
    masks = {"NGPON_TX_IRQ1_ROG_DIF": 12, "NGPON_TX_IRQ1_ROG_LEN": 13,
             "GPON_TX_IRQ2_ROG_LVL": 23, "GPON_TX_IRQ2_ROG_DIF": 24}
    for name, bit in masks.items():
        if not re.search(rf"^#define {name}\s+BIT\({bit}\)$", source, re.M):
            raise RuntimeError(f"复核 {name} 的中断位")
    source = replace_once(source, "pending |= MAC_IRQ_NGPON_ROGUE;",
                          """pending |= MAC_IRQ_NGPON_ROGUE |
				(ism & (NGPON_TX_IRQ1_ROG_DIF | NGPON_TX_IRQ1_ROG_LEN));""")
    source = replace_once(source, "pending |= MAC_IRQ_GPON_ROGUE;",
                          """pending |= MAC_IRQ_GPON_ROGUE |
				(isr2 & (GPON_TX_IRQ2_ROG_LVL | GPON_TX_IRQ2_ROG_DIF));""")
    return replace_once(source, '"ROG_DIF/ROG_LEN HW trip — laser forced OFF");',
                        '''"TX forced OFF: X_DIF=%d X_LEN=%d G_LVL=%d G_DIF=%d",
				      !!(pending & NGPON_TX_IRQ1_ROG_DIF),
				      !!(pending & NGPON_TX_IRQ1_ROG_LEN),
				      !!(pending & GPON_TX_IRQ2_ROG_LVL),
				      !!(pending & GPON_TX_IRQ2_ROG_DIF));''')
