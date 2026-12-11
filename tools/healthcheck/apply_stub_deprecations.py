#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""apply_stub_deprecations.py — 把「已下架指标」清单固化进 v4_stub_flags.json

背景（2026-12-10）：
  2026-12-04 主人决定下架 5 项「无有效源头且不影响判断」的指标，
  当时的做法是直接改 data/v4_stub_flags.json。但该文件由
  scripts/build_cycle_position_v4.py:annotate_data_quality 每日重建，
  改动第二天就被覆盖回 14 项、deprecated 为空——只剩前端 JS 的 SUPPRESS 兜着，
  数据层等于没落。

处置：不侵入那个大 builder（它也在频繁重构），改为在数据生成之后、
提交之前跑本脚本做「后置固化」。幂等：重复执行结果一致，第二次 0 动作。

用法：
  python3 tools/healthcheck/apply_stub_deprecations.py --data-dir data          # 只报告
  python3 tools/healthcheck/apply_stub_deprecations.py --data-dir data --write  # 落盘
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 已下架指标（2026-12-04 主人决定；CIO 2026-12-04 复核 A 类全删）
DEPRECATED = [
    ("narrative_perez/indicators/vc_pe_funding",
     "全球VC/PE年度融资额",
     "付费库静态桩值 720B，无公开源，且名称称「年度」而 frequency 标 monthly，口径自相矛盾"),
    ("narrative_perez/indicators/ipo_count",
     "全球IPO数量",
     "付费库静态桩值 312，无公开源"),
    ("constraint_debt_cycle/cn/structural_reform/proxy_indicators[3]",
     "注册制覆盖率",
     "无定义、无源，95% 为估计值"),
    ("constraint_debt_cycle/cn/structural_reform/proxy_indicators[0]",
     "国企利润占比",
     "手工估算无历史序列，不影响决策判断"),
    ("constraint_rate_regime/forward_looking/indicators/breakeven_inflation/cn",
     "盈亏平衡通胀率(10Y)（中国）",
     "中国无通胀挂钩国债的流动性市场，该指标不可定义，2.1% 为硬凑"),
]

MARK = "2026-12-04"


def apply(doc: dict) -> tuple[dict, list[dict]]:
    actions = []
    paths = {p for p, _, _ in DEPRECATED}
    flags = doc.get("flags") or []
    kept, dropped = [], []
    for f in flags:
        (dropped if f.get("path") in paths else kept).append(f)
    if dropped:
        doc["flags"] = kept
        actions.append({"action": "移除下架指标", "count": len(dropped),
                        "names": [f.get("name") for f in dropped]})

    dep = doc.get("deprecated")
    if not isinstance(dep, list):
        dep = []
    have = {d.get("path") for d in dep if isinstance(d, dict)}
    added = []
    for p, name, why in DEPRECATED:
        if p in have:
            continue
        dep.append({
            "path": p, "name": name,
            "deprecated_at": MARK,
            "reason": why,
            "decision": "主人决定：无有效源头且不影响判断，下架，任何位置不再展示",
        })
        added.append(name)
    if added:
        doc["deprecated"] = dep
        actions.append({"action": "补 deprecated 标记", "count": len(added), "names": added})

    if actions:
        summary = doc.setdefault("summary", {})
        summary["flagged"] = len(doc.get("flags") or [])
        summary["deprecated"] = len(doc.get("deprecated") or [])
        by = {}
        for f in doc.get("flags") or []:
            s = f.get("status", "unknown")
            by[s] = by.get(s, 0) + 1
        summary["by_status"] = by
        summary["stub_count"] = by.get("stub", 0)
    return doc, actions


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()

    p = Path(args.data_dir) / "v4_stub_flags.json"
    if not p.exists():
        print(f"找不到 {p}（可能本次未生成周期数据，跳过）")
        return 0
    raw = p.read_text(encoding="utf-8")
    doc = json.loads(raw)
    doc, actions = apply(doc)
    if not actions:
        print("stub_deprecations · 0 动作（已固化，幂等）")
        return 0
    print(f"stub_deprecations · 动作 {len(actions)} 项")
    for a in actions:
        print(f"  · {a['action']}: {a['count']} 项 {a.get('names')}")
    if not args.write:
        print("[dry-run] 未写盘")
        return 0
    payload = json.dumps(doc, ensure_ascii=False, indent=2)
    if len(payload) < len(raw) * 0.5:
        print(f"ABORT: 内容异常 {len(raw)} → {len(payload)}", file=sys.stderr)
        return 9
    tmp = p.with_name("v4_stub_flags.tmp.json")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, p)
    print("  已写盘 v4_stub_flags.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
