#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""freshness_gate.py — 消费层门禁：禁止「已降级/已过期」的子项继续计分

背景（2026-12-04）：
  feargreed_pointer.json 已标 status=degraded / as_of=2026-11-18 / display=数据待恢复，
  但 timing_scores.json 情绪维度仍是 coverage=4/4、degrade_level=full，
  fear_greed_index 以 sub_weight=30.77 参与加权（83.73）。
  数据层诚实，消费层不诚实；不报错、不变红，只能靠门禁抓。

规则：
  G1 status 属于 degraded/stale/offline/error/missing/pending 且 sub_weight>0 → 权重置 0
  G2 日频子项 as_of 龄期 > 5 天且 sub_weight>0 → 权重置 0
  G3 维度分按剩余权重归一重算；coverage 改写为「实际计权/门禁前计权数」
  G4 综合分按维度 weight 重算；段位跨越只告警不改写

用法：
  python3 tools/healthcheck/freshness_gate.py --data-dir data          # 只报告
  python3 tools/healthcheck/freshness_gate.py --data-dir data --write  # 落盘
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

BAD_STATUS = {"degraded", "stale", "offline", "error", "missing", "pending", "retired", "moved"}
DAILY_TOL = 5
STAGE_BANDS = [("A", 0, 25), ("B", 25, 40), ("C", 40, 60), ("D", 60, 75), ("E", 75, 100.1)]


def _d(v):
    if not v:
        return None
    try:
        return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _stage(score: float) -> str:
    for name, lo, hi in STAGE_BANDS:
        if lo <= score < hi:
            return name
    return "?"


def gate(timing: dict, ssot: dict | None, today: date) -> tuple[dict, list[dict]]:
    actions: list[dict] = []
    dims = timing.get("dimensions") or {}
    ssot_status = str((ssot or {}).get("status") or "ok").lower()
    ssot_as_of = (ssot or {}).get("as_of")
    stored = dict((timing.get("_freshness_gate") or {}).get("coverage_denominator") or {})
    denoms: dict[str, int] = dict(stored)

    for dim_name, dim in dims.items():
        inds = dim.get("indicators") or {}
        if not inds:
            continue
        pre_active = [k for k, v in inds.items()
                      if isinstance(v, dict)
                      and float(v.get("sub_weight") or 0) > 0
                      and v.get("counted", True) is not False
                      and isinstance(v.get("score"), (int, float))]
        total = int(stored.get(dim_name) or len(pre_active))
        active = 0
        for key, ind in inds.items():
            if not isinstance(ind, dict):
                continue
            sw = float(ind.get("sub_weight") or 0)
            counted = ind.get("counted", True) is not False
            if sw <= 0 or not counted or not isinstance(ind.get("score"), (int, float)):
                continue
            reason = None
            status = str(ind.get("status") or "").lower()
            if key == "fear_greed_index" and ssot_status in BAD_STATUS:
                reason = f"真值源 status={ssot_status}（as_of={ssot_as_of}），旧值 {ind.get('value')} 不得计分"
            elif status in BAD_STATUS:
                reason = f"子项 status={status}"
            else:
                as_of = _d(ind.get("as_of") or ind.get("data_date"))
                freq = str(ind.get("freq") or "").lower()
                if as_of and (("日" in freq) or ("daily" in freq)):
                    age = (today - as_of).days
                    if age > DAILY_TOL:
                        reason = f"日频数据 as_of={as_of} 已 {age} 天未更新（容忍 {DAILY_TOL} 天）"
            if reason:
                ind["sub_weight"] = 0
                ind["counted"] = False
                ind["status"] = "offline" if ("真值源" in reason or status == "offline") else "stale"
                ind.setdefault("display", "数据待恢复")
                actions.append({"dimension": dim_name, "indicator": key,
                                "old_weight": sw, "new_weight": 0, "reason": reason})
            else:
                active += 1

        tw = ts = 0.0
        for ind in inds.values():
            if not isinstance(ind, dict):
                continue
            w = float(ind.get("sub_weight") or 0)
            s = ind.get("score")
            if w > 0 and isinstance(s, (int, float)):
                tw += w
                ts += w * s
        old_score = dim.get("score")
        new_score = round(ts / tw, 1) if tw > 0 else 50.0
        if old_score != new_score:
            actions.append({"dimension": dim_name, "indicator": "_score",
                            "old": old_score, "new": new_score, "reason": "按门禁后剩余权重重算"})
        dim["score"] = new_score
        if isinstance(dim.get("weight"), (int, float)):
            dim["weighted_score"] = round(new_score * dim["weight"] / 100, 2)
        dim["coverage"] = f"{active}/{total}"
        denoms[dim_name] = total
        if active < total:
            dim["degrade_level"] = "partial"
            dim["degrade_reason"] = f"{total - active} 个子项不可用，已置权重 0"
        else:
            dim["degrade_level"] = "full"
            dim["degrade_reason"] = "全部子项可用"

    old_comp = timing.get("composite_score")
    comp = round(sum(float(d.get("weighted_score") or 0) for d in dims.values() if isinstance(d, dict)), 1)
    old_stage, new_stage = timing.get("stage"), _stage(comp)
    timing["composite_score"] = comp
    if old_comp != comp:
        actions.append({"dimension": "_composite", "indicator": "_score",
                        "old": old_comp, "new": comp, "reason": "按维度权重重算"})
    if old_stage and old_stage != new_stage:
        print(f"!! 段位跨越：{old_stage} → {new_stage}（不自动改写 stage）", file=sys.stderr)
    elif not old_stage:
        timing["stage"] = new_stage

    timing["_freshness_gate"] = {
        "version": "P0-1/2026-12-04",
        "applied_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rules": ["G1_status_not_ok", "G2_daily_stale_gt_5d"],
        "coverage_denominator": denoms,
        "actions": actions,
        "note": "被置 0 的子项保留 value 供追溯，页面显示 display 文案；不得当作可用数据。",
    }
    return timing, actions


def patch_summary(data: Path, today: date) -> list[dict]:
    p = data / "dashboard_summary.json"
    if not p.exists():
        return []
    doc = json.loads(p.read_text(encoding="utf-8"))
    if doc.get("as_of"):
        return []
    doc["as_of"] = str(today)
    doc["as_of_basis"] = "与 timing_scores.update_date 同日；各层字段来源见 _field_sources"
    doc["_field_sources"] = {
        "L3_valuation.股权风险溢价": "asset_valuation.us_stock.erp（美股口径，勿与 A 股 ERP 混读）",
        "L3_valuation.巴菲特指标": "asset_valuation.us_stock.buffett_ratio（美股口径）",
    }
    tmp = p.with_name("dashboard_summary.tmp.json")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return [{"file": "dashboard_summary.json", "action": "补 as_of + _field_sources"}]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true", help="只断言干净：仍有降级/陈旧项在计分则 exit 1")
    args = ap.parse_args()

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

    today = _d(timing.get("update_date")) or date.today()
    if args.check:
        import copy
        _, probe = gate(copy.deepcopy(timing), ssot, today)
        if probe:
            print(f"CHECK FAIL: {len(probe)} 项降级/陈旧数据仍在计分", file=sys.stderr)
            for a in probe:
                print(f"  · {a['dimension']}.{a.get('indicator')}: {a.get('reason', '')}", file=sys.stderr)
            return 1
        print(f"CHECK PASS: 无降级/陈旧项在计分（update_date={today}）")
        return 0
    timing, actions = gate(timing, ssot, today)
    print(f"freshness_gate · update_date={today} · 动作 {len(actions)} 项")
    for a in actions:
        if a.get("indicator") == "_score":
            print(f"  · {a['dimension']}: {a['old']} → {a['new']}")
        else:
            print(f"  · {a['dimension']}.{a['indicator']}: 权重 {a['old_weight']} → 0（{a['reason']}）")
    print(f"  综合 {timing.get('composite_score')} 段位 {timing.get('stage')}")

    if not args.write:
        print("[dry-run] 未写盘")
        return 0

    if raw.lstrip().startswith("{\n") or raw.lstrip().startswith("{\r\n"):
        payload = json.dumps(timing, ensure_ascii=False, indent=2)
    else:
        payload = json.dumps(timing, ensure_ascii=False, separators=(",", ":"))
    if len(payload) < len(raw) * 0.9 or "dimensions" not in payload:
        print(f"ABORT: 内容异常 {len(raw)} → {len(payload)}", file=sys.stderr)
        return 9
    tmp = ts_path.with_name("timing_scores.tmp.json")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, ts_path)
    print("  已写盘 timing_scores.json")
    for e in patch_summary(data, today):
        print(f"  · {e['file']}: {e['action']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
