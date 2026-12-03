#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
writer 校验（免疫方案 v1.1 队列第 3 项，治「幻影门禁」）

对 manifest 每条 active 登记，找出真实写入方（脚本 + 函数）：
  1. 在 scripts/、macro-econ-dashboard/scripts/、tools/ 下扫 .py；
  2. 脚本里出现该数据文件 basename，且存在真实写盘调用（json.dump / save_json / write_text / to_json / to_csv）；
  3. 用 AST 定位写盘调用所在的函数名。

判定：找不到任何「提到该文件且会写盘」的脚本 → FAIL（门禁指向不存在的写入方）。
输出：data/writer_audit.json；退出码 0=无 FAIL。
"""

from __future__ import annotations

import ast
import json
import os
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")
OUT = os.path.join(ROOT, "data", "writer_audit.json")
SCAN_DIRS = ("scripts", "macro-econ-dashboard/scripts", "tools")
WRITE_CALLS = {"dump", "dumps", "to_json", "to_csv", "write_text", "write", "savez"}


def iter_py():
    for d in SCAN_DIRS:
        base = os.path.join(ROOT, d)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [x for x in dirnames if x not in (".git", "node_modules", "__pycache__")]
            for fn in filenames:
                if fn.endswith(".py"):
                    yield os.path.join(dirpath, fn)


def analyse(path):
    """返回 (源码行, [(函数名, 起, 止)], [写盘调用行号])。"""
    try:
        src = open(path, encoding="utf-8", errors="ignore").read()
        tree = ast.parse(src)
    except Exception:
        return [], [], []
    lines = src.splitlines()
    funcs, wlines = [], []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.append((node.name, node.lineno, max(getattr(n, "lineno", node.lineno) for n in ast.walk(node))))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in WRITE_CALLS:
                wlines.append(node.lineno)
    return lines, funcs, wlines


def _selftest() -> int:
    """AST 归属自检：函数区间切分 + 写盘调用识别（写盘在哪个函数里，责任就归谁）。"""
    import tempfile
    ok = total = 0
    src = (
        "import json\n"
        "def collect():\n"
        "    return {'a': 1}\n"
        "def build():\n"
        "    json.dump(collect(), open('data/x.json', 'w'))\n"
        "def main():\n"
        "    build()\n"
    )
    fp = os.path.join(tempfile.mkdtemp(), "demo.py")
    open(fp, "w", encoding="utf-8").write(src)
    lines, funcs, wlines = analyse(fp)
    names = [f[0] for f in funcs]
    total += 1
    if names == ["collect", "build", "main"]:
        ok += 1; print(f"  [OK] 顶层函数切分：{names}")
    else:
        print(f"  [NG] 顶层函数切分：{names}")
    total += 1
    if wlines == [5]:
        ok += 1; print("  [OK] 写盘调用定位到第 5 行（build 内）")
    else:
        print(f"  [NG] 写盘调用行号：{wlines}")
    total += 1
    owner = [n for n, a, b in funcs if a <= 5 <= b]
    if owner == ["build"]:
        ok += 1; print("  [OK] 归属判定：写盘归 build，不归 collect")
    else:
        print(f"  [NG] 归属判定：{owner}")
    total += 1
    if analyse(os.path.join(tempfile.mkdtemp(), "nope.py")) == ([], [], []):
        ok += 1; print("  [OK] 文件不存在 → 空结果不抛异常")
    else:
        print("  [NG] 文件不存在未兜底")
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main():
    man = json.load(open(MANIFEST, encoding="utf-8"))
    items = [i for i in man["items"] if i.get("status") != "deprecated"]

    corpus = []
    helper_names = set()
    for p in iter_py():
        lines, funcs, wlines = analyse(p)
        if lines:
            corpus.append((os.path.relpath(p, ROOT).replace("\\", "/"), lines, funcs, wlines))
            # 写盘助手：函数体内有写盘调用
            for name, a_, b_ in funcs:
                if any(a_ <= w <= b_ for w in wlines):
                    helper_names.add(name)
    helper_names -= {"main"}

    def role_of(rel: str) -> str:
        b = os.path.basename(rel)
        if b.startswith(("backtest_", "p2_", "test_")) or b.startswith("test"):
            return "test"
        if b.startswith(("bump_", "fix_")) or b == "bridge_data_to_frontend.py":
            return "patch"
        if b.startswith(("collect_", "fetch_", "build_", "calc_", "calculate_", "generate_", "cn_money")):
            return "primary"
        return "other"

    PRIORITY = {"primary": 0, "other": 1, "patch": 2, "test": 3}

    def strong_targets(lines):
        """强证据：写盘调用 ±15 行内的文件名，或 save_json(out, "x.json") 这类助手调用。"""
        out = {}
        for i, ln in enumerate(lines, 1):
            for tok in ln.replace('"', " ").replace("'", " ").replace(",", " ").replace("(", " ").split():
                if tok.endswith(".json"):
                    out.setdefault(tok, i)
            if any(h + "(" in ln for h in helper_names):
                for tok in ln.replace('"', " ").replace("'", " ").split():
                    if tok.endswith(".json"):
                        out[tok] = i
        return out

    ok, fail, weak = [], [], []
    for i in items:
        base = os.path.basename(i["file"])
        cands = []
        for rel, lines, funcs, wlines in corpus:
            tg = strong_targets(lines)
            if base in tg:
                # 强证据：文件名出现处与写盘调用 ≤15 行
                dist = min((abs(tg[base] - w) for w in wlines), default=999)
                line = lines[tg[base] - 1]
                # 强证据要能连上写盘：助手调用同一行，或该行赋值的变量出现在附近写盘调用里
                linked = any(h + "(" in line for h in helper_names)
                if not linked:
                    import re as _re
                    m = _re.match(r"\s*([A-Za-z_][\w\.]*)\s*=", line)
                    if m:
                        var = m.group(1).split(".")[-1]
                        near = [lines[w - 1] for w in wlines if abs(w - tg[base]) <= 25]
                        linked = any(var in ln for ln in near)
                strength = "strong" if (linked or dist <= 15) else "medium"
                fn = "-"
                for name, a_, b_ in funcs:
                    if a_ <= tg[base] <= b_:
                        fn = name
                        break
                cands.append({"script": rel, "function": fn, "role": role_of(rel),
                              "strength": strength, "dist": dist})
            elif base in "".join(lines) and wlines:
                cands.append({"script": rel, "function": "-", "role": role_of(rel),
                              "strength": "weak-file", "dist": 999})
        order = {"strong": 0, "medium": 1, "weak-file": 2}
        cands.sort(key=lambda c: (PRIORITY[c["role"]], order[c["strength"]], c["dist"]))
        if cands and cands[0]["role"] in ("primary", "other") and cands[0]["strength"] != "weak-file":
            ok.append({"id": i["id"], "file": i["file"], "writers": cands[:3]})
        elif cands and cands[0]["role"] in ("primary", "other"):
            weak.append({"id": i["id"], "file": i["file"], "writers": cands[:3],
                         "reason": "只在脚本里出现过文件名，写盘调用附近没有它"})
        elif cands:
            weak.append({"id": i["id"], "file": i["file"], "writers": cands[:3],
                         "reason": f"只有 {cands[0]['role']} 类脚本写它，无主采集/构建方"})
        else:
            fail.append({"id": i["id"], "file": i["file"], "reason": "无任何脚本写盘指向该文件"})

    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "scanned_scripts": len(corpus),
        "summary": {"active": len(items), "ok": len(ok), "weak": len(weak), "fail": len(fail)},
        "ok": ok,
        "weak": weak,
        "fail": fail,
    }
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    print(f"writer 校验：active {len(items)}，扫描脚本 {len(corpus)} 个；主写入方 {len(ok)}，弱写入方 {len(weak)}，无写入方 {len(fail)}")
    for f in fail:
        print(f"  ❌ {f['id']}  {f['file']}  —— {f['reason']}")
    for f in weak:
        print(f"  ⚠️ {f['id']}  {f['file']}  —— {f['reason']}（{f['writers'][0]['script']}）")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    return 1 if fail else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    sys.exit(main())
