#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manifest 双向差集 v2（第 2 项 + 第 3.5 项扩围返工）

输入：data/code_refs.json（第 1 项产物，已扩到全仓读 data 的 .py）+ data/freshness_manifest.json
输出：data/manifest_code_diff.json + 控制台摘要

四类判定：
  FAIL  unregistered      代码读了、manifest 没登记 —— 门禁看不见的字段
  FAIL  policy_unregistered  代码里的硬编码指标清单（FREQUENCY_POLICY 等）引用了 manifest 没有的 id
  FAIL  path_mismatch     登记路径与代码读取路径不匹配（疑似盯错文件）—— 旧版把这类洗成 NA
  WARN  registered_not_read  文件被读、但这条路径没被读
  NA    true_consumer     真·前端/采集器消费，构建链不读（保留 NA，但列明谁在读）

覆盖度：scanned_files 全量 + 每文件读到的数据文件数（scanned_detail）。

退出码：0=无 FAIL；1=有 FAIL。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REFS = os.path.join(ROOT, "data", "code_refs.json")
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")
OUT = os.path.join(ROOT, "data", "manifest_code_diff.json")

STRUCTURAL = {"name", "label", "desc", "description", "unit", "color", "weight",
              "display", "title", "note", "notes", "_meta", "meta", "board", "file", "icon"}
# 需要单独交代覆盖情况的重点真源
FOCUS = [("dr007", "dr007"), ("ust_2y", "treasury_2y"), ("gdp", "gdp"), ("cpi", "cpi")]
# 代码里的历史别名 → manifest 规范 id（build_five_layer 用 ust_2y，manifest 用 treasury_2y）
ALIAS = {"ust_2y": "treasury_2y", "ust_10y": "treasury_10y",
         "cn_10y_yield": "treasury_10y", "cn_2y_yield": "treasury_2y"}
# 这些是 manifest 自身的结构键，不是指标 id
# 治理/门禁自身的登记文件，读它们不属于「指标字段漏登记」
GOVERNANCE = {"data/freshness_manifest.json", "data/source_registry.json",
              "data/file_tiers.json", "data/render_registry.json",
              "data/cross_file_consistency.json", "data/source_used_audit.json"}
RESERVED = {"file", "date_path", "value_path", "freq", "lag_days", "critical", "severity_on_gap",
            "status", "note", "notes", "group", "id", "name", "unit", "history_path", "desc"}


def rel(p: str) -> str:
    return (p or "").replace("\\", "/").lstrip("./")


def related(a: str, b: str) -> bool:
    a, b = (a or "").strip("."), (b or "").strip(".")
    if not a or not b or a == "<root>" or b == "<root>":
        return True
    sa, sb = a.split("."), b.split(".")
    n = min(len(sa), len(sb))
    for i in range(n):
        if sa[i] != sb[i] and "*" not in (sa[i], sb[i]):
            return False
    return True


SUFFIX = ("_yoy", "_value", "_current", "_level", "_pct", "_mom")


def tok_match(a: str, b: str) -> bool:
    """字段名模糊匹配：去掉 _yoy/_value 之类后缀后，相等或互为前缀（≥4 字符）"""
    def strip(x):
        for suf in SUFFIX:
            if x.endswith(suf) and len(x) > len(suf) + 2:
                x = x[: -len(suf)]
        return x
    a, b = strip((a or "").lower()), strip((b or "").lower())
    if not a or not b:
        return False
    return a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)))


def field_token(path: str) -> str:
    """rates.yield_2y.value -> yield_2y（取 value/date 前的字段名）"""
    segs = [x for x in (path or "").split(".") if x]
    if segs and segs[-1] in ("value", "date"):
        segs = segs[:-1]
    return segs[-1] if segs else ""


def main():
    if not os.path.exists(REFS):
        print("❌ 缺少 data/code_refs.json，先跑 code_refs_scan.py")
        return 1
    refs_doc = json.load(open(REFS, encoding="utf-8"))
    man = json.load(open(MANIFEST, encoding="utf-8"))
    items = [i for i in man["items"] if i.get("status") != "deprecated"]
    man_ids = {i["id"] for i in man["items"]}

    refs = refs_doc["refs"]
    reads = [r for r in refs if r["kind"] in ("read", "load")]
    touches = [r for r in refs if r["kind"] == "file_touch"]
    policies = [r for r in refs if r["kind"] == "policy"]
    files_read = {rel(r["source"]) for r in reads} | {rel(r["source"]) for r in touches}
    prod_files_read = {rel(r["source"]) for r in reads + touches if r.get("category") == "prod"}

    paths_by_src = {}
    for r in reads:
        paths_by_src.setdefault(rel(r["source"]), set()).add(r["path"])

    def is_container(r):
        for p in paths_by_src[rel(r["source"])]:
            if p != r["path"] and p.startswith(r["path"] + "."):
                return True
        return False

    # 1) 代码读了但没登记（prod=门禁漏检，必须修；tool=运维脚本读自己的产物，仅列 info）
    uncovered, tool_uncovered = [], []
    for r in reads:
        if is_container(r) or (r["path"].split(".")[-1] in STRUCTURAL):
            continue
        src = rel(r["source"])
        if src in GOVERNANCE:
            continue
        hit = any(rel(i["file"]) == src and (related(r["path"], i.get("value_path")) or related(r["path"], i.get("date_path")))
                  for i in items)
        if not hit:
            (uncovered if r.get("category") == "prod" else tool_uncovered).append(r)

    # 2) 硬编码指标清单引用了未登记 id
    policy_unreg, policy_naming = [], []

    def norm_id(x):
        return (x or "").lower().replace("_", "")

    man_tokens = {}
    for i in items:
        man_tokens.setdefault(norm_id(field_token(i.get("value_path"))), i["id"])
        man_tokens.setdefault(norm_id(i["id"]), i["id"])
    for r in policies:
        if r["path"] in man_ids or r["path"] in RESERVED:
            continue
        mapped = ALIAS.get(r["path"]) or man_tokens.get(norm_id(r["path"]))
        row = {"id": r["path"], "where": f"{r['file']}:{r['line']}",
               "policy": r["source"].strip("<>")}
        if mapped:
            policy_naming.append({**row, "manifest_id": mapped,
                                  "note": "命名不一致（同一字段在代码清单里用了别名）"})
        else:
            policy_unreg.append(row)

    # 3) 登记了但代码没读：区分「文件被读但路径没读」「文件没被读」
    unread, not_read_at_all, mismatch = [], [], []
    for i in items:
        src = rel(i["file"])
        if src not in prod_files_read:
            not_read_at_all.append(i)
            continue
        hit = any(rel(r["source"]) == src and (related(r["path"], i.get("value_path")) or related(r["path"], i.get("date_path")))
                  for r in reads)
        if not hit:
            tok = field_token(i.get("value_path"))
            alt = []
            if tok:
                for r in reads:
                    segs = (r["path"] or "").split(".")
                    if any(tok_match(tok, sg) for sg in segs) and rel(r["source"]) != src:
                        alt.append({"file": rel(r["source"]), "path": r["path"],
                                    "where": f"{r['file']}:{r['line']}"})
            if alt:
                mismatch.append({"id": i["id"], "registered_file": src,
                                 "registered_path": i.get("value_path"),
                                 "verdict": "疑似盯错文件",
                                 "code_file": alt[0]["file"], "code_path": alt[0]["path"],
                                 "code_where": alt[0]["where"], "n_candidates": len(alt)})
            else:
                unread.append({"id": i["id"], "file": src, "value_path": i.get("value_path"),
                               "date_path": i.get("date_path")})

    # 4) NA 拆分：真消费 vs 盯错文件
    na_true = []
    for i in not_read_at_all:
        tok = field_token(i.get("value_path"))
        cands = []
        if tok:
            for r in reads:
                segs = (r["path"] or "").split(".")
                if tok in segs and rel(r["source"]) != rel(i["file"]):
                    cands.append({"file": rel(r["source"]), "path": r["path"],
                                  "where": f"{r['file']}:{r['line']}"})
        base = {"id": i["id"], "registered_file": rel(i["file"]),
                "registered_path": i.get("value_path")}
        if cands:
            # 去重，优先取字段名完全相等的
            exact = [c for c in cands if c["path"].split(".")[-2:-1] == [tok]]
            pick = (exact or cands)[0]
            mismatch.append({**base, "verdict": "疑似盯错文件",
                             "code_file": pick["file"], "code_path": pick["path"],
                             "code_where": pick["where"], "n_candidates": len(cands)})
        else:
            na_true.append({**base,
                            "readers": sorted({r["file"] for r in touches + reads
                                               if rel(r["source"]) == rel(i["file"])})[:5]})

    # 5) 重点真源覆盖
    focus = {}
    for label, mid in FOCUS:
        f = label
        hit_read = [{"file": r["file"], "source": rel(r["source"]), "path": r["path"]}
                    for r in reads if f in (r["path"] or "").split(".")]
        hit_policy = [{"file": r["file"], "line": r["line"], "policy": r["source"]}
                      for r in policies if r["path"] == f]
        focus[label] = {
            "manifest_id": mid,
            "registered": mid in man_ids,
            "read_by_code": bool(hit_read),
            "in_policy_list": bool(hit_policy),
            "reads": hit_read[:5],
            "policy": hit_policy[:5],
            "covered": (mid in man_ids) and (bool(hit_read) or bool(hit_policy)),
        }

    fail_total = len(uncovered) + len(policy_unreg) + len(mismatch)
    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "scanned_files": refs_doc["scanned_files"],
        "scanned_detail": refs_doc.get("scanned_detail", []),
        "summary": {
            "active_items": len(items),
            "scanned_files": len(refs_doc["scanned_files"]),
            "code_reads": len(reads),
            "file_touches": len(touches),
            "policy_refs": len(policies),
            "files_read": len(files_read),
            "fail_unregistered": len(uncovered),
            "info_tool_unregistered": len(tool_uncovered),
            "warn_policy_naming": len(policy_naming),
            "fail_policy_unregistered": len(policy_unreg),
            "fail_path_mismatch": len(mismatch),
            "fail_total": fail_total,
            "warn_registered_not_read": len(unread),
            "na_true_consumer": len(na_true),
        },
        "fail_unregistered": uncovered,
        "info_tool_unregistered": tool_uncovered,
        "warn_policy_naming": policy_naming,
        "fail_policy_unregistered": policy_unreg,
        "fail_path_mismatch": mismatch,
        "warn_registered_not_read": unread,
        "na_true_consumer": na_true,
        "focus_indicators": focus,
    }
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    s = payload["summary"]
    print(f"扫描 {s['scanned_files']} 个 .py；读取引用 {s['code_reads']} 条 / 文件触碰 {s['file_touches']} 条 / 策略清单 {s['policy_refs']} 条")
    print(f"  FAIL 合计 {s['fail_total']}：未登记 {s['fail_unregistered']} + 策略清单未登记 {s['fail_policy_unregistered']} + 盯错文件 {s['fail_path_mismatch']}")
    print(f"  附：工具脚本读自身产物未登记 {s['info_tool_unregistered']} 条（不计 FAIL）；策略别名 {s['warn_policy_naming']} 条（建议统一命名）")
    for r in uncovered[:20]:
        print(f"    - [未登记] {r['source']} :: {r['path']}  ({r['file']}:{r['line']})")
    for r in policy_unreg[:20]:
        print(f"    - [策略未登记] {r['id']}  ({r['where']})")
    for r in mismatch[:20]:
        print(f"    - [盯错文件] {r['id']}: 登记 {r['registered_file']} :: {r['registered_path']}"
              f" → 代码实际读 {r['code_file']} :: {r['code_path']} ({r['code_where']})")
    print(f"  WARN 登记路径没被读 {s['warn_registered_not_read']}；NA 真消费 {s['na_true_consumer']}")
    for f, v in focus.items():
        print(f"  重点真源 {f}(→{v['manifest_id']}): 登记={v['registered']} 代码读={v['read_by_code']} 策略清单={v['in_policy_list']} → 覆盖={v['covered']}")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    return 1 if fail_total else 0


if __name__ == "__main__":
    sys.exit(main())
