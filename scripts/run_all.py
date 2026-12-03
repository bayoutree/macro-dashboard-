#!/usr/bin/env python3
"""
一键运行所有数据获取脚本
按顺序执行，单个失败不阻塞其他
"""
import sys
import os
import time
import subprocess
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import logger, DATA_DIR, SCRIPTS_DIR

SCRIPTS = [
    ("fetch_us_macro.py", "美国宏观数据 (FRED)"),
    ("fetch_cn_macro.py", "中国宏观数据 (AKShare)"),
    ("fetch_asset_data.py", "全球资产价格 (yfinance)"),
    # P0-2（2026-11-01）：月频由日频聚合生成（含口径闸门），替代已断档的
    # fetch_fred_data_v2/fetch_cn_macro_v2 直采链
    ("build_asset_prices_monthly.py", "资产月频-日频聚合生成(P0-2)"),
    ("build_direction_signals.py", "三看板方向信号归一化(P0-5通路)"),
    ("build_conflict_flags.py", "三看板冲突标注(P0-5契约)"),
    ("calc_valuations.py", "资产估值计算"),
    ("generate_summary.py", "看板综合结论"),
    # ---- V3 全球周期看板数据管道 ----
    ("fetch_fred_data.py", "V3周期-FRED数据拉取"),
    ("update_json.py", "V3周期-更新v3 JSON"),
    ("calculate_indicators.py", "V3周期-衍生指标计算"),
    ("validate_json.py", "V3周期-JSON格式校验"),
    # ISM 制造业PMI 续采（CIO 2026-11-12 写脚本，2026-11-13 接线）
    # 断链根因：脚本写了但 run_all 未挂载 + bridge 未读 ism_pmi.json，
    # 导致真序列（683 点）躺在仓库里没人用，前端拿 null 后兜底成硬编码假序列。
    ("fetch_ism_pmi.py", "ISM制造业PMI-PRNewswire官方稿续采"),
    # QVIX 恐贪指针日频更新（2026-09-26 批准恢复）
    ("collect_qvix.py", "QVIX恐贪指针-日频更新"),
    # 12 个无趋势图指标的真源历史采集（达里奥/HRT/基尼/产能利用率）
    ("collect_structural_indicators.py", "结构性指标-真源历史采集"),
    # [D-052 附五 2026-12-03] 点位台账重放，必须排在 build 之前、采集之后。
    # 事故：30Y 2026-01-01 删掉后，下一轮 update_json 又按 T30YIEM 月频观测写回，
    # CI run 47163008447 的 G27 门禁当场抓到「台账标 applied 但点还在」。
    # 采集端已改为读台账跳过（update_json._rejected_dates），这里再兜一道：
    # 台账是**输入**，每一轮流水线都要重放，不是一次性补丁。
    ("apply_point_ledger.py", "点位台账-重放删点/改值（台账是输入）"),
    # v4 前端契约文件：以 v3 为底座生成，补回 united_states/china 兼容分键
    ("build_cycle_position_v4.py", "V4周期-生成v4前端契约JSON"),
    # ---- v3.4.6 第三步：微观结构+估值真采集 ----
    ("collect_microstructure.py", "v3.4.6-拥挤度/破净率/集中度真采集"),
    # ---- 股市锚点真源续采（2026-11-13 新建，必须在 sync_timing_scores_history 之前）----
    # 断链根因：all_a_gxl_spread.json / break_net_asset_rate.json 停在 2026-09-11，
    # 全仓无脚本写它们（9月重构摘掉未补回）；而 sync_timing_scores_history 用
    # HS300 反比例「推算」破净率与股息率利差序列，硬编码基准值，整条序列是编造的。
    # 本脚本恢复真源采集，sync 侧改为优先读真源，不再推算。
    ("fetch_stock_anchor_gxl_breaknet.py", "股市锚点-股息率利差/破净率真源日频续采"),
    # ---- 修复timing_scores历史数据 ----
    ("sync_timing_scores_history.py", "同步timing_scores历史数据"),
    # [2026-12-02 HC-D-043] 择时历史缺口台账自动重建（必须排在 sync 之后，
    # 否则当日点还没落盘，会把"今天"误记成缺口）。
    # 背景：该文件原是手工台账，manifest 却按"history_guard 产物"要求 generated_at
    # 不超 10 个交易日，而全仓无脚本写它 → 天生不可能长期通过，只会稳定贡献噪音。
    ("timing_history_gaps.py", "择时历史缺口台账-自动重建"),
    # 股票看板基金仓位锚点卡 —— 乐咕乐股真源周频续采（2026-09-27）
    ("collect_stock_anchor_history.py", "股票基金仓位-真源周频续采"),
]


# [2026-11-29 可选脚本隔离] 数据源在 GitHub 海外 runner 上不可达时（legulegu.com 等
# 国内站点常 ConnectTimeout），失败只降级告警、不阻断整批入库。
# 事故背景：2026-11-28 daily_update 因 collect_stock_anchor_history.py 单点
# legulegu.com 超时 exit 1 -> 后面 SSOT/删史门禁/commit/push 全部 skipped，
# 其余 19 个脚本成功采集的数据一条都没入库。缺的只是两张周频卡的尾点，
# 代价却是整批数据丢失，不划算。
# 原则不变：关键脚本失败仍然 exit 1 亮红（2026-11-12 裁决保留）。
# [2026-12-02] 降级退出码：2=取不到新数据但已保留旧数据（如 PRN 403 有存档）、
# 3=采集侧自检阻断（如上游停更 ≥2 交易日，不覆盖既有数据）。
# 语义：这两种是"已知且已兜底"的降级，不该否决整批入库（11-29 事故的同型根因）；
# 真正的异常仍走 exit 1 → 整批红。降级项的序列新鲜度由 freshness 门禁（非阻断 + 开 issue）暴露。
DEGRADE_EXIT_CODES = (2, 3)

OPTIONAL_SCRIPTS = {
    "collect_stock_anchor_history.py",  # 乐咕乐股周频，仅影响 capital_flow 两张卡
    # [2026-11-30] PR Newswire 对 Actions 数据中心 IP 间歇返 403；取不到稿时
    # 脚本已改为「保留本地存档 + exit 2 降级」，ISM 停在上一月属可接受降级，
    # 不该再否决整批入库。序列是否真断档由 freshness 门禁（非阻断）兜底暴露。
    "fetch_ism_pmi.py",
}


def run_script(script_name, description):
    """执行单个脚本，返回 (成功, 耗时, 错误信息)"""
    script_path = SCRIPTS_DIR / script_name
    logger.info(f"\n{'='*60}")
    logger.info(f"▶ 执行: {description} ({script_name})")
    logger.info(f"{'='*60}")

    start = time.time()
    try:
        result = subprocess.run(
            [sys.executable, str(script_path)],
            capture_output=False,
            timeout=300,
            env={**os.environ}
        )
        elapsed = time.time() - start
        if result.returncode == 0:
            logger.info(f"✅ {script_name} 成功 ({elapsed:.1f}s)")
            return True, elapsed, None, 0
        if result.returncode in DEGRADE_EXIT_CODES:
            logger.warning(f"⚠️ {script_name} 降级退出 (exit code {result.returncode}, {elapsed:.1f}s)"
                           f"：已保留既有数据，不阻断整批入库")
            return False, elapsed, f"degraded(exit {result.returncode})", result.returncode
        logger.error(f"❌ {script_name} 失败 (exit code {result.returncode}, {elapsed:.1f}s)")
        return False, elapsed, f"exit code {result.returncode}", result.returncode
    except subprocess.TimeoutExpired:
        elapsed = time.time() - start
        logger.error(f"❌ {script_name} 超时 (>300s)")
        return False, elapsed, "timeout", -1
    except Exception as e:
        elapsed = time.time() - start
        logger.error(f"❌ {script_name} 异常: {e}")
        return False, elapsed, str(e), -1


def main():
    start_all = time.time()
    logger.info("🚀 宏观经济指标看板 - 数据更新开始")
    logger.info(f"   时间: {datetime.now().isoformat()}")
    logger.info(f"   数据目录: {DATA_DIR}")

    results = []
    for script, desc in SCRIPTS:
        success, elapsed, error, code = run_script(script, desc)
        results.append({
            "script": script,
            "description": desc,
            "success": success,
            "elapsed": elapsed,
            "error": error,
            "exit_code": code,
            "degraded": code in DEGRADE_EXIT_CODES,
        })

    # 打印摘要
    total_time = time.time() - start_all
    success_count = sum(1 for r in results if r["success"])

    logger.info(f"\n{'='*60}")
    logger.info("📊 执行摘要")
    logger.info(f"{'='*60}")
    for r in results:
        if r["success"]:
            status = "✅"
        elif r["script"] in OPTIONAL_SCRIPTS or r.get("degraded"):
            status = "⚠️ "  # 可选脚本 / 降级退出：保留旧数据，不阻断入库
        else:
            status = "❌"
        logger.info(f"  {status} {r['description']:30s} {r['elapsed']:6.1f}s  {r.get('error', '') or ''}")

    logger.info(f"\n总计: {success_count}/{len(results)} 成功, 耗时 {total_time:.1f}s")

    if success_count == len(results):
        logger.info("🎉 所有数据更新成功!")
    else:
        _hard = [r["script"] for r in results
                 if not r["success"] and r["script"] not in OPTIONAL_SCRIPTS
                 and not r.get("degraded")]
        _soft = [r["script"] for r in results
                 if not r["success"] and (r["script"] in OPTIONAL_SCRIPTS or r.get("degraded"))]
        if _hard:
            logger.error(f"❌ {len(_hard)} 个关键脚本执行失败: " + ", ".join(_hard))
        if _soft:
            logger.warning(f"⚠️ {len(_soft)} 个可选脚本降级: " + ", ".join(_soft))

    # [2026-11-12 修复] 原实现失败只 warning、退出码仍 0，CI 认为整批成功，
    # 失败脚本被静默吞掉（缺数无人知）。改为非零退出，让 CI 亮红。
    # [2026-11-29 修订] 区分关键/可选：关键脚本失败才 exit 1；
    # 可选脚本（OPTIONAL_SCRIPTS）失败降级为告警，数据照常入库，避免单点外网
    # 抖动把整批采集成果一起丢掉。降级项会在摘要里标 ⚠️ 并写入 job summary 级日志。
    _failed = [r for r in results if not r["success"]]
    _critical = [r["script"] for r in _failed
                 if r["script"] not in OPTIONAL_SCRIPTS and not r.get("degraded")]
    _degraded = [r["script"] for r in _failed
                 if r["script"] in OPTIONAL_SCRIPTS or r.get("degraded")]

    if _critical:
        logger.error("批次失败，退出码 1。关键脚本失败：" + ", ".join(_critical))
        if _degraded:
            logger.warning("另有个可选脚本降级：" + ", ".join(_degraded))
        sys.exit(1)

    if _degraded:
        logger.warning("⚠️ 可选脚本降级不阻断入库（相关指标沿用上一轮数据）；"
                       "若连续多日降级，请检查该数据源在 runner 网络下是否可达。")

    # 检查输出文件
    expected_files = [
        "us_macro.json", "cn_macro.json", "asset_prices.json",
        "asset_valuation.json", "dashboard_summary.json",
        "cycle_position_v3.json",
        "cycle_position_v4.json"
    ]
    logger.info(f"\n数据文件检查:")
    for f in expected_files:
        path = DATA_DIR / f
        if path.exists():
            size = path.stat().st_size / 1024
            logger.info(f"  ✓ {f:30s} {size:.1f} KB")
        else:
            logger.info(f"  ✗ {f:30s} 不存在")


if __name__ == "__main__":
    main()

