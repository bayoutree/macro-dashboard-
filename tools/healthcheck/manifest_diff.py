#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manifest 双向差集（免疫方案 v1.1 队列第 2 项）

输入：data/code_refs.json（第 1 项产物）+ data/freshness_manifest.json
输出：data/manifest_code_diff.json + 控制台摘要

三类判定：
  FAIL  代码读了、manifest 没登记  —— 门禁看不见的字段（漏检风险）
  WARN  manifest 登记了、文件被 build/backtest 读、但这条路径没被读 —— 可能登记错路径
  NA    文件根本没被 build/backtest 读（由前端 / CI / 采集器消费，不在本项范围）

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


def rel(p: str) -> str:
    return (p or "").replace("\\", "/").lstrip("./")


def related(a: str, b: str) -> bool:
    """两条字段路径是否相关：相等 / 一方是另一方的祖先（支持 * 通配段）。"""
    a, b = (a or "").strip("."), (b or "").strip(".")
    if not a or not b or a == "<root>" or b == "<root>":
        return True
    sa, sb = a.split("."), b.split(".")
    n = min(len(sa), len(sb))
    for i in range(n):
        if sa[i] != sb[i] and "*" not in (sa[i], sb[i]):
            return False
    return True


def main():
    if not os.path.exists(REFS):
        print("❌ 缺少 data/code_refs.json，先跑 code_refs_scan.py")
        return 1
    refs_doc = json.load(open(REFS, encoding="utf-8"))
    man = json.load(open(MANIFEST, encoding="utf-8"))
    items = [i for i in man["items"] if i.get("status") != "deprecated"]

    reads = [r for r in refs_doc["refs"] if r["kind"] in ("read", "load")]
    files_read = {rel(r["source"]) for r in reads}

    # 容器级/结构性读取不算「指标未登记」：去掉被更长路径覆盖的父路径与展示性字段
    STRUCTURAL = {"name", "label", "desc", "description", "unit", "color", "weight",
                  "display", "title", "note", "notes", "_meta", "meta", "board", "file", "icon"}
    paths_by_src = {}
    for r in reads:
        paths_by_src.setdefault(rel(r["source"]), set()).add(r["path"])
    def is_container(r):
        for p in paths_by_src[rel(r["source"])]:
            if p != r["path"] and p.startswith(r["path"] + "."):
                return True
        return False

    # 1) 代码读了但没登记
    uncovered = []
    for r in reads:
        if is_container(r) or (r["path"].split(".")[-1] in STRUCTURAL):
            continue
        src = rel(r["source"])
        hit = any(rel(i["file"]) == src and (related(r["path"], i.get("value_path")) or related(r["path"], i.get("date_path")))
                  for i in items)
        if not hit:
            uncovered.append(r)

    # 2) 登记了但代码没读（区分「文件没被读」与「路径没被读」）
    unread, not_read_at_all = [], []
    for i in items:
        src = rel(i["file"])
        if src not in files_read:
            not_read_at_all.append(i["id"])
            continue
        hit = any(rel(r["source"]) == src and (related(r["path"], i.get("value_path")) or related(r["path"], i.get("date_path")))
                  for r in reads)
        if not hit:
            unread.append({"id": i["id"], "file": src, "value_path": i.get("value_path"), "date_path": i.get("date_path")})

    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "scanned_files": refs_doc["scanned_files"],
        "summary": {
            "active_items": len(items),
            "code_reads": len(reads),
            "files_read": len(files_read),
            "fail_unregistered": len(uncovered),
            "warn_registered_not_read": len(unread),
            "na_file_not_read": len(not_read_at_all),
        },
        "fail_unregistered": uncovered,
        "warn_registered_not_read": unread,
        "na_file_not_read": not_read_at_all,
    }
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    s = payload["summary"]
    print(f"manifest 双向差集：active {s['active_items']}，代码读取 {s['code_reads']} 条 / 文件 {s['files_read']} 个")
    print(f"  FAIL 代码读了没登记：{s['fail_unregistered']}")
    for r in uncovered[:25]:
        print(f"    - {r['source']} :: {r['path']}  ({r['file']}:{r['line']})")
    print(f"  WARN 登记了路径没被读：{s['warn_registered_not_read']}")
    for r in unread[:15]:
        print(f"    - {r['id']}  value={r['value_path']}")
    print(f"  NA   文件未被 build/backtest 读：{s['na_file_not_read']} 个指标")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    return 1 if uncovered else 0


if __name__ == "__main__":
    sys.exit(main())
