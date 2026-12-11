#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""post_gate_fix.py — 数据更新后的旁路门禁（幂等），挂在 workflow 的采集 step 之后

作用：采集/打分跑完后，用真值源状态、as_of 与 known_gaps 复核一遍，把「已降级却仍在计分」
的子项权重清零，重算维度分与综合分，并写审计块。重复执行应 0 动作。

[2026-12-10] 与 freshness_gate 同步：加载 market_breadth 等真值源与 data/known_gaps.json，
使 post_gate 与 --check 使用同一套豁免口径，避免出现"post_gate 记了 FAIL 动作但 --check 通过"的口径分裂。

用法：
  python3 tools/healthcheck/post_gate_fix.py --data-dir data --write
  python3 tools/healthcheck/post_gate_fix.py --selftest
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import freshness_gate as FG  # noqa: E402


def precise(dim: dict) -> float | None:
    tw = ts = 0.0
    for ind in (dim.get("indicators") or {}).values():
        if not isinstance(ind, dict):
            continue
        w = float(ind.get("sub_weight") or 0)
        s = ind.get("score")
        if w > 0 and isinstance(s, (int, float)):
            tw += w
            ts += w * s
    return round(ts / tw, 2) if tw > 0 else None


def selftest() -> int:
    today = date(2026, 12, 4)
    timing = {"dimensions": {
        "sentiment": {"weight": 16, "score": 60.4, "indicators": {
            "fear_greed_index": {"value": 83.73, "score": 83.73, "sub_weight": 30.77},
            "fund_3y_annual": {"value": 50, "score": 50, "sub_weight": 30.77},
            "turnover_rate": {"value": 45, "score": 45, "sub_weight": 38.46}}},
        "capital_flow": {"weight": 17, "score": 72.5, "indicators": {
            "margin_buying_ratio": {"value": 86.3, "score": 86.3, "sub_weight": 20,
                                    "as_of": "2026-11-10", "freq": "日频"},
            "equity_fund_position": {"value": 85, "score": 85, "sub_weight": 25}}}}}
    ssot = {"status": "degraded", "as_of": "2026-11-18", "score": 83.73}
    out, actions = FG.gate(timing, ssot, today)
    fg = out["dimensions"]["sentiment"]["indicators"]["fear_greed_index"]
    mb = out["dimensions"]["capital_flow"]["indicators"]["margin_buying_ratio"]
    checks = {
        "degraded_feargreed_zeroed": fg["sub_weight"] == 0 and fg.get("counted") is False,
        "stale_margin_zeroed": mb["sub_weight"] == 0 and mb.get("counted") is False,
        "sentiment_recomputed": out["dimensions"]["sentiment"]["score"] < 60.4,
        "capital_recomputed": abs(float(out["dimensions"]["capital_flow"]["score"]) - 85.0) < 0.1,
        "actions_recorded": len(actions) >= 2,
    }
    ok = all(checks.values())
    print("mutation_test:", "PASS" if ok else "FAIL")
    for k, v in checks.items():
        print(f"  {'✓' if v else '✗'} {k}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    data = Path(args.data_dir)
    ts_path = data / "timing_scores.json"
    if not ts_path.exists():
        print(f"找不到 {ts_path}", file=sys.stderr)
        return 2
    raw = ts_path.read_text(encoding="utf-8")
    timing = json.loads(raw)
    ssot = None
    fgp = data / "feargreed_pointer.json"
    if fgp.exists():
        ssot = json.loads(fgp.read_text(encoding="utf-8"))
    srcs = FG.load_sources(data)
    gaps = FG.load_gaps(data)
    today = FG._d(timing.get("update_date")) or date.today()

    before = {n: precise(d) for n, d in (timing.get("dimensions") or {}).items() if isinstance(d, dict)}
    timing, actions = FG.gate(timing, ssot, today, srcs, gaps)
    after = {n: precise(d) for n, d in (timing.get("dimensions") or {}).items() if isinstance(d, dict)}
    timing.setdefault("_freshness_gate", {})["before"] = before
    timing["_freshness_gate"]["after"] = after
    timing["_freshness_gate"]["script"] = "tools/healthcheck/post_gate_fix.py"

    print(f"post_gate_fix · {today} · 动作 {len(actions)} 项")
    for a in actions:
        if a.get("indicator") == "_score":
            print(f"  · {a['dimension']}: {a['old']} → {a['new']}")
        else:
            print(f"  · {a['dimension']}.{a['indicator']}: 权重 {a['old_weight']} → 0")
    for k in ("sentiment", "capital_flow"):
        if k in before:
            print(f"  {k}: {before[k]} → {after.get(k)}")
    print(f"  综合 {timing.get('composite_score')} 段位 {timing.get('stage')}")

    if not args.write:
        return 0
    if raw.lstrip().startswith("{\n") or raw.lstrip().startswith("{\r\n"):
        payload = json.dumps(timing, ensure_ascii=False, indent=2)
    else:
        payload = json.dumps(timing, ensure_ascii=False, separators=(",", ":"))
    if len(payload) < len(raw) * 0.9 or "dimensions" not in payload:
        print("ABORT: 内容异常", file=sys.stderr)
        return 9
    tmp = ts_path.with_name("timing_scores.tmp.json")
    tmp.write_text(payload, encoding="utf-8")
    import os
    os.replace(tmp, ts_path)
    for e in FG.patch_summary(data, today):
        print(f"  · {e['file']}: {e['action']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
