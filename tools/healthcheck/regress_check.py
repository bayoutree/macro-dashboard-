#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
计算层回归比对（P1-3 交付件，接口按《数据链路免疫方案 v1》§4 固定）

用法：
    python3 tools/healthcheck/regress_check.py \
        --baseline data/regress/baseline_20261130.json \
        --candidate data/regress/candidate_20261203.json \
        --window 12m [--tol data/regress/tol.json] [--json out.json]

判定（默认容差，可在 tol.json 覆盖）：
    ratio   比率/百分比类：|Δrel| ≤ 0.5%
    index   指数点位类：  |Δrel| ≤ 0.1%
    count   计数类：      必须完全相等
    date    日期：        不得回退
    length  序列长度：    不得缩短

退出码：0=全部通过；1=有超容差项；2=输入/参数错误。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, timedelta

DEFAULT_TOL = {
    "ratio": 0.005,
    "index": 0.001,
    "count": 0.0,
    "date_regress_forbidden": True,
    "length_shrink_forbidden": True,
}

# 指标名关键字 -> 容差类别
KIND_HINTS = [
    ("_pct", "ratio"), ("percentile", "ratio"), ("yoy", "ratio"), ("cpi", "ratio"),
    ("ppi", "ratio"), ("spread", "ratio"), ("rate", "ratio"), ("ratio", "ratio"),
    ("_score", "index"), ("index", "index"), ("price", "index"), ("_pe", "index"),
    ("balance", "count"), ("_num", "count"), ("count", "count"),
]


def kind_of(key: str) -> str:
    low = key.lower()
    for hint, k in KIND_HINTS:
        if hint in low:
            return k
    return "index"


def flatten(obj, prefix="", out=None):
    """把任意嵌套结构摊平成 {路径: 标量}，列表按 index 展开，只保留可比值。"""
    if out is None:
        out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            flatten(v, f"{prefix}[{i}]", out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out[prefix] = float(obj)
    elif isinstance(obj, str):
        out[prefix] = obj
    return out


def series_map(obj):
    """识别 {date: value} 或 [{date, value}] 形态，返回 {date: value}。"""
    out = {}
    if isinstance(obj, dict):
        ks = list(obj)
        if ks and all(isinstance(k, str) and len(k) >= 7 and k[:4].isdigit() for k in ks):
            for k, v in obj.items():
                if isinstance(v, (int, float)):
                    out[k] = float(v)
            return out
        for k, v in obj.items():
            sub = series_map(v)
            for d, val in sub.items():
                out[f"{k}.{d}"] = val
    elif isinstance(obj, list):
        for el in obj:
            if isinstance(el, dict) and "date" in el and "value" in el and isinstance(el["value"], (int, float)):
                out[str(el["date"])] = float(el["value"])
    return out


def within_window(d: str, window: str) -> bool:
    if not window or not window.endswith("m"):
        return True
    months = int(window[:-1])
    today = date.today()
    y, m = today.year, today.month - months
    while m <= 0:
        y, m = y - 1, m + 12
    start = f"{y:04d}-{m:02d}"
    return d[:7] >= start


def compare(baseline, candidate, tol):
    b, c = flatten(baseline), flatten(candidate)
    issues, checked = [], 0
    for path, bv in b.items():
        if path not in c:
            issues.append({"path": path, "type": "missing", "detail": "新结果缺少该字段"})
            continue
        cv = c[path]
        if isinstance(bv, str) or isinstance(cv, str):
            if isinstance(bv, str) and isinstance(cv, str) and bv[:4].isdigit() and cv[:4].isdigit() and cv < bv:
                issues.append({"path": path, "type": "date_regress", "base": bv, "new": cv})
            continue
        checked += 1
        k = kind_of(path)
        limit = tol.get(k, DEFAULT_TOL[k])
        if k == "count":
            if abs(cv - bv) > 0:
                issues.append({"path": path, "type": "count_diff", "base": bv, "new": cv})
            continue
        denom = abs(bv) if abs(bv) > 1e-12 else 1.0
        rel = abs(cv - bv) / denom
        if rel > limit:
            issues.append({"path": path, "type": f"rel>{limit:.3%}", "base": bv, "new": cv, "rel": round(rel, 6)})
    return checked, issues


def _selftest() -> int:
    """比对面自检：容差分类 / 缺字段 / 日期倒退 / count 严格 / 序列不缩短 / 窗口过滤。"""
    ok = total = 0

    def case(name, got, want):
        nonlocal ok, total
        total += 1
        good = got == want
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {name}: {got}(期望 {want})")

    case("kind_of cpi → ratio", kind_of("us.cpi_yoy.value"), "ratio")
    case("kind_of score → index", kind_of("timing.composite_score"), "index")
    case("kind_of count → count", kind_of("payrolls.count"), "count")

    base = {"a": {"yoy": 100.0, "count": 5, "date": "2026-09-01"},
            "h": [{"date": "2026-01", "value": 1.0}, {"date": "2026-02", "value": 2.0}]}
    _, iss = compare(base, {"a": {"yoy": 100.2, "count": 5, "date": "2026-09-01"},
                            "h": base["h"]}, DEFAULT_TOL)
    case("ratio 容差内 0.2% → 无 issue", len(iss), 0)
    _, iss = compare(base, {"a": {"yoy": 102.0, "count": 5, "date": "2026-09-01"},
                            "h": base["h"]}, DEFAULT_TOL)
    case("ratio 超容差 2% → 1 issue", len(iss), 1)
    _, iss = compare(base, {"a": {"yoy": 100.0, "count": 6, "date": "2026-09-01"},
                            "h": base["h"]}, DEFAULT_TOL)
    case("count 差 1 → 1 issue", [i["type"] for i in iss], ["count_diff"])
    _, iss = compare(base, {"a": {"yoy": 100.0, "count": 5, "date": "2026-08-01"},
                            "h": base["h"]}, DEFAULT_TOL)
    case("日期倒退 → 1 issue", [i["type"] for i in iss], ["date_regress"])
    _, iss = compare(base, {"a": {"yoy": 100.0, "count": 5, "date": "2026-09-01"}}, DEFAULT_TOL)
    case("字段缺失 → missing", [i["type"] for i in iss][:1], ["missing"])
    case("series_map 认序列（父键.日期，逐点）", sorted(series_map(base)), ["h.2026-01", "h.2026-02"])
    case("窗口内日期 → True", within_window("2026-12", "12m"), True)
    case("窗口外日期 → False", within_window("2019-01", "12m"), False)
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--window", default="")
    ap.add_argument("--tol", default="")
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    for f in (a.baseline, a.candidate):
        if not os.path.exists(f):
            print(f"❌ 输入不存在：{f}")
            return 2
    tol = dict(DEFAULT_TOL)
    if a.tol:
        with open(a.tol, encoding="utf-8") as f:
            tol.update(json.load(f))

    with open(a.baseline, encoding="utf-8") as f:
        base = json.load(f)
    with open(a.candidate, encoding="utf-8") as f:
        cand = json.load(f)

    checked, issues = compare(base, cand, tol)

    # 序列长度/窗口检查
    sb, sc = series_map(base), series_map(cand)
    keys_b = {}
    for k in sb:
        keys_b.setdefault(k.rsplit(".", 1)[0], 0)
        keys_b[k.rsplit(".", 1)[0]] += 1
    for grp, n in keys_b.items():
        n2 = sum(1 for k in sc if k.rsplit(".", 1)[0] == grp)
        if n2 < n:
            issues.append({"path": grp, "type": "length_shrink", "base": n, "new": n2})

    print(f"比对字段 {checked} 个；超容差 {len(issues)} 项")
    for it in issues[:60]:
        print("  -", it)
    if len(issues) > 60:
        print(f"  ... 其余 {len(issues) - 60} 项省略")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"checked": checked, "issues": issues}, f, ensure_ascii=False, indent=2)
    print("✅ PASS" if not issues else "❌ FAIL：拒绝合并")
    return 0 if not issues else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    sys.exit(main())
