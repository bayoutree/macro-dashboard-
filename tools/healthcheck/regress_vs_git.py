#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""计算层回归 harness · CI 版（队列第 16 项）

方案 §4 要求：raw 快照 → 同一快照双跑 HEAD~1 与新代码 → 逐指标比对，超容差 CI 红。

CI 里没有「旧代码」可跑，但**有旧数据**：把 HEAD~1 提交里的 data/*.json 取出来当 baseline，
用当前工作区文件当 candidate，逐文件走 regress_check 的同一套容差规则。
这抓的是「本次改动把某个指标的值/序列改坏」——正是「我方脚本错 126 天」那类事故的形状。

用法：
  python3 tools/healthcheck/regress_vs_git.py                 # 默认对比 HEAD~1 → 工作区
  python3 tools/healthcheck/regress_vs_git.py --rev HEAD~5
  python3 tools/healthcheck/regress_vs_git.py --selftest      # 造 3 个场景验证判定
退出码：0=全绿；1=超容差/序列缩短/日期回退；2=环境问题（无 git / 无基线）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools", "healthcheck"))
import regress_check as RC  # noqa: E402

# 参与回归的关键数据文件（门禁关心的指标载体）
TARGETS = [
    "data/timing_scores.json",
    "data/cycle_position_v3.json",
    "data/us_macro.json",
    "data/feargreed_pointer.json",
    "data/break_net_asset_rate.json",
    "data/all_a_gxl_spread.json",
    "macro-econ-dashboard/data/indicators.json",
]


def git_show(rev: str, path: str):
    try:
        out = subprocess.run(["git", "-C", ROOT, "show", f"{rev}:{path}"],
                             capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            return None
        return json.loads(out.stdout)
    except Exception:
        return None


ALLOW_PATH = os.path.join(ROOT, "data", "regress_allowlist.json")


def _allow() -> list:
    """人工登记的有意变更（带原因/到期日）。没有台账就一条都不放行。"""
    try:
        items = json.load(open(ALLOW_PATH, encoding="utf-8")).get("allowed", [])
    except Exception:
        return []
    # 到期自动失效：until 之后不再豁免（条目保留，便于追溯）
    today = dt.date.today().isoformat()
    return [a for a in items if not a.get("until") or str(a["until"]) >= today]


def _intended(file: str, issue: dict, allow: list) -> dict | None:
    for a in allow:
        if a.get("file") != file:
            continue
        pre = a.get("path_prefix") or ""
        if not pre or str(issue.get("path", "")).startswith(pre):
            return a
    return None


def run(rev: str = "HEAD~1", targets=None) -> dict:
    targets = targets or TARGETS
    rows = []
    for rel in targets:
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            rows.append({"file": rel, "status": "skip", "why": "工作区无此文件"})
            continue
        base = git_show(rev, rel)
        if base is None:
            rows.append({"file": rel, "status": "skip", "why": f"{rev} 无此文件（新增文件不比对）"})
            continue
        cand = json.load(open(p, encoding="utf-8"))
        checked, issues = RC.compare(base, cand, RC.DEFAULT_TOL)
        # 序列长度不得缩短
        sb, sc = RC.series_map(base), RC.series_map(cand)
        groups = {}
        for k in sb:
            groups.setdefault(k.rsplit(".", 1)[0], 0)
            groups[k.rsplit(".", 1)[0]] += 1
        for grp, n in groups.items():
            n2 = sum(1 for k in sc if k.rsplit(".", 1)[0] == grp)
            if n2 < n:
                issues.append({"path": grp, "type": "length_shrink", "base": n, "new": n2})
        allow = _allow()
        intended = []
        if allow:
            keep = []
            for it in issues:
                a = _intended(rel, it, allow)
                (intended if a else keep).append({**it, "reason": a.get("reason"), "until": a.get("until")} if a else it)
            issues = keep
        rows.append({"file": rel, "status": "fail" if issues else "pass",
                     "checked": checked, "issues": issues[:40], "n_issues": len(issues),
                     "intended": intended[:20], "n_intended": len(intended)})
    return {"rev": rev, "rows": rows,
            "summary": {"files": len(rows),
                        "pass": sum(1 for r in rows if r["status"] == "pass"),
                        "fail": sum(1 for r in rows if r["status"] == "fail"),
                        "skip": sum(1 for r in rows if r["status"] == "skip"),
                        "intended": sum(r.get("n_intended", 0) for r in rows)}}


def selftest() -> int:
    """三个场景：值超容差→fail、序列缩短→fail、完全一致→pass"""
    ok = 0
    base = {"a": {"value": 100.0, "history": [{"date": "2026-01", "value": 1.0},
                                              {"date": "2026-02", "value": 2.0}]}}
    cases = [
        ("值超容差（ratio 0.5%）", {"a": {"value": 102.0, "history": base["a"]["history"]}}, "fail"),
        ("序列缩短", {"a": {"value": 100.0, "history": base["a"]["history"][:1]}}, "fail"),
        ("完全一致", {"a": {"value": 100.0, "history": base["a"]["history"]}}, "pass"),
    ]
    for name, cand, want in cases:
        checked, issues = RC.compare(base, cand, RC.DEFAULT_TOL)
        sb, sc = RC.series_map(base), RC.series_map(cand)
        groups = {}
        for k in sb:
            groups.setdefault(k.rsplit(".", 1)[0], 0)
            groups[k.rsplit(".", 1)[0]] += 1
        for grp, n in groups.items():
            n2 = sum(1 for k in sc if k.rsplit(".", 1)[0] == grp)
            if n2 < n:
                issues.append({"path": grp, "type": "length_shrink"})
        got = "fail" if issues else "pass"
        good = got == want
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {name}: {got}(期望 {want})")
    # ---- 有意变更台账（allowlist）：到期自动失效 + file/path_prefix 精确匹配 ----
    import tempfile
    global ALLOW_PATH
    old_allow = ALLOW_PATH
    tmp = tempfile.mkdtemp()
    ALLOW_PATH = os.path.join(tmp, "allow.json")
    today = dt.date.today()
    json.dump({"allowed": [
        {"file": "data/x.json", "path_prefix": "a.history", "reason": "有效",
         "until": (today + dt.timedelta(days=3)).isoformat()},
        {"file": "data/x.json", "path_prefix": "a.value", "reason": "已过期",
         "until": (today - dt.timedelta(days=1)).isoformat()},
        {"file": "data/z.json", "path_prefix": "", "reason": "无到期日（整文件放行）"},
    ]}, open(ALLOW_PATH, "w", encoding="utf-8"))
    allow = _allow()
    allow_cases = [
        ("未到期条目保留", any(a.get("reason") == "有效" for a in allow), True),
        ("无 until 条目保留", any(a.get("reason") == "无到期日（整文件放行）" for a in allow), True),
        ("已到期条目自动失效", any(a.get("reason") == "已过期" for a in allow), False),
        ("file+path_prefix 命中", bool(_intended("data/x.json", {"path": "a.history.0.value"}, allow)), True),
        ("file 不同不命中", bool(_intended("data/y.json", {"path": "a.history.0.value"}, allow)), False),
        ("前缀不匹配不命中", bool(_intended("data/x.json", {"path": "b.history.0.value"}, allow)), False),
    ]
    for name, got, want in allow_cases:
        good = got == want
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {name}: {got}(期望 {want})")
    ALLOW_PATH = old_allow
    total = len(cases) + len(allow_cases)
    print(f"selftest: {ok}/{total}")
    return 0 if ok == total else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rev", default="HEAD~1")
    ap.add_argument("--json", default="")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    doc = run(a.rev)
    for r in doc["rows"]:
        if r["status"] == "skip":
            print(f"[skip] {r['file']}：{r['why']}")
            continue
        print(f"[{r['status']}] {r['file']}：比对 {r['checked']} 字段，超容差 {r['n_issues']}")
        for it in r["issues"][:8]:
            print(f"    - {it}")
    s = doc["summary"]
    print(f"回归 {s['files']} 文件：pass {s['pass']} / fail {s['fail']} / skip {s['skip']}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
    if s["pass"] == 0 and s["skip"] == s["files"]:
        print("⚠️ 无可比文件（首次提交或 rev 不可用）")
        return 2
    return 1 if s["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
