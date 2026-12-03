#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全量 self-test（队列第 18 项）

一键跑遍仓内所有带自测的门禁/体检器，把「我自己手工验过」变成「任何人都能复跑」。

规则
----
- 发现：`tools/healthcheck/**`、`scripts/**`、仓根下名字含 check/guard/gate/audit/regress/test 的 .py
- 支持 `--selftest` 或 `--self-test` 的 → 实跑，判 exit 0
- 不支持的 → 记 `NO_SELFTEST`（覆盖缺口，列出来，不静默），不计失败
- 有 FAIL 或超时 → 本脚本 exit 1

产物：data/selftest_all.json
用法：
  python3 tools/healthcheck/selftest_all.py            # 全跑
  python3 tools/healthcheck/selftest_all.py --strict   # 覆盖缺口也算失败
  python3 tools/healthcheck/selftest_all.py --selftest # 自测（用临时夹具）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "data", "selftest_all.json")
NAME_RE = re.compile(r"(check|guard|gate|audit|regress|test|shadow|matrix|sweep|consistency|diff)", re.I)
DIRS = ["tools/healthcheck", "scripts", "."]


def discover():
    found = []
    for d in DIRS:
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base)):
            if not fn.endswith(".py") or not NAME_RE.search(fn):
                continue
            rel = os.path.normpath(os.path.join(d, fn)).replace("\\", "/").lstrip("./")
            if rel in ("tools/healthcheck/selftest_all.py",):
                continue
            found.append(rel)
    return found


def selftest_flag(path):
    src = open(os.path.join(ROOT, path), encoding="utf-8").read()
    if re.search(r"--self-test\b", src):
        return "--self-test"
    if re.search(r"--selftest\b", src):
        return "--selftest"
    return None


def run(path, flag, timeout=180):
    t0 = time.time()
    try:
        r = subprocess.run([sys.executable, path, flag], cwd=ROOT, capture_output=True,
                           text=True, timeout=timeout)
        return {"file": path, "flag": flag, "exit": r.returncode,
                "secs": round(time.time() - t0, 1),
                "ok": r.returncode == 0,
                "tail": (r.stdout or r.stderr).strip().splitlines()[-3:]}
    except subprocess.TimeoutExpired:
        return {"file": path, "flag": flag, "exit": None, "secs": timeout,
                "ok": False, "tail": [f"超时 {timeout}s"]}


def run_all():
    rows, gaps = [], []
    for p in discover():
        flag = selftest_flag(p)
        if not flag:
            gaps.append(p)
            continue
        rows.append(run(p, flag))
    summary = {
        "scanned": len(rows) + len(gaps),
        "with_selftest": len(rows),
        "passed": sum(1 for r in rows if r["ok"]),
        "failed": sum(1 for r in rows if not r["ok"]),
        "no_selftest": len(gaps),
        "total_secs": round(sum(r["secs"] for r in rows), 1),
    }
    report = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "summary": summary,
              "results": rows, "coverage_gaps": gaps}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return report


def main(argv):
    if "--selftest" in argv:
        import tempfile
        ok = total = 0
        tmp = tempfile.mkdtemp()
        good = os.path.join(tmp, "demo_check.py")
        with open(good, "w") as f:
            f.write("import sys\nsys.exit(0)\n")
        bad = os.path.join(tmp, "demo_guard.py")
        with open(bad, "w") as f:
            f.write("import sys\nsys.exit(3)\n")
        for path, want in ((good, True), (bad, False)):
            total += 1
            r = run(path, "--selftest", timeout=30)
            got = r["ok"]
            ok += got == want
            print(f"  [{'OK' if got == want else 'NG'}] {os.path.basename(path)} exit={r['exit']} "
                  f"判通过={got} 期望={want}")
        total += 1
        got = selftest_flag("tools/healthcheck/immunity_gate.py")
        ok += got == "--selftest"
        print(f"  [{'OK' if got == '--selftest' else 'NG'}] 参数识别：immunity_gate → {got}")
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        print(f"selftest: {ok}/{total}")
        return 0 if ok == total else 1

    rep = run_all()
    s = rep["summary"]
    print("== 全量 self-test")
    print(f"扫描 {s['scanned']} 个 · 有自测 {s['with_selftest']}（通过 {s['passed']} / 失败 {s['failed']}）"
          f" · 覆盖缺口 {s['no_selftest']} · 耗时 {s['total_secs']}s")
    for r in rep["results"]:
        if not r["ok"]:
            print(f"  [FAIL] {r['file']} {r['flag']} exit={r['exit']} {' | '.join(r['tail'])}")
    if rep["coverage_gaps"]:
        print("  覆盖缺口（无自测）：" + "、".join(os.path.basename(x) for x in rep["coverage_gaps"]))
    print(f"报告：{os.path.relpath(OUT, ROOT)}")
    bad = s["failed"] + (s["no_selftest"] if "--strict" in argv else 0)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
