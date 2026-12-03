#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警降噪周报（队列第 18 项）

问题
----
告警太多等于没有告警。现在每天 11 WARN + 3 FAIL 重复报同一批指标（treasury_* 的 lag=1d、
gdp 的「期次落后 1 期」是发布节奏而非故障），人必然滑过去 —— 这就是「数据总出问题却没人管」的机制。

本脚本做的是**统计而不是拍脑袋**：
  1. 按指标统计近 N 天出现在 WARN/FAIL 里的次数、状态、是否连续同态
  2. 连续 ≥3 天同指标同状态且 detail 无实质变化 → 判「可降噪」（合并为周报 / 静默但保留计数）
  3. 期间发生过的**状态跃变**（WARN→FAIL、FAIL→WARN、消失后复现）→ 判「必须保留即时告警」
  4. 输出周报 md + json：噪声 top、可降噪清单、必须保留清单、数据样本天数（不足要明说）

口径
----
- 只读 `data/health_snapshot/history/*.json`（每日快照）与 `data/health_snapshot/alerts/*.json`（实发告警）
- 不读线上页面；不做阈值判定（阈值归 freshness_manifest）
- 样本 < 3 天时**不下降噪结论**，只报原始计数（避免 1 天样本得出"稳定"的假结论）

用法：
  python3 tools/healthcheck/alert_weekly.py                # 近 7 天
  python3 tools/healthcheck/alert_weekly.py --days 14
  python3 tools/healthcheck/alert_weekly.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HIST = os.path.join(ROOT, "data", "health_snapshot", "history")
ALERTS = os.path.join(ROOT, "data", "health_snapshot", "alerts")
OUT_JSON = os.path.join(ROOT, "data", "alert_weekly.json")
OUT_MD_DIR = os.path.join(os.path.dirname(ROOT), "月度巡检", "2026-12")
MIN_DAYS = 3
QUIET_RUN = 3


def _load(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _state(detail):
    """从 detail 首段取状态词（STALE / GAP / FAIL / WATCH / FRESH…）。"""
    head = str(detail or "").split("|")[0].strip().split()[0] if detail else ""
    return head or "UNKNOWN"


def load_days(days):
    """返回 [(date, {target: [(level, state, code)]})]，按日期升序。"""
    out = []
    if not os.path.isdir(HIST):
        return out
    files = sorted(f for f in os.listdir(HIST) if f.endswith(".json"))
    keep = files[-days:]
    for fn in keep:
        doc = _load(os.path.join(HIST, fn), {}) or {}
        per = defaultdict(list)
        for lvl, key in (("FAIL", "fail_items"), ("WARN", "warn_items")):
            for it in doc.get(key, []) or []:
                tgt = it.get("target") or it.get("code")
                per[tgt].append((lvl, _state(it.get("detail")), it.get("code")))
        out.append((fn.replace(".json", ""), dict(per)))
    return out


def analyse(days=7, history=None):
    hist = history if history is not None else load_days(days)
    targets = defaultdict(lambda: {"days": [], "states": [], "levels": [], "codes": set()})
    for d, per in hist:
        for tgt, items in per.items():
            rec = targets[tgt]
            rec["days"].append(d)
            lvls = [i[0] for i in items]
            sts = [i[1] for i in items]
            rec["levels"].append("FAIL" if "FAIL" in lvls else "WARN")
            rec["states"].append("/".join(sorted(set(sts))))
            rec["codes"].update(i[2] for i in items if i[2])

    n_days = len(hist)
    rows = []
    for tgt, rec in targets.items():
        count = len(rec["days"])
        longest = _longest_run(rec["states"])
        level_flips = sum(1 for a, b in zip(rec["levels"], rec["levels"][1:]) if a != b)
        state_flips = sum(1 for a, b in zip(rec["states"], rec["states"][1:]) if a != b)
        # 降噪判据：连续同态天数够长 + 期间无状态跃变 + 一直只是 WARN
        quietable = (n_days >= MIN_DAYS and longest >= QUIET_RUN
                     and state_flips == 0 and "FAIL" not in rec["levels"])
        must_keep = (level_flips > 0 or "FAIL" in rec["levels"]
                     or (count < n_days and count > 0))  # 消失后复现也要留
        rows.append({
            "target": tgt, "days_present": count, "sample_days": n_days,
            "longest_same_state_run": longest,
            "levels": rec["levels"], "states": rec["states"],
            "level_flips": level_flips, "state_flips": state_flips,
            "codes": sorted(rec["codes"]),
            "verdict": ("must_keep" if must_keep else
                        ("quietable" if quietable else "watch")),
            "reason": ("出现 FAIL 或状态跃变，必须保留即时告警" if must_keep else
                       (f"连续 {longest} 天同一状态且无跃变，可合并周报" if quietable
                        else ("样本不足或未达连续阈值" if n_days < MIN_DAYS else "待观察"))),
        })
    rows.sort(key=lambda r: (-r["days_present"], r["target"]))

    # 实发告警与未送达
    sent = []
    if os.path.isdir(ALERTS):
        for fn in sorted(os.listdir(ALERTS))[-days:]:
            doc = _load(os.path.join(ALERTS, fn), {}) or {}
            for a in doc.get("alerts", []) or []:
                sent.append({"date": doc.get("date"), "severity": a.get("severity"),
                             "alert_id": a.get("alert_id"), "items": len(a.get("items", []) or [])})
    und = _load(os.path.join(ROOT, "data", "health_snapshot", "undelivered.json"), {}) or {}
    und_items = und.get("items") if isinstance(und, dict) else (und or [])

    return {
        "generated_at": datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
        "window_days_requested": days,
        "sample_days_available": n_days,
        "sample_sufficient": n_days >= MIN_DAYS,
        "rule": {"min_days": MIN_DAYS, "quiet_run": QUIET_RUN},
        "summary": {
            "distinct_targets": len(rows),
            "must_keep": sum(1 for r in rows if r["verdict"] == "must_keep"),
            "quietable": sum(1 for r in rows if r["verdict"] == "quietable"),
            "watch": sum(1 for r in rows if r["verdict"] == "watch"),
            "alerts_sent": len(sent),
            "undelivered": len(und_items or []),
        },
        "targets": rows,
        "alerts_sent": sent,
        "undelivered": und_items,
        "conclusion": _conclusion(n_days, rows),
    }


def _longest_run(states):
    best = cur = 1 if states else 0
    for a, b in zip(states, states[1:]):
        cur = cur + 1 if a == b else 1
        best = max(best, cur)
    return best


def _conclusion(n_days, rows):
    if n_days < MIN_DAYS:
        return (f"样本仅 {n_days} 天（需 ≥{MIN_DAYS} 天）：本期只出原始计数，**不下降噪结论**。"
                "下周同一脚本复跑即可出结论。")
    q = [r["target"] for r in rows if r["verdict"] == "quietable"]
    k = [r["target"] for r in rows if r["verdict"] == "must_keep"]
    return (f"{len(rows)} 个指标反复出现：可降噪 {len(q)} 个（{('、'.join(q[:8]) or '无')}），"
            f"必须保留即时告警 {len(k)} 个（{('、'.join(k[:8]) or '无')}）。")


def write_md(rep, path):
    L = []
    L.append(f"# 告警降噪周报（近 {rep['window_days_requested']} 天）")
    L.append("")
    L.append(f"生成：{rep['generated_at']} ｜ 样本天数：{rep['sample_days_available']} 天")
    L.append("")
    L.append("## 结论")
    L.append("")
    L.append(rep["conclusion"])
    L.append("")
    s = rep["summary"]
    L.append(f"- 反复出现的指标：**{s['distinct_targets']}** 个")
    L.append(f"- 必须保留即时告警：**{s['must_keep']}** 个（有 FAIL 或状态跃变）")
    L.append(f"- 可降噪（连续同态、只有 WARN）：**{s['quietable']}** 个")
    L.append(f"- 期间实发告警：**{s['alerts_sent']}** 条；未送达留痕：**{s['undelivered']}** 条")
    L.append("")
    L.append("## 明细（按出现天数排序）")
    L.append("")
    L.append("| 指标 | 出现/样本 | 最长连续同态 | 状态序列 | 跃变 | 判定 | 依据 |")
    L.append("|---|---|---|---|---|---|---|")
    for r in rep["targets"]:
        seq = "→".join(f"{l[:1]}:{st}" for l, st in zip(r["levels"], r["states"]))
        L.append(f"| {r['target']} | {r['days_present']}/{r['sample_days']} | "
                 f"{r['longest_same_state_run']} | {seq} | "
                 f"L{r['level_flips']}/S{r['state_flips']} | {r['verdict']} | {r['reason']} |")
    L.append("")
    L.append("## 降噪规则（可审计）")
    L.append("")
    L.append(f"- 样本不足 {MIN_DAYS} 天：只报计数，不下结论（避免 1 天样本得出「稳定」的假结论）")
    L.append(f"- 可降噪 = 连续 ≥{QUIET_RUN} 天同一状态 + 期间状态零跃变 + 全程只有 WARN")
    L.append("- 出现 FAIL、或 WARN↔FAIL 跃变、或消失后复现 → 一律 must_keep，不许合并")
    L.append("")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    return path


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)

    if a.selftest:
        ok = total = 0
        # 造 5 天历史：A 连续同态 WARN（可降噪）；B 有 WARN→FAIL 跃变（必须留）；C 消失后复现（必须留）
        hist = []
        for i, d in enumerate(["2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]):
            per = {}
            per["A"] = [("WARN", "WATCH", "HC-D-010")]
            if i < 2 or i >= 3:
                per["B"] = [("FAIL" if i >= 3 else "WARN", "STALE", "HC-D-001")]
            if i != 2:
                per["C"] = [("WARN", "GAP", "HC-D-050")]
            hist.append((d, per))
        rep = analyse(history=hist)
        idx = {r["target"]: r for r in rep["targets"]}
        checks = [("A", "quietable"), ("B", "must_keep"), ("C", "must_keep")]
        for tgt, want in checks:
            total += 1
            got = idx.get(tgt, {}).get("verdict")
            ok += got == want
            print(f"  [{'OK' if got == want else 'NG'}] {tgt} 判定={got} 期望={want}")
        total += 1
        short = analyse(history=hist[:2])
        ok += short["conclusion"].startswith("样本仅")
        print(f"  [{'OK' if short['conclusion'].startswith('样本仅') else 'NG'}] 样本不足时不下降噪结论")
        print(f"selftest: {ok}/{total}")
        return 0 if ok == total else 1

    rep = analyse(days=a.days)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    md = write_md(rep, os.path.join(OUT_MD_DIR, "告警降噪周报_20261203.md"))
    s = rep["summary"]
    print("== 告警降噪周报")
    print(f"样本 {rep['sample_days_available']} 天 · 指标 {s['distinct_targets']} · "
          f"必须保留 {s['must_keep']} · 可降噪 {s['quietable']} · 待观察 {s['watch']}")
    print(f"  {rep['conclusion']}")
    print(f"报告：{os.path.relpath(OUT_JSON, ROOT)} / {md}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
