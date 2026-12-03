#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""us_cpi 链修复（队列第 13 项）

问题：macro-econ-dashboard/data/indicators.json → us.validation.lagging.cpi
      value=3.7173 / date=2026-09-01，与 FRED CPIAUCSL 复算（2026-09=4.0233、2026-10=4.0806）不符；
      且该节点 history 120 点整体偏低（2026-08 3.353 vs FRED 3.713），四候选序列（CPIAUCSL / CPIAUCNS /
      CPILFESL / 核 CPI）均无法复现 → 判定「链不可复算」，按 SSOT 规则用官方序列重建。

修法：用 FRED CPIAUCSL 逐月复算 yoy，重建 value/date/history/change/pct_5y/pct_10y，
      source/caliber/source_used 一并写清，禁止保留旧值。

用法：
  python3 tools/healthcheck/fix_us_cpi_chain.py            # 只算差异，不写
  python3 tools/healthcheck/fix_us_cpi_chain.py --apply    # 写回 indicators.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TARGET = ROOT / "macro-econ-dashboard" / "data" / "indicators.json"
MONTHS = 120

sys.path.insert(0, str(HERE))
from us_cpi_regress import fetch_cpi, yoy_series  # noqa: E402


def pct_rank(series: list, value: float) -> int:
    if not series:
        return 50
    return int(round(100 * sum(1 for v in series if v <= value) / len(series)))


def main() -> int:
    ap = argparse.ArgumentParser(description="重建 indicators.json 的 us CPI 链")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    cpi, mode, note = fetch_cpi()
    calc = yoy_series(cpi)
    keys = sorted(calc)[-MONTHS:]
    hist = [{"date": k, "value": calc[k]} for k in keys]   # k 已是 YYYY-MM-01
    latest, prev = keys[-1], keys[-2]
    new = {
        "value": calc[latest],
        "unit": "%",
        "change": round(calc[latest] - calc[prev], 4),
        "pct_5y": pct_rank([calc[k] for k in keys[-60:]], calc[latest]),
        "pct_10y": pct_rank([calc[k] for k in keys], calc[latest]),
        "date": latest,
        "history": hist,
        "name": "CPI同比",
        "source": "FRED CPIAUCSL",
        "caliber": "同比 %、季调（CPIAUCSL 逐月复算）",
        "source_used": "FRED CPIAUCSL",
        "source_stamped_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    doc = json.loads(TARGET.read_text(encoding="utf-8"))
    node = doc["us"]["validation"]["lagging"]["cpi"]
    old = {"value": node.get("value"), "date": node.get("date"),
           "hist_tail": (node.get("history") or [])[-2:], "hist_len": len(node.get("history") or [])}
    print(f"上游：{note}（mode={mode}）")
    print(f"旧：value={old['value']} date={old['date']} hist={old['hist_len']} 点，末两点={old['hist_tail']}")
    print(f"新：value={new['value']} date={new['date']} change={new['change']} "
          f"pct_5y={new['pct_5y']} pct_10y={new['pct_10y']} hist={len(hist)} 点，"
          f"末两点={hist[-2:]}")
    if isinstance(old["value"], (int, float)):
        print(f"差异：{(old['value'] - new['value']):+.4f} pp（旧值 {'不可复算' if abs(old['value'] - new['value']) > 0.05 else '可复算'}）")

    if not args.apply:
        print("（未写回；加 --apply 生效）")
        return 0
    node.clear()
    node.update(new)
    TARGET.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✅ 已写回 {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[fix-us-cpi] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
