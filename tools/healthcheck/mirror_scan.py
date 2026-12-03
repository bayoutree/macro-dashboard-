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


def detect_mirrors(items, files):
    """纯函数：items=manifest 条目，files={相对路径: 文档} → 镜像列表。

    抽出来是为了能喂坏样自测（--selftest）：不碰磁盘、不依赖真实数据。
    """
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
    return mirrors


def _selftest() -> int:
    """喂坏样自测：证明识别器既能抓到镜像，也不会把「数值巧合」判成镜像。"""
    ok = total = 0

    def case(name, items, files, want_strength):
        nonlocal ok, total
        total += 1
        got = detect_mirrors(items, files)
        got_s = got[0]["strength"] if got else None
        if got_s == want_strength:
            ok += 1
            print(f"  PASS {name} → {got_s}")
        else:
            print(f"  FAIL {name} → {got_s}（期望 {want_strength}）")

    def item(iid, file, vp="latest.value"):
        return {"id": iid, "file": file, "value_path": vp, "date_path": "latest.date"}

    # 1) explicit：数据自带 ssot_source
    case("ssot_source 显式镜像",
         [item("gdp_yoy", "data/a.json")],
         {"data/a.json": {"latest": {"value": 5.0, "date": "2026-12-01",
                                     "ssot_source": "macro-econ-dashboard/data/indicators.json#gdp"}}},
         "explicit")

    # 2) value+date：同值同日、名称有语义关联
    case("同值同日 + 名称相关 → value+date",
         [item("cn_gdp_yoy", "data/a.json")],
         {"data/a.json": {"latest": {"value": 5.0, "date": "2026-12-01"}},
          "data/b.json": {"macro": {"cn_gdp_yoy": {"name": "中国 GDP 同比", "value": 5.0,
                                                   "date": "2026-12-01"}}}},
         "value+date")

    # 3) 数值差超 0.5% → 不是镜像
    case("数值差 2% → 不判镜像",
         [item("cn_gdp_yoy", "data/a.json")],
         {"data/a.json": {"latest": {"value": 5.0, "date": "2026-12-01"}},
          "data/b.json": {"macro": {"cn_gdp_yoy": {"name": "中国 GDP 同比", "value": 5.1,
                                                   "date": "2026-12-01"}}}},
         None)

    # 4) 日期不同 → 不是镜像（旧值拷贝是最危险的一种，必须抓不出来）
    case("日期不同 → 不判镜像",
         [item("cn_gdp_yoy", "data/a.json")],
         {"data/a.json": {"latest": {"value": 5.0, "date": "2026-12-01"}},
          "data/b.json": {"macro": {"cn_gdp_yoy": {"name": "中国 GDP 同比", "value": 5.0,
                                                   "date": "2026-11-01"}}}},
         None)

    # 5) 无语义关联 → 不判镜像（防数值巧合）
    case("名称/路径无关联 → 不判镜像",
         [item("cn_gdp_yoy", "data/a.json")],
         {"data/a.json": {"latest": {"value": 5.0, "date": "2026-12-01"}},
          "data/b.json": {"other": {"x": {"name": "PMI", "value": 5.0, "date": "2026-12-01"}}}},
         None)

    # 6) 同文件内 → 不算跨文件镜像
    case("同文件 → 不判镜像",
         [item("cn_gdp_yoy", "data/a.json")],
         {"data/a.json": {"latest": {"value": 5.0, "date": "2026-12-01"},
                          "other": {"cn_gdp_yoy": {"name": "GDP", "value": 5.0, "date": "2026-12-01"}}}},
         None)

    # 7) us_macro 是下游镜像，不许反向把 indicators.json 判成镜像
    case("indicators.json 不被 us_macro 反向判镜像",
         [item("cn_gdp_yoy", "macro-econ-dashboard/data/indicators.json")],
         {"macro-econ-dashboard/data/indicators.json": {"latest": {"value": 5.0, "date": "2026-12-01"}},
          "data/us_macro.json": {"gdp": {"cn_gdp_yoy": {"name": "GDP", "value": 5.0, "date": "2026-12-01"}}}},
         None)

    print(f"[mirror-scan] selftest {ok}/{total}")
    return 0 if ok == total else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--selftest", "--self-test", action="store_true", dest="selftest")
    a = ap.parse_args()
    if a.selftest:
        return _selftest()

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

    mirrors = detect_mirrors(items, files)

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
