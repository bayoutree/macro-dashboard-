#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幻影门禁普查自动化（队列第 18 项）

问题
----
「门禁绿了」有三种假象，都让人误以为监控在工作：
  1. **同义反复（tautology）**：门禁先把主源值写进下游文件，再比对两边 —— 恒等比较，PASS 不含信息量。
     （真实案例：`ssot_check.py --fix` 卡值镜像后 `check()`，D-046 之前就是这么绿的）
  2. **无法变红（unfalsifiable）**：没有 `--selftest`、也没有故障注入覆盖 —— 没人证明过它会红，
     "一直 PASS"可能只是它从来没判过。
  3. **盯错文件（wrong_target）**：门禁读的路径与登记路径不一致，检查的不是真源
     （真实案例：treasury_2y 登记 data/us_macro.json，真源在 macro-econ-dashboard/data/indicators.json）。

本脚本做三件事
----
- 扫全仓「门禁类」脚本（名字含 check/guard/gate/validate/audit/consistency/scan/diff/regress）
- 用 AST 抽每个脚本「写入的路径集合」与「读取的路径集合」，有交集且是校验器 → 判 tautology
- 读 `data/manifest_code_diff.json` 的 path_mismatch（第 3.5 项产物）→ 判 wrong_target
- 无 `--selftest` / `--self-test` 且不在 ACK 表 → 判 unfalsifiable（WARN）

产物：data/phantom_sweep.json + 控制台表
用法：
  python3 tools/healthcheck/phantom_sweep.py            # 普查，真幻影 exit 1
  python3 tools/healthcheck/phantom_sweep.py --strict    # WARN 也算失败
  python3 tools/healthcheck/phantom_sweep.py --selftest
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "data", "phantom_sweep.json")
DIFF = os.path.join(ROOT, "data", "manifest_code_diff.json")

GATE_NAME = re.compile(r"(check|guard|gate|validate|audit|consistency|scan|diff|regress|matrix|shadow|sweep)",
                       re.I)
SCAN_DIRS = ["tools/healthcheck", "scripts"]
SKIP_FILES = {"phantom_sweep.py", "selftest_all.py", "immunity_gate.py"}

# 已知并已缓解的同义反复：登记即留痕，不静默；缓解证据必须指向另一个真门禁
ACK = {
    "tools/healthcheck/degrade_matrix.py": {
        "kind": "tautology", "status": "refuted",
        "reason": "写读同路径但不构成恒等比较：读 timing_scores 取子项输入，--apply 把**新算出的**"
                  "coverage/degrade_level 字段写回同一文件，没有「先镜像再比对自己」的回路；"
                  "证明可变红：--check 在 sentiment 灰灯时 exit 1（2026-12-03 实测）",
    },
    "tools/healthcheck/mirror_scan.py": {
        "kind": "tautology", "status": "refuted",
        "reason": "读 manifest 取镜像映射、--fix 回写 manifest 字段，不是镜像后比对；"
                  "其判定对象是 frontend/data 与 data 的双副本 hash 差，不是自己写的值",
    },
    "scripts/ssot_history_shadow.py": {
        "kind": "tautology", "status": "refuted",
        "reason": "写读重叠来自 --selftest 的临时夹具（tmp/a.json、tmp/b.json），生产路径只写"
                  "data/ssot_shadow_report.json、只读 registry+数据文件；"
                  "证明可变红：--selftest 端到端夹具 2% 差异 → exit 1",
    },
    "tools/healthcheck/manifest_diff.py": {
        "kind": "tautology", "status": "refuted",
        "reason": "写读重叠来自 --selftest 夹具（临时目录写 code_refs.json 再跑 main() 断言 exit 码），"
                  "生产路径只写 manifest_code_diff.json / 基线，读 code_refs + manifest，无「写后读回比自己」回路；"
                  "证明可变红：--selftest 7/7，其中「新序列节点未登记」用例 exit=1",
    },
    "tools/healthcheck/regress_vs_git.py": {
        "kind": "tautology", "status": "refuted",
        "reason": "写读重叠来自 --selftest 夹具（临时 allowlist 文件用于验证 until 到期失效与 path_prefix 匹配），"
                  "生产路径只读 data/regress_allowlist.json、写 regress 报告，不写回被比对数据；"
                  "证明可变红：--selftest 9/9，含「序列缩短」「值超容差」两例 fail",
    },
    "scripts/ssot_check.py": {
        "kind": "tautology",
        "status": "mitigated",
        "reason": "卡值镜像后比对属恒等比较（PASS 无信息量）；序列级真门禁已由 "
                  "scripts/ssot_history_shadow.py --strict 覆盖（D-046 第二步，2026-12-03），"
                  "本脚本保留为「回写工具 + 双副本分叉检查」",
    },
    "tools/healthcheck/fix_us_cpi_chain.py": {
        "kind": "tautology",
        "status": "mitigated",
        "reason": "一次性修复工具，非门禁；真门禁为 tools/healthcheck/us_cpi_regress.py + "
                  "cross_file_consistency.py",
    },
    "tools/healthcheck/fix_true_sources.py": {
        "kind": "tautology",
        "status": "mitigated",
        "reason": "一次性回写工具，非门禁；真门禁为 manifest_diff.py + source_used_audit.py",
    },
}

# 有故障注入覆盖的脚本（免疫链路：fault_injection_test.py 15 场景打真实门禁）
FAULT_COVERED = {
    "tools/healthcheck/immunity_gate.py": "SF-01..SF-15 全部注入场景的真实判定实现",
    "tools/healthcheck/daily_snapshot.py": "SF-01/03/05/15 经 immunity_gate 判定快照健康度",
    "tools/healthcheck/alert.py": "SF-07 告警未确认 / SF-09 静默降级",
}


def _const_str(node, consts=None):
    """把 os.path.join(ROOT,'data','x.json') / 'data/x.json' / 模块级常量名 解析成 data/x.json。"""
    consts = consts or {}
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join":
        parts = []
        for a in node.args:
            v = _const_str(a, consts)
            if v is None:
                continue
            parts.append(v)
        if parts:
            joined = os.path.normpath("/".join(p.replace("\\", "/") for p in parts)).replace("\\", "/")
            return joined
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        l, r = _const_str(node.left, consts), _const_str(node.right, consts)
        if l is not None and r is not None:
            return os.path.normpath(f"{l}/{r}").replace("\\", "/")
    if isinstance(node, ast.JoinedStr):
        return None
    return None


def _collect(path):
    """返回 (writes, reads)：脚本写入/读取的常量路径集合。"""
    try:
        tree = ast.parse(open(path, encoding="utf-8").read())
    except Exception:
        return set(), set()
    # 模块级字符串常量做一次传播：P = "data/x.json" 之后 open(P) 也要能解析
    consts = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            v = _const_str(node.value, consts)
            if v:
                consts[node.targets[0].id] = v
    writes, reads = set(), set()

    def _unwrap_open(n):
        """json.dump(obj, open(P,'w')) 形态：把 open(...) 拆成 (路径, 模式)。"""
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "open":
            p = _const_str(n.args[0], consts) if n.args else None
            mode = _const_str(n.args[1], consts) if len(n.args) > 1 else "r"
            return p, mode or "r"
        return _const_str(n, consts), None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
        if name in ("dump", "save_json", "write_text", "write_bytes"):
            if node.args:
                p, _m = _unwrap_open(node.args[-1])
                if p:
                    writes.add(p)
        elif name in ("load", "read_text", "read_bytes"):
            if node.args:
                p, _m = _unwrap_open(node.args[0])
                if p:
                    reads.add(p)
        elif name == "open":
            if len(node.args) >= 2:
                p = _const_str(node.args[0], consts)
                mode = _const_str(node.args[1], consts) or ""
                if p:
                    (writes if "w" in mode or "a" in mode else reads).add(p)
    # 规范化：去掉前导 ./ 与绝对根前缀
    def norm(s):
        s = s.replace("\\", "/")
        if s.startswith(ROOT):
            s = os.path.relpath(s, ROOT).replace("\\", "/")
        return s.lstrip("./")
    return {norm(x) for x in writes}, {norm(x) for x in reads}


def discover():
    out = []
    for d in SCAN_DIRS:
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base)):
            if not fn.endswith(".py") or fn in SKIP_FILES:
                continue
            if not GATE_NAME.search(fn):
                continue
            out.append(os.path.join(d, fn).replace("\\", "/"))
    return out


def has_selftest(path):
    src = open(os.path.join(ROOT, path), encoding="utf-8").read()
    return bool(re.search(r"--self-?test", src))


def wrong_targets():
    """第 3.5 项产物里的「疑似盯错文件」，直接复用，不重复实现一遍比对。"""
    try:
        with open(DIFF, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return []
    rows = []
    for it in doc.get("items", []) or doc.get("rows", []) or []:
        if it.get("kind") == "path_mismatch" or it.get("status") == "path_mismatch":
            rows.append({"label": it.get("label") or it.get("id"), "registered": it.get("registered"),
                         "code": it.get("code_path") or it.get("code")})
    return rows


def run():
    gates = discover()
    rows = []
    for g in gates:
        writes, reads = _collect(os.path.join(ROOT, g))
        overlap = sorted(writes & reads)
        st = has_selftest(g)
        ack = ACK.get(g)
        findings = []
        if overlap:
            # 写读同路径只是「候选信号」，必须有人裁决过（ACK）才算清；
            # 未裁决一律 FAIL —— 宁可疑，不许默认它不是幻影。
            if ack and ack["kind"] == "tautology":
                findings.append({"kind": "tautology", "status": ack["status"],
                                 "reason": ack["reason"], "paths": overlap})
            else:
                findings.append({"kind": "tautology", "status": "fail",
                                 "reason": "同一脚本内写同一路径后又读该路径：恒等比较风险，"
                                           "需在 phantom_sweep.ACK 登记裁决结论（refuted/mitigated + 证据）",
                                 "paths": overlap})
        if not st and g not in ACK and g not in FAULT_COVERED:
            findings.append({"kind": "unfalsifiable", "status": "warn",
                             "reason": "无 --selftest/--self-test 且无故障注入覆盖：没人证明过它会红"})
        rows.append({"file": g, "has_selftest": st,
                     "writes": sorted(writes)[:8], "reads": sorted(reads)[:8],
                     "n_writes": len(writes), "n_reads": len(reads),
                     "findings": findings})

    wt = wrong_targets()
    summary = {
        "gates_scanned": len(rows),
        "with_selftest": sum(1 for r in rows if r["has_selftest"]),
        "tautology_fail": sum(1 for r in rows for f in r["findings"]
                              if f["kind"] == "tautology" and f["status"] == "fail"),
        "tautology_mitigated": sum(1 for r in rows for f in r["findings"]
                                   if f["kind"] == "tautology" and f["status"] == "mitigated"),
        "tautology_refuted": sum(1 for r in rows for f in r["findings"]
                                 if f["kind"] == "tautology" and f["status"] == "refuted"),
        "unfalsifiable": sum(1 for r in rows for f in r["findings"] if f["kind"] == "unfalsifiable"),
        "wrong_target": len(wt),
    }
    report = {"generated_at": __import__("datetime").datetime.now().astimezone()
              .strftime("%Y-%m-%dT%H:%M:%S%z"),
              "summary": summary, "wrong_target_items": wt, "gates": rows}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return report


def main(argv):
    if "--selftest" in argv:
        import tempfile
        ok = total = 0
        # ① 同义反复必须被抓到
        tmp = tempfile.mkdtemp()
        p = os.path.join(tmp, "fake_check.py")
        with open(p, "w") as f:
            f.write("import json\n"
                    "P='data/x.json'\n"
                    "json.dump({}, open(P,'w'))\n"
                    "d=json.load(open(P))\n")
        w, r = _collect(p)
        total += 1
        good = bool(w & r)
        ok += good
        print(f"  [{'OK' if good else 'NG'}] 写后读同路径 → 判同义反复：交集={sorted(w & r)}")
        # ② 只读不写不应误判
        p2 = os.path.join(tmp, "fake_audit.py")
        with open(p2, "w") as f:
            f.write("import json\nd=json.load(open('data/y.json'))\n")
        w2, r2 = _collect(p2)
        total += 1
        good = not (w2 & r2)
        ok += good
        print(f"  [{'OK' if good else 'NG'}] 只读不写 → 不判幻影")
        # ③ os.path.join 形态要能解析
        p3 = os.path.join(tmp, "fake_gate.py")
        with open(p3, "w") as f:
            f.write("import os,json\nROOT='/r'\n"
                    "json.dump({}, open(os.path.join(ROOT,'data','z.json'),'w'))\n")
        w3, _ = _collect(p3)
        total += 1
        good = any(x.endswith("data/z.json") for x in w3)
        ok += good
        print(f"  [{'OK' if good else 'NG'}] os.path.join 常量路径解析：{sorted(w3)}")
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        print(f"selftest: {ok}/{total}")
        return 0 if ok == total else 1

    rep = run()
    s = rep["summary"]
    print("== 幻影门禁普查")
    print(f"门禁脚本 {s['gates_scanned']} 个 · 有自测 {s['with_selftest']} · "
          f"同义反复待裁 {s['tautology_fail']}（已缓解 {s['tautology_mitigated']} / "
          f"已否证 {s['tautology_refuted']}）· "
          f"无法变红 {s['unfalsifiable']} · 盯错文件 {s['wrong_target']}")
    for r in rep["gates"]:
        for f in r["findings"]:
            if f["status"] == "fail":
                print(f"  [FAIL] {r['file']} {f['kind']}：{f['reason']} {f.get('paths','')}")
    for w in rep["wrong_target_items"]:
        print(f"  [FAIL] 盯错文件 {w['label']}：登记 {w['registered']} / 代码 {w['code']}")
    print(f"报告：{os.path.relpath(OUT, ROOT)}")
    bad = s["tautology_fail"] + s["wrong_target"]
    if "--strict" in argv:
        bad += s["unfalsifiable"]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
