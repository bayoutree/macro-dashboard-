#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mirror 标记（免疫方案 v1.1 队列第 4 项）

识别「镜像文件/镜像字段」：同一指标在多个文件里各存一份，其中一份是另一份的拷贝。
镜像不得当真源登记（否则门禁盯着拷贝、真源断了也看不见）。

证据来源（按强度）：
  explicit  ｜数据里自带 ssot_source="file#path" 指向别处
  value+date｜另一文件存在同名节点，value 相对差 ≤0.5% 且 date 完全相同

输出：data/mirror_map.json
     --apply 时把 role=mirror / mirror_of 写回 freshness_manifest.json（幂等）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")
OUT = os.path.join(ROOT, "data", "mirror_map.json")


def load(p):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return None


def walk_nodes(obj, prefix=""):
    """产出 (path, node)：只收含 value/date 的 dict 节点。"""
    if isinstance(obj, dict):
        if "value" in obj and ("date" in obj or "as_of" in obj):
            yield prefix, obj
        for k, v in obj.items():
            yield from walk_nodes(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk_nodes(v, f"{prefix}[{i}]")


def get(doc, path):
    cur = doc
    for seg in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(seg)
    return cur


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    man = load(MANIFEST)
    items = [i for i in man["items"] if i.get("status") != "deprecated"]

    # 建索引：所有 json 文件的节点
    files = {}
    for d in ("data", "macro-econ-dashboard/data"):
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base)):
            if fn.endswith(".json"):
                rel = f"{d}/{fn}"
                doc = load(os.path.join(base, fn))
                if doc is not None:
                    files[rel] = doc

    index = []  # (file, path, node)
    for rel, doc in files.items():
        for path, node in walk_nodes(doc):
            index.append((rel, path, node))

    mirrors = []
    for i in items:
        rel = (i["file"] or "").replace("\\", "/")
        doc = files.get(rel)
        if doc is None:
            continue
        node = None
        for cand in (i.get("value_path") or "", (i.get("value_path") or "").rsplit(".", 1)[0],
                     (i.get("date_path") or "").rsplit(".", 1)[0]):
            n = get(doc, cand)
            if isinstance(n, dict) and "value" in n:
                node = n
                break
        if node is None:
            continue
        val, dt = node.get("value"), node.get("date") or node.get("as_of")
        # explicit
        ssot = node.get("ssot_source")
        if isinstance(ssot, str) and "#" in ssot:
            tf, tp = ssot.split("#", 1)
            mirrors.append({"id": i["id"], "file": rel, "mirror_of": f"{tf}#{tp}",
                            "strength": "explicit", "evidence": f"ssot_source={ssot}"})
            continue
        # value+date
        for f2, p2, n2 in index:
            if f2 == rel or n2 is node or "[" in p2:
                continue
            # us_macro 是下游镜像，不能反过来把 indicators.json 判成它的镜像
            if rel == "macro-econ-dashboard/data/indicators.json" and f2 == "data/us_macro.json":
                continue
            # 名称/路径要有语义关联，避免数值巧合
            toks = [t for t in i["id"].lower().split("_") if len(t) >= 2]
            hay = (str(n2.get("name") or "") + " " + p2).lower()
            if toks and not any(t in hay for t in toks):
                continue
            if n2.get("value") is None:
                continue
            if str(n2.get("date") or n2.get("as_of")) != str(dt):
                continue
            try:
                v1, v2 = float(val), float(n2["value"])
            except (TypeError, ValueError):
                continue
            denom = abs(v1) if abs(v1) > 1e-9 else 1.0
            if abs(v2 - v1) / denom <= 0.005:
                mirrors.append({"id": i["id"], "file": rel, "mirror_of": f"{f2}#{p2}",
                                "strength": "value+date",
                                "evidence": f"value={val} date={dt} 与 {f2}#{p2} 一致"})
                break

    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "summary": {"active": len(items), "mirrors": len(mirrors),
                    "explicit": sum(1 for m in mirrors if m["strength"] == "explicit")},
        "mirrors": mirrors,
    }
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    if a.apply:
        by_id = {m["id"]: m for m in mirrors}
        changed = 0
        for i in man["items"]:
            if i.get("role") == "mirror" and i["id"] not in by_id:
                i.pop("role", None)
                i.pop("mirror_of", None)
                changed += 1
        for i in man["items"]:
            m = by_id.get(i["id"])
            if not m:
                continue
            if i.get("role") != "mirror" or i.get("mirror_of") != m["mirror_of"]:
                i["role"] = "mirror"
                i["mirror_of"] = m["mirror_of"]
                changed += 1
        json.dump(man, open(MANIFEST, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print(f"已写回 manifest：{changed} 条标记为 mirror")

    print(f"mirror 识别：active {len(items)}，镜像 {len(mirrors)} 条"
          f"（explicit {payload['summary']['explicit']}）")
    for m in mirrors[:20]:
        print(f"  {m['id']:22s} {m['file']:44s} -> {m['mirror_of']}  [{m['strength']}]")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
