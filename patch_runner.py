"""TEWA-1108V 的 XG-PON VIQ13 完成通知实验。只适配已核对的上游版本。"""
import hashlib
import runpy


# +8 是 Core 0 使用的专用队列选择字节，+12 是本次加载后的分支命中数。
# 仅使用 PON_TX_CFG 的后半段，前八字节的发送配置和 Core 1 读法不变。
# 在原有逻辑端口写入后修正完成描述符，不动主机环、r20、序号及信用返回。
# r12 为临时寄存器。第一条分支与 r15 的写入隔开，保留加载延时。
COMPLETE = """\
	bset.0	r18, 26, tewa_reorder_ready
	bclr.0	r15, 21, tewa_reorder_ready
	ld.b	r12, [0x1a48]
	nop
	cmpi	r12, 13
	bne.0	tewa_reorder_ready
	ins	r15, r12, 7, 0, 14
	ld.w	r12, [0x1a4c]
	nop
	addi	r12, r12, 1
	st.w	r12, [0x1a4c]
tewa_reorder_ready:
"""

# 实测故障下 FLL 超过 1023、公共池超过上限，早于 LAN 堵塞。
# 复用 2 秒一次的 MIB 工作项。只关闭本次试验的 WAN RX，不改池或 LAN。
GUARD = r'''static void tewa_pon_pool_guard(struct bcm6856_xrdp_priv *priv)
{
	void __iomem *disp = bcm6856_dsptchr_regs(priv);
	void __iomem *rxw = bcm6856_bbh_rx_wan_regs(priv);
	u32 avail, limit, size;
	int i;

	spin_lock_bh(&priv->hw_lock);
	spin_lock(&priv->tx_lock);
	if (!priv->pon_configured || priv->pon_mode != BCM6856_XRDP_PON_XGPON ||
	    priv->pon_tx_en || readl(rxw + BCM6856_BBH_RX_DISPVIQ) != 0x0d06U ||
	    !(readl(rxw + BCM6856_BBH_RX_ENABLE) & 3U))
		goto out;

	for (i = 0; i < 2; i++) {
		avail = readl(disp + BCM6856_DSPTCHR_FLLDES_BUFAVAIL);
		limit = readl(disp + 0x4d0);
		size = readl(disp + 0x4d4);
		if (avail < 1024U || !limit || limit > 1023U || size <= limit + 8U)
			goto out;
	}
	writel(0U, rxw + BCM6856_BBH_RX_ENABLE);
	readl(rxw + BCM6856_BBH_RX_ENABLE);
	spin_unlock(&priv->tx_lock);
	spin_unlock_bh(&priv->hw_lock);
	dev_err_ratelimited(priv->dev,
		"PON pool guard: WAN RX stopped, FLL=%u common=%u/%u\n",
		avail, size, limit);
	return;
out:
	spin_unlock(&priv->tx_lock);
	spin_unlock_bh(&priv->hw_lock);
}

'''

DIAG = r'''	seq_printf(s, "PON_REORDER fw=%u override_q=%u ploam_hits=%u\n",
		   priv->fw_loaded ? 1U : 0U,
		   readb_relaxed(priv->bbh + BCM6856_BBH_PON_TX_CFG + 8U),
		   bcm6856_be32_read(priv->bbh + BCM6856_BBH_PON_TX_CFG + 12U));
'''


def before(source, anchor, addition):
    if source.count(anchor) != 1:
        raise RuntimeError(f"请复核上游 Runner 或 XRDP 变更 {anchor!r}")
    return source.replace(anchor, addition + anchor, 1)


def patch_driver(source):
    # 重载时 Core 0 已停，由硬件路由重新确定是否启用修正。
    source = before(source, "\t/* Initialize global_regs[1] = 1", r'''	writeb_relaxed(priv->pon_configured &&
		       priv->pon_mode == BCM6856_XRDP_PON_XGPON &&
		       readl(bcm6856_bbh_rx_wan_regs(priv) + BCM6856_BBH_RX_DISPVIQ) == 0x0d06U ?
		       13U : 0U, priv->bbh + BCM6856_BBH_PON_TX_CFG + 8U);
	bcm6856_be32_write(0U, priv->bbh + BCM6856_BBH_PON_TX_CFG + 12U);

''')
    # 禁用时清除选择字节。配置时上游已经清空整个配置块，在镜像同步前写入。
    source = before(source, "\t\tbcm6856_pon_tx_cfg_writeb_locked(priv, 3U, 0U);",
                    "\t\tbcm6856_pon_tx_cfg_writeb_locked(priv, 8U, 0U);\n")
    source = before(source, "\twriteb_relaxed(0U, priv->bbh + BCM6856_BBH_PON_TX_CFG + 7U);",
                    "\twriteb_relaxed(mode == BCM6856_XRDP_PON_XGPON ? 13U : 0U,\n"
                    "\t\t       priv->bbh + BCM6856_BBH_PON_TX_CFG + 8U);\n")
    source = before(source, "static void bcm6856_mib_work_fn(struct work_struct *work)", GUARD)
    return before(source, "\tif (!READ_ONCE(priv->stopping))\n"
                  "\t\tschedule_delayed_work(&priv->mib_work, 2 * HZ);",
                  "\ttewa_pon_pool_guard(priv);\n")


def patch_runner(directory):
    # 变更涉及汇编时序和共享内存布局，上游有改动时先停止，避免静默误套。
    # 哈希按 LF 归一化后的内容计算：CI checkout 为 LF，本地 Windows checkout 为 CRLF。
    hashes = {
        "rnr-asm.py": "16ae7f6322d5feb0e13a2225d20e7e6e007f2af65c565522ff86a13b2fdcb14d",
        "rnr_worker.S": "60721f985e2aba23414a34cf19242da877d1efa413fdd7035ee4c36135fd45db",
        "rnr_host_bridge.S": "eb3f3e2405ab2154add45c161fbf59b492495c04cf6d54c5fa8b99fb94e37f12",
        "rnr_natc_fastpath.S": "8d0560670eaba70b7fff60047c4b331a6cf95829a71f2f51a295ceab5f3cd547",
    }
    for name, expected in hashes.items():
        data = (directory / name).read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != expected:
            raise RuntimeError(f"上游 {name} 已变化，请复核 VIQ13 完成路径")
    asm = runpy.run_path(str(directory / "rnr-asm.py"))
    for name in ("rnr_host_bridge.S", "rnr_natc_fastpath.S"):
        path = directory / name
        src = path.read_text(encoding="utf-8")
        patched = before(src, "\tins\tr10, r24, 10, 0, 6", COMPLETE)
        old, labels, _ = asm["assemble"](src)
        new, symbols, warnings = asm["assemble"](patched)
        start = symbols["rx_dsptchr_done"]
        if (warnings or symbols["rx_entry"] != 0x55 or symbols["tx_entry"] != 0xc2
                or labels["rx_dsptchr_done"] != start or max(old) != max(new)
                or any(old.get(i) != new.get(i) for i in old.keys() | new.keys()
                       if not 0x55 <= i < 0xc2)):
            raise RuntimeError(f"{name} 时序或布局检查失败 {warnings}")
        blob = asm["emit_output"](new, "bin", False, 0, "")
        print(f"[OK] {name} VIQ13 {len(blob)} bytes SHA256={hashlib.sha256(blob).hexdigest()}")
        path.write_text(patched, encoding="utf-8")
