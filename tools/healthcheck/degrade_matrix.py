#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""降级矩阵（队列第 15 项）：维度级 N/M 标注 + 灰灯规则

方案 v1.1 第 2 层：每个维度有 M 个子项，断 1 条只降 1 项，不再整维停摆；但要守住三条线：
  1. 出分下限：可用子项 N < ceil(0.6·M) → 该维度**灰灯**（不出分，页面标「数据待恢复」）
  2. 关键子项：维度声明的 critical 子项缺失 → 直接灰灯（不管 N 够不够）
  3. 留痕：可用但不满时标 `N/M`，且 `source_used≠main`（页面必须能看出这是降级分）

产物：
  data/degrade_matrix.json         全维度台账（N/M/level/reason/critical 状态）
  data/timing_scores.json          维度上加 coverage / degrade_level / degrade_reason / source_used
  data/health_snapshot/latest.json 不直接改；daily_snapshot 会带出 degrade 摘要

用法：
  python3 tools/healthcheck/degrade_matrix.py --apply      # 计算并写回 timing_scores.json
  python3 tools/healthcheck/degrade_matrix.py --check      # 只算不写，灰灯维度 exit 1
  python3 tools/healthcheck/degrade_matrix.py --selftest   # 一键自测（6 场景）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCORES = os.path.join(ROOT, "data", "timing_scores.json")
OUT = os.path.join(ROOT, "data", "degrade_matrix.json")

# 维度规则：M 由数据里实际子项数决定；critical 是本维度「断了就没有替代」的子项
RULES = {
    "valuation": {"critical": ["hs300_pe_percentile"], "min_ratio": 0.6},
    "liquidity": {"critical": ["social_financing_trend"], "min_ratio": 0.6},
    "equity_bond": {"critical": ["wanda_erp"], "min_ratio": 0.6},
    "capital_flow": {"critical": ["equity_fund_position"], "min_ratio": 0.6},
    "sentiment": {"critical": ["fear_greed_index"], "min_ratio": 0.6},
    "micro_structure": {"critical": ["crowding_ratio"], "min_ratio": 0.6},
}
DEFAULT_RULE = {"critical": [], "min_ratio": 0.6}


def is_available(sub: dict) -> bool:
    if sub.get("status") in ("offline", "degraded", "error", "moved"):
        return False
    # counted=False：该节点不参与本维度加权（典型：已移至别的维度的重复登记残留），
    # 有值也不算本维度的可用子项，否则覆盖率会被虚高
    if sub.get("counted") is False:
        return False
    v = sub.get("value")
    if v is None:
        return False
    if isinstance(v, str) and (not v.strip() or "待恢复" in v or "N/A" in v.upper()):
        return False
    return True


def evaluate(dim_name: str, dim: dict, rule: dict | None = None) -> dict:
    rule = rule or RULES.get(dim_name, DEFAULT_RULE)
    subs = dim.get("indicators", {}) or {}
    total = [k for k in subs]
    avail = [k for k in total if is_available(subs[k])]
    M, N = len(total), len(avail)
    floor = math.ceil(rule["min_ratio"] * M) if M else 0
    missing_critical = [c for c in rule["critical"] if c in subs and c not in avail]
    critical_absent = [c for c in rule["critical"] if c not in subs]

    if not M:
        level, reason = "empty", "维度无子项"
    elif missing_critical:
        level, reason = "grey", f"关键子项缺失：{','.join(missing_critical)}"
    elif N < floor:
        level, reason = "grey", f"可用子项 {N} < 出分下限 {floor}（0.6×{M}）"
    elif N < M:
        level, reason = "degraded", f"降级出分 {N}/{M}（缺 {M - N} 项，权重已重归一化）"
    else:
        level, reason = "full", "全部子项可用"
    return {
        "dimension": dim_name,
        "m_total": M,
        "n_available": N,
        "floor": floor,
        "coverage": f"{N}/{M}",
        "level": level,
        "reason": reason,
        "missing": [k for k in total if k not in avail],
        "critical": rule["critical"],
        "critical_absent": critical_absent,
        "score_usable": level in ("full", "degraded"),
        "source_used": "main" if level == "full" else ("degraded" if level == "degraded" else "none"),
    }


def run(apply: bool = False) -> dict:
    doc = json.load(open(SCORES, encoding="utf-8"))
    rows = [evaluate(k, v) for k, v in (doc.get("dimensions") or {}).items() if v.get("indicators")]
    for r in rows:
        dim = doc["dimensions"][r["dimension"]]
        dim["coverage"] = r["coverage"]
        dim["degrade_level"] = r["level"]
        dim["degrade_reason"] = r["reason"]
        dim["source_used"] = r["source_used"]
        dim["score_usable"] = r["score_usable"]
        dim["score_display"] = (dim.get("score") if r["score_usable"] else "数据待恢复")
    grey = [r for r in rows if r["level"] == "grey"]
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rule": "N < ceil(0.6*M) → 灰灯；critical 子项缺失 → 灰灯；否则 N/M 降级出分",
        "dimensions": rows,
        "summary": {
            "n_dimensions": len(rows),
            "full": sum(1 for r in rows if r["level"] == "full"),
            "degraded": sum(1 for r in rows if r["level"] == "degraded"),
            "grey": len(grey),
            "grey_list": [r["dimension"] for r in grey],
        },
    }
    if apply:
        doc["degrade_matrix"] = {r["dimension"]: {"coverage": r["coverage"], "level": r["level"],
                                                  "reason": r["reason"], "source_used": r["source_used"]}
                                 for r in rows}
        doc["degrade_updated_at"] = payload["generated_at"]
        json.dump(doc, open(SCORES, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return payload


def selftest() -> int:
    def sub(v, status=None):
        d = {"value": v, "sub_weight": 10}
        if status:
            d["status"] = status
        return d

    cases = [
        ("全可用 → full",
         {"indicators": {"a": sub(1), "b": sub(2), "c": sub(3)}},
         {"critical": ["a"], "min_ratio": 0.6}, "full", "3/3"),
        ("缺 1 项（3/4=0.75≥0.6）→ degraded",
         {"indicators": {"a": sub(1), "b": sub(2), "c": sub(3), "d": sub(None)}},
         {"critical": ["a"], "min_ratio": 0.6}, "degraded", "3/4"),
        ("缺到 2/5=0.4<0.6 → grey",
         {"indicators": {"a": sub(1), "b": sub(2), "c": sub(None), "d": sub(None), "e": sub(None)}},
         {"critical": ["a"], "min_ratio": 0.6}, "grey", "2/5"),
        ("critical 缺（N 够也灰）→ grey",
         {"indicators": {"a": sub(None), "b": sub(2), "c": sub(3), "d": sub(4)}},
         {"critical": ["a"], "min_ratio": 0.6}, "grey", "3/4"),
        ("offline 状态算缺失",
         {"indicators": {"a": sub(1), "b": sub(2, "offline"), "c": sub(3)}},
         {"critical": ["a"], "min_ratio": 0.6}, "degraded", "2/3"),
        ("空维度 → empty",
         {"indicators": {}}, {"critical": [], "min_ratio": 0.6}, "empty", "0/0"),
    ]
    ok = 0
    for name, dim, rule, want_level, want_cov in cases:
        r = evaluate("t", dim, rule)
        good = r["level"] == want_level and r["coverage"] == want_cov
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {name}: level={r['level']}(期望 {want_level}) cov={r['coverage']}(期望 {want_cov})")
    print(f"selftest: {ok}/{len(cases)}")
    return 0 if ok == len(cases) else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    doc = run(apply=args.apply)
    for r in doc["dimensions"]:
        print(f"[{r['level']:8s}] {r['dimension']:16s} {r['coverage']:>5s}  {r['reason']}")
    s = doc["summary"]
    print(f"维度 {s['n_dimensions']}：full {s['full']} / degraded {s['degraded']} / grey {s['grey']} {s['grey_list']}")
    if args.check:
        return 1 if s["grey"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
