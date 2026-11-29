#!/usr/bin/env python3
"""
collect_stock_anchor_history.py
================================
股票看板基金仓位锚点卡 —— 真源周频续采（2026-09-27）。

指标：
  capital_flow.equity_fund_position   股票型基金仓位（乐咕乐股周频）
  capital_flow.flexible_fund_position 灵活配置型基金仓位（乐咕乐股周频）

数据源：akshare fund_stock_position_lg / fund_linghuo_position_lg
（legulegu.com 官方序列，date/close/position）。

规则：
  - 全量确定性重建 history（按日期升序），与既有 history 做日期并集：
    真源覆盖的日期以真源为准，其余保留；
  - 打 _history_meta.source 真源标记，update_data.py 每日重建时据此继承；
  - 无真源的指标不在本脚本处理（不碰 HHI/趋势等其他序列）。

用法:
  python collect_stock_anchor_history.py            # 拉取并写入
  python collect_stock_anchor_history.py --dry-run  # 仅打印不写入
"""

import argparse
import json
import logging
import sys
import time
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("stock_anchor")

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
DATA_DIR = PROJECT_ROOT / "data"
TIMING_PATH = DATA_DIR / "timing_scores.json"

INDICATORS = [
    ("capital_flow", "equity_fund_position", "fund_stock_position_lg",
     "akshare fund_stock_position_lg (legulegu stock fund weekly position)"),
    ("capital_flow", "flexible_fund_position", "fund_linghuo_position_lg",
     "akshare fund_linghuo_position_lg (legulegu flexible allocation fund weekly position)"),
]


def fetch_series(ak_func: str):
    import akshare as ak
    import ak_compat  # noqa: F401  AKShare 改名兼容层（2026-11-17，scripts/ak_compat.py）
    df = getattr(ak, ak_func)()
    pts = []
    for _, row in df.iterrows():
        d = str(row["date"])[:10]
        try:
            v = float(row["position"])
        except (TypeError, ValueError):
            continue
        pts.append({"date": d, "value": round(v, 2)})
    pts.sort(key=lambda p: p["date"])
    return pts


def fetch_series_with_retry(ak_func: str, attempts: int = 3, base_sleep: int = 5):
    """带退避重试的拉取。legulegu.com 在 GitHub 海外 runner 上常年 ConnectTimeout(10s)，
    单次失败不代表数据源坏了，重试三次能覆盖大部分抖动。

    返回 (pts, None) 成功；(None, err) 三次都失败。
    """
    last_err = None
    for i in range(1, attempts + 1):
        try:
            return fetch_series(ak_func), None
        except Exception as e:  # akshare 抛 APIError / requests 抛 ConnectTimeout
            last_err = e
            logger.warning("%s 第 %d/%d 次拉取失败: %s", ak_func, i, attempts, str(e)[:200])
            if i < attempts:
                time.sleep(base_sleep * i)  # 5s / 10s 退避
    return None, last_err


def merge_points(old_hist, new_pts):
    merged = {p["date"]: p["value"] for p in (old_hist or [])}
    for p in new_pts:
        merged[p["date"]] = p["value"]  # real source wins
    return [{"date": d, "value": merged[d]} for d in sorted(merged)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with open(TIMING_PATH, "r", encoding="utf-8") as f:
        timing = json.load(f)

    failed = []
    for sec, key, ak_func, source in INDICATORS:
        ind = timing["dimensions"][sec]["indicators"][key]
        new_pts, err = fetch_series_with_retry(ak_func)
        if new_pts is None:
            # [2026-11-29] 数据源不可达时降级：保留既有 history 原样不动，
            # 不让一个周频卡的尾点把整批采集（19 个脚本）一起拖死。
            logger.error("%s.%s 三次重试均失败，保留既有 history（%d 点）：%s",
                         sec, key, len(ind.get("history") or []), str(err)[:200])
            failed.append(f"{sec}.{key}")
            continue
        merged = merge_points(ind.get("history"), new_pts)
        logger.info("%s.%s: %d pts (source %d), last=%s",
                    sec, key, len(merged), len(new_pts), merged[-1] if merged else None)
        if not args.dry_run:
            ind["history"] = merged
            ind["value"] = merged[-1]["value"] if merged else ind.get("value")
            ind["_history_meta"] = {"source": source, "synced_at": "2026-09-27"}

    if not args.dry_run:
        with open(TIMING_PATH, "w", encoding="utf-8") as f:
            json.dump(timing, f, ensure_ascii=False, indent=2)
        logger.info("saved timing_scores.json (%.1f KB)",
                    TIMING_PATH.stat().st_size / 1024)

    if failed:
        # 退出码 2 = 降级（部分指标沿用旧值）。run_all.py 里本脚本属于
        # OPTIONAL_SCRIPTS，降级不阻断整批入库，只在摘要里标 ⚠️。
        logger.warning("降级完成：%d/%d 指标未更新（%s），其余已写入",
                       len(failed), len(INDICATORS), ", ".join(failed))
        sys.exit(2)


if __name__ == "__main__":
    main()
