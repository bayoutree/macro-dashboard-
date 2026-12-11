#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""freshness_gate.py — 消费层双层门禁：G3 值日一致性 + G4 字段级 SLA + 防消音护栏

背景（2026-12-04 → 2026-12-10）：
  feargreed_pointer.json 已标 status=degraded / as_of=2026-11-18 / display=数据待恢复，
  但 timing_scores.json 情绪维度仍是 coverage=4/4、degrade_level=full，
  fear_greed_index 以 sub_weight=30.77 参与加权（83.73）。数据层诚实，消费层不诚实。

规则：
  G1 status 属于 degraded/stale/offline/error/missing/pending/meta_error 且 sub_weight>0 → 权重置 0
  G2 日频子项 as_of 龄期 > 容忍且 sub_weight>0 → 权重置 0
  G3 值/日期不一致：真值源当日已出新值，消费层旧值却盖新戳
     （market_breadth 12-04 实测：源 score=8.6，timing 里 advance_decline_ratio=66.6
     即 12-03 的值，as_of 却写成 12-04）。标 meta_error、权重置 0。
  G4 SLA 字段级陈旧：
     - 仍在计分的子项超 SLA → `--check` FAIL（不是只清零）
     - 已被排除计分的子项超 SLA → **必须**在 data/known_gaps.json 登记且未过期，才降为 warning；
       未登记或已过期 → 仍 FAIL。防「靠排除计分来消音」。
  G5 维度分按剩余权重归一重算；coverage 改写为「实际计权/门禁前计权数」
  G6 综合分按维度 weight 重算；段位跨越只告警不改写

SLA 口径：
  fear_greed_index / advance_decline_ratio ≤ 3 交易日
  margin_buying_ratio ≤ 5 交易日
  其余日频/周频 ≤ 5 交易日；月频 ≤ 45 自然日；季频 ≤ 120；年频 ≤ 400
  无频度标注按 45 自然日（从宽，不制造误报）

用法：
  python3 tools/healthcheck/freshness_gate.py --data-dir data
  python3 tools/healthcheck/freshness_gate.py --data-dir data --write
  python3 tools/healthcheck/freshness_gate.py --data-dir data --check
  python3 tools/healthcheck/freshness_gate.py --selftest
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BAD_STATUS = {"degraded", "stale", "offline", "error", "missing", "pending", "retired", "moved",
              "meta_error"}
DAILY_TOL = 5
VALUE_TOL = 0.05
STAGE_BANDS = [("A", 0, 25), ("B", 25, 40), ("C", 40, 60), ("D", 60, 75), ("E", 75, 100.1)]

SLA_TRADING = {
    "fear_greed_index": 3,
    "advance_decline_ratio": 3,
    "margin_buying_ratio": 5,
}
DEFAULT_TRADING_SLA = 5
MONTHLY_SLA = 45
QUARTERLY_SLA = 120
ANNUAL_SLA = 400

SRC_MAP = {
    "advance_decline_ratio": ("market_breadth.json", "latest", "date", "score"),
}

GAPS_FILE = "known_gaps.json"


def _d(v):
    if not v:
        return None
    try:
        return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _trading_days(d1: date, d2: date) -> int:
    if d2 <= d1:
        return 0
    n, cur = 0, d1
    while cur < d2:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def _stage(score: float) -> str:
    for name, lo, hi in STAGE_BANDS:
        if lo <= score < hi:
            return name
    return "?"


def load_sources(data: Path) -> dict:
    srcs = {}
    for key, spec in SRC_MAP.items():
        p = data / spec[0]
        if not p.exists():
            continue
        try:
            srcs[key] = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
    return srcs


def load_gaps(data: Path) -> dict:
    """known_gaps.json → {indicator: entry}

    该文件同时承载两套台账，互不干扰：
      gaps     —— 期次台账（CIO 2026-12-03 裁决 3），按「某期数据点永久不可算」登记
      sla_gaps —— SLA 豁免台账（本门禁），按「某指标当前不可用且超 SLA」登记，必须带 expires_at
    优先读 sla_gaps；缺失时退回 gaps（旧文件兼容）。文件缺失 → 空 dict（= 一律不豁免）。
    """
    p = data / GAPS_FILE
    if not p.exists():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    rows = doc.get("sla_gaps")
    if rows is None:
        rows = doc.get("gaps") or []
    out = {}
    for g in rows:
        if isinstance(g, dict) and g.get("indicator"):
            out[str(g["indicator"])] = g
    return out


def _gap_state(gaps: dict, key: str, today: date) -> tuple[bool, str]:
    """返回 (是否有效登记, 说明)"""
    g = gaps.get(key)
    if not g:
        return False, "未在 known_gaps.json 登记"
    exp = _d(g.get("expires_at"))
    if exp is None:
        return False, "known_gaps 缺 expires_at，视为未登记"
    if exp < today:
        return False, f"known_gaps 已于 {exp} 过期，强制升级为 FAIL"
    if not g.get("reason") or not g.get("owner"):
        return False, "known_gaps 缺 reason/owner，视为未登记"
    return True, f"已登记（owner={g.get('owner')}，expires={exp}）"


def _g3_check(key: str, ind: dict, srcs: dict) -> str | None:
    spec = SRC_MAP.get(key)
    if not spec or key not in srcs:
        return None
    node = (srcs[key].get(spec[1]) or {})
    src_date = _d(node.get(spec[2]))
    src_score = node.get(spec[3])
    if src_date is None or not isinstance(src_score, (int, float)):
        return None
    ind_as_of = _d(ind.get("as_of") or ind.get("data_date"))
    val = ind.get("value")
    if ind_as_of is None or not isinstance(val, (int, float)):
        return None
    if ind_as_of > src_date:
        return (f"时间戳超出真值源：消费层 as_of={ind_as_of}，"
                f"真值源最新 {src_date}（{spec[0]}），属张冠李戴")
    if ind_as_of == src_date and abs(float(val) - float(src_score)) > VALUE_TOL:
        return (f"值/日期不一致：as_of={ind_as_of} 但值 {val} ≠ 真值源当日 {src_score}"
                f"（{spec[0]}），疑为旧值盖新戳")
    if ind_as_of < src_date:
        return (f"值滞后：真值源已更新至 {src_date}，消费层仍停在 {ind_as_of}"
                f"（{spec[0]}）")
    return None


def _annotate_sla(inds: dict, today: date) -> None:
    for key, ind in inds.items():
        if not isinstance(ind, dict):
            continue
        as_of = _d(ind.get("as_of") or ind.get("data_date"))
        if not as_of:
            continue
        freq = str(ind.get("freq") or ind.get("frequency") or "").lower()
        if ("年" in freq) or ("annual" in freq) or ("year" in freq):
            age = (today - as_of).days
            sla = ANNUAL_SLA
        elif ("季" in freq) or ("quarter" in freq):
            age = (today - as_of).days
            sla = QUARTERLY_SLA
        elif ("月" in freq) or ("month" in freq):
            age = (today - as_of).days
            sla = MONTHLY_SLA
        elif ("日" in freq) or ("daily" in freq) or ("周" in freq) or ("week" in freq):
            age = _trading_days(as_of, today)
            sla = SLA_TRADING.get(key, DEFAULT_TRADING_SLA)
        else:
            # 无频度标注：按自然日、给月频口径（从宽），不制造误报
            age = (today - as_of).days
            sla = MONTHLY_SLA
        ind["age_days"] = age
        ind["sla_days"] = sla
        ind["sla_breach"] = age > sla


def gate(timing: dict, ssot: dict | None, today: date, srcs: dict | None = None,
         gaps: dict | None = None) -> tuple[dict, list[dict]]:
    actions: list[dict] = []
    sla_warnings: list[dict] = []
    gaps_used: list[dict] = []
    srcs = srcs or {}
    gaps = gaps or {}
    dims = timing.get("dimensions") or {}
    ssot_status = str((ssot or {}).get("status") or "ok").lower()
    ssot_as_of = (ssot or {}).get("as_of")
    stored = dict((timing.get("_freshness_gate") or {}).get("coverage_denominator") or {})
    denoms: dict[str, int] = dict(stored)

    for dim_name, dim in dims.items():
        inds = dim.get("indicators") or {}
        if not inds:
            continue
        _annotate_sla(inds, today)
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
            usable = sw > 0 and counted and isinstance(ind.get("score"), (int, float))
            if not usable:
                if ind.get("sla_breach"):
                    # 设计上就不计分的参考项（sub_weight=0、从未被判不可用、status 正常）
                    # 不属于「排除计分消音」，不参与缺口判定，避免把参考字段当断源报红
                    designed_out = (sw <= 0
                                    and ind.get("counted", True) is not False
                                    and str(ind.get("status") or "").lower() not in BAD_STATUS)
                    if designed_out:
                        ind["gap_registered"] = None
                        continue
                    ok_gap, why = _gap_state(gaps, key, today)
                    ind["gap_registered"] = ok_gap
                    if ok_gap:
                        sla_warnings.append({"dimension": dim_name, "indicator": key,
                                             "age_days": ind.get("age_days"),
                                             "sla_days": ind.get("sla_days"),
                                             "note": why})
                        gaps_used.append({"indicator": key, "why": why})
                    else:
                        # 防消音：排除计分 + 超 SLA + 未登记/已过期 → 照样 FAIL
                        actions.append({"dimension": dim_name, "indicator": key,
                                        "old_weight": sw, "new_weight": 0,
                                        "reason": f"SLA 超限（age_days={ind.get('age_days')} > "
                                                  f"sla_days={ind.get('sla_days')}；sub_weight={sw}，"
                                                  f"counted={ind.get('counted', True)}，"
                                                  f"status={ind.get('status')}，as_of={ind.get('as_of')}）且{why}"})
                continue
            reason = None
            status = str(ind.get("status") or "").lower()
            g3 = _g3_check(key, ind, srcs)
            if key == "fear_greed_index" and ssot_status in BAD_STATUS:
                reason = f"真值源 status={ssot_status}（as_of={ssot_as_of}），旧值 {ind.get('value')} 不得计分"
            elif status in BAD_STATUS:
                reason = f"子项 status={status}"
            elif g3:
                reason = g3
            elif ind.get("sla_breach"):
                reason = (f"SLA 超限：age_days={ind.get('age_days')} > "
                          f"sla_days={ind.get('sla_days')}（as_of={ind.get('as_of')}）")
            else:
                as_of = _d(ind.get("as_of") or ind.get("data_date"))
                freq = str(ind.get("freq") or "").lower()
                if as_of and (("日" in freq) or ("daily" in freq)):
                    age = (today - as_of).days
                    if age > DAILY_TOL:
                        reason = f"日频数据 as_of={as_of} 已 {age} 天未更新（容忍 {DAILY_TOL} 天）"
            if reason:
                if g3 and reason == g3:
                    ind["status"] = "meta_error"
                    ind["value_date_mismatch"] = True
                elif reason.startswith("SLA 超限"):
                    ind["status"] = "stale"
                else:
                    ind["status"] = "offline" if ("真值源" in reason or status == "offline") else "stale"
                ind["sub_weight"] = 0
                ind["counted"] = False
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
        "version": "P0-1/2026-12-10",
        "applied_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rules": ["G1_status_not_ok", "G2_daily_stale_gt_5d", "G3_value_date_mismatch",
                  "G4_field_sla", "G4_known_gaps_guard"],
        "sla_policy": {"trading": SLA_TRADING, "default_trading": DEFAULT_TRADING_SLA,
                       "monthly_natural": MONTHLY_SLA, "quarterly_natural": QUARTERLY_SLA,
                       "annual_natural": ANNUAL_SLA},
        "sla_warnings": sla_warnings,
        "known_gaps_used": gaps_used,
        "coverage_denominator": denoms,
        "actions": actions,
        "note": "被置 0 的子项保留 value 供追溯；排除计分不等于免检，超 SLA 必须在 known_gaps 登记且未过期。",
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


def selftest() -> int:
    today = date(2026, 12, 10)
    ok = True

    def chk(name, cond):
        nonlocal ok
        print(("  PASS " if cond else "  FAIL ") + name)
        ok = ok and cond

    def real(acts):
        """剔除 _score/_composite 这类重算留痕，只看真正的降级/超SLA动作"""
        return [a for a in acts
                if a.get("indicator") != "_score" and a.get("dimension") != "_composite"]

    bad = {"dimensions": {"sentiment": {"weight": 18, "indicators": {
        "fear_greed_index": {"value": 83.73, "score": 83.73, "sub_weight": 30.77,
                             "as_of": "2026-11-18", "freq": "daily", "status": "ok"},
        "advance_decline_ratio": {"value": 66.6, "score": 66.6, "sub_weight": 30.77,
                                  "as_of": "2026-12-04", "freq": "daily", "status": "ok"},
    }}}}
    srcs = {"advance_decline_ratio": {"latest": {"date": "2026-12-04", "score": 8.6}}}
    ssot = {"status": "degraded", "as_of": "2026-11-18"}
    out, acts = gate(copy.deepcopy(bad), ssot, today, srcs, {})
    inds = out["dimensions"]["sentiment"]["indicators"]
    chk("G1 降级源被清零", inds["fear_greed_index"]["sub_weight"] == 0
        and inds["fear_greed_index"]["counted"] is False)
    chk("G3 旧值盖新戳被识别", inds["advance_decline_ratio"].get("status") == "meta_error")
    chk("G4 输出 age_days/sla_days", inds["advance_decline_ratio"].get("sla_days") == 3)
    chk("动作被记录", len(acts) >= 3)

    # 防消音：已排除计分 + 超 SLA + 未登记 → 必须 FAIL
    excl = {"dimensions": {"sentiment": {"weight": 18, "indicators": {
        "fear_greed_index": {"value": 83.73, "score": 83.73, "sub_weight": 0,
                             "counted": False, "as_of": "2026-11-18", "freq": "daily",
                             "status": "offline"},
    }}}}
    _, a_unreg = gate(copy.deepcopy(excl), {"status": "degraded"}, today, {}, {})
    chk("未登记 known_gaps 的排除项超 SLA 必须 FAIL", len(real(a_unreg)) >= 1)

    # 已登记且未过期 → 降为 warning，不产生 action
    gaps = {"fear_greed_index": {"indicator": "fear_greed_index", "owner": "松子",
                                 "reason": "源端停写", "expires_at": "2027-01-09"}}
    out3, a_reg = gate(copy.deepcopy(excl), {"status": "degraded"}, today, {}, gaps)
    chk("已登记且未过期 → 不产生 action", len(real(a_reg)) == 0)
    chk("已登记项标记 gap_registered", out3["dimensions"]["sentiment"]["indicators"]
        ["fear_greed_index"].get("gap_registered") is True)

    # 已过期 → 升级为 FAIL
    gaps_exp = {"fear_greed_index": {"indicator": "fear_greed_index", "owner": "松子",
                                     "reason": "源端停写", "expires_at": "2026-12-01"}}
    _, a_exp = gate(copy.deepcopy(excl), {"status": "degraded"}, today, {}, gaps_exp)
    chk("known_gaps 过期 → 升级为 FAIL", len(real(a_exp)) >= 1)

    # 季频不能被当成月频误报（GDP 9-30 到 12-10 共 71 天，季频 SLA 120）
    qtr = {"dimensions": {"valuation": {"weight": 18, "indicators": {
        "gdp_yoy": {"value": 5.0, "score": 50.0, "sub_weight": 40,
                    "as_of": "2026-09-30", "freq": "季频", "status": "ok"},
    }}}}
    _, a_q = gate(copy.deepcopy(qtr), {"status": "ok"}, today, {}, {})
    chk("季频 71 天不误报", len(real(a_q)) == 0)

    good = {"dimensions": {"sentiment": {"weight": 18, "indicators": {
        "fear_greed_index": {"value": 40.0, "score": 40.0, "sub_weight": 50,
                             "as_of": "2026-12-10", "freq": "daily", "status": "ok"},
    }}}}
    _, acts2 = gate(copy.deepcopy(good), {"status": "ok", "as_of": "2026-12-10"}, today, {}, {})
    chk("健康输入 0 动作", len(real(acts2)) == 0)

    print("selftest:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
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
    srcs = load_sources(data)
    gaps = load_gaps(data)

    today = _d(timing.get("update_date")) or date.today()
    if args.check:
        # 校验用「数据日期与真实今天取较晚者」：流水线停摆时 update_date 会冻结，
        # 若仍按冻结日算龄期，断源将永远算不出来 —— 这正是要抓的场景
        chk_today = max(today, date.today())
        _, probe = gate(copy.deepcopy(timing), ssot, chk_today, srcs, gaps)
        if probe:
            print(f"CHECK FAIL: {len(probe)} 项降级/陈旧/值日不符/超SLA 数据仍在计分", file=sys.stderr)
            for a in probe:
                print(f"  · {a['dimension']}.{a.get('indicator')}: {a.get('reason', '')}", file=sys.stderr)
            return 1
        print(f"CHECK PASS: 无降级/陈旧/值日不符/超SLA 项在计分（update_date={today}）")
        return 0
    timing, actions = gate(timing, ssot, today, srcs, gaps)
    print(f"freshness_gate · update_date={today} · 动作 {len(actions)} 项")
    for a in actions:
        if a.get("indicator") == "_score":
            print(f"  · {a['dimension']}: {a['old']} → {a['new']}")
        else:
            print(f"  · {a['dimension']}.{a['indicator']}: 权重 {a['old_weight']} → 0（{a['reason']}）")
    gw = (timing.get("_freshness_gate") or {}).get("sla_warnings") or []
    if gw:
        print(f"  · SLA 已登记缺口 {len(gw)} 项（不阻断）：")
        for w in gw:
            print(f"      {w['dimension']}.{w['indicator']}: {w['age_days']}/{w['sla_days']} 日 · {w['note']}")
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
