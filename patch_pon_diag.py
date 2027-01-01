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


def patch_irq_latch(ngpon, main, header):
    """关断后优先锁存故障。普通事件保持原处理顺序，停机也不能丢失已上报的保护位。"""
    start = "\t/* 1. Highest priority: Hardware Rogue-ONU emergency laser shutdown */"
    end = "\t/* 2. Drain asynchronous PLOAM RX FIFO fed by XRDP NAPI softirq */"
    if ngpon.count(start) != 1 or ngpon.count(end) != 1:
        raise RuntimeError("复核原驱动保护处理路径")
    block = ngpon[ngpon.index(start):ngpon.index(end)]
    if not all(s in block for s in ("rogue_latched = true", "TX forced OFF: ",
                                    "bcm6856_pon_bob_force_laser_off(pon)",
                                    "pon->safety_trips++")):
        raise RuntimeError("上游关断或锁存代码变动")
    # 复用原驱动全部关断动作及寄存器安全检查。保留硬中断代码不变。
    helper = r'''/* 调用者持有 pon->lock。每一批保护位只锁存和记录一次。 */
static void tewa_latch_tx_fault_locked(struct bcm6856_pon_dev *pon, u32 pending)
{
''' + block.rstrip() + r'''
}

/* 只取保护位。普通同步、收包等事件留给原处理函数。 */
bool bcm6856_pon_take_tx_fault_locked(struct bcm6856_pon_dev *pon)
{
	const u32 faults = MAC_IRQ_NGPON_ROGUE | MAC_IRQ_GPON_ROGUE;
	const u32 mask = faults | NGPON_TX_IRQ1_ROG_DIF | NGPON_TX_IRQ1_ROG_LEN |
			 GPON_TX_IRQ2_ROG_LVL | GPON_TX_IRQ2_ROG_DIF;
	u32 pending;

	if ((u32)atomic_read(&pon->mac_irq_pending) & faults) {
		pending = (u32)atomic_fetch_andnot((int)mask, &pon->mac_irq_pending);
		tewa_latch_tx_fault_locked(pon, pending);
	}
	return pon->bob.rogue_latched;
}

'''
    # 工作项已取走整批事件时，照常处理其中的保护位，避免与前置检查之间的空窗。
    ngpon = replace_once(ngpon, block, "\ttewa_latch_tx_fault_locked(pon, pending);\n\n")
    stop = "void bcm6856_pon_ngpon_stop(struct bcm6856_pon_dev *pon)\n"
    ngpon = replace_once(ngpon, stop, helper + stop)
    clear = "\tatomic_set(&pon->mac_irq_pending, 0);"
    if not (ngpon.index(stop) < ngpon.index("synchronize_irq(pon->irq_gpon_tx);") <
            ngpon.index(clear)) or ngpon.count("atomic_xchg(&pon->mac_irq_pending, 0)") != 1:
        raise RuntimeError("上游中断同步或停机顺序已变化")
    ngpon = replace_once(ngpon, clear, """	/* IRQ 已同步。保留之前的保护事件，丢弃失效的普通消息。 */
	tewa_latch_tx_fault_locked(pon, (u32)atomic_xchg(&pon->mac_irq_pending, 0));""")
    proto = "void bcm6856_pon_ngpon_irq_work(struct bcm6856_pon_dev *pon);"
    header = replace_once(header, proto,
                          "bool bcm6856_pon_take_tx_fault_locked(struct bcm6856_pon_dev *pon);\n" + proto)
    anchor = "\t/* 1. Drain downstream PLOAM frames from XRDP NAPI softirq FIFO */"
    main = replace_once(main, anchor, """	/* 优先锁存保护，再按原顺序处理接收队列。 */
	bcm6856_pon_take_tx_fault_locked(pon);

""" + anchor)
    # 两个接收队列都进入同一个 PLOAM 分发器。已锁存时只允许紧急控制类消息继续走原解析。
    # 上游 7d1ccb3 把分发改为 pon_mode_is_ngpon()，并补充了 GPON 分支。
    rx = """\tif (!pon || !data || !len)
\t\treturn;

\tif (pon_mode_is_ngpon(pon->mac.hw_mode))
\t\tngpon_rx_ploam_xgpon(pon, data, len);
\telse if (pon->mac.hw_mode == BCM6856_PON_MODE_GPON)
\t\tngpon_rx_ploam_gpon(pon, data, len);"""
    ngpon = replace_once(ngpon, rx, """\tif (!pon || !data || !len)
\t\treturn;

\tif (bcm6856_pon_take_tx_fault_locked(pon)) {
\t\tif (pon_mode_is_ngpon(pon->mac.hw_mode) &&
\t\t    (len < 40U || data[2] != XGPON_PLOAMD_DISABLE_SN))
\t\t\treturn;
\t\tif (pon->mac.hw_mode == BCM6856_PON_MODE_GPON &&
\t\t    (len < 12U || data[1] != GPON_PLOAMD_DISABLE_SN))
\t\t\treturn;
\t}

\tif (pon_mode_is_ngpon(pon->mac.hw_mode))
\t\tngpon_rx_ploam_xgpon(pon, data, len);
\telse if (pon->mac.hw_mode == BCM6856_PON_MODE_GPON)
\t\tngpon_rx_ploam_gpon(pon, data, len);""")

    old = "\tret = bcm6856_pon_bob_set_tx_allow(pon, allow);"
    main = replace_once(main, old, """	/* 与工作项共用同一把锁。关断请求永远允许，故障时拒绝使能。 */
	if (allow && bcm6856_pon_take_tx_fault_locked(pon)) {
		bcm6856_pon_bob_force_laser_off(pon);
		ret = -EPERM;
	} else {
		ret = bcm6856_pon_bob_set_tx_allow(pon, allow);
		if (bcm6856_pon_take_tx_fault_locked(pon) && allow)
			ret = -EPERM;
	}""")
    return ngpon, main, header


def patch_selftest_rx(source):
    """hw_selftest: 把 BBH_RX 错误计数纳入 bbh_ok，并在 detail log 中输出增量。"""
    old_bbh_ok = (
        "\t\tbbh_ok = (xmit_rc == 0) &&\n"
        "\t\t\t ((tx_ddr1 > tx_ddr0) || (tx_pkt1 > tx_pkt0)) &&\n"
        "\t\t\t (tx_drop1 == tx_drop0);"
    )
    new_bbh_ok = (
        "\t\tbbh_ok = (xmit_rc == 0) &&\n"
        "\t\t\t((tx_ddr1 > tx_ddr0) || (tx_pkt1 > tx_pkt0)) &&\n"
        "\t\t\t(tx_drop1 == tx_drop0) &&\n"
        "\t\t\t(rx_err1 == rx_err0);"
    )
    source = replace_once(source, old_bbh_ok, new_bbh_ok)
    old_log = (
        "\t\t  \"mode=%s pll0=0x%04x pll1=0x%04x mac=%u lpbk=%u"
        " ddr_pd=+%u tx_pkt=+%u flush=+%u rx_in=+%u laser_off=%u\","
    )
    new_log = (
        "\t\t  \"mode=%s pll0=0x%04x pll1=0x%04x mac=%u lpbk=%u"
        " ddr_pd=+%u tx_pkt=+%u flush=+%u rx_in=+%u rx_err=+%u laser_off=%u\","
    )
    source = replace_once(source, old_log, new_log)
    old_args = (
        "\t\t  tx_flush1 - tx_flush0, rx_in1 - rx_in0,\n"
        "\t\t  laser_safe ? 1U : 0U);"
    )
    new_args = (
        "\t\t  tx_flush1 - tx_flush0, rx_in1 - rx_in0,\n"
        "\t\t  rx_err1 - rx_err0, laser_safe ? 1U : 0U);"
    )
    return replace_once(source, old_args, new_args)

