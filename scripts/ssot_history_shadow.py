#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SSOT 门禁改造 · 影子模式（裁决 D-046，2026-12-02）

背景
----
原 ssot_check.py 的 --fix 会先把主源「卡值」镜像进下游文件，check() 再比对两者，
结果是恒等比较——门禁 PASS 不含信息量（同义反复）。裁决要求改比 **history 序列**，
并先 shadow 3 天「只报不拦」，确认不误伤再切阻断。

本脚本职责（只读、不写任何数据文件、永不 exit≠0）
----
1. 按 scripts/ssot_registry.json 的每条指标，尝试从 master / secondaries 两侧
   各自定位到「history 序列」（而不是卡值）；
2. 按共同日期逐点比较相对差，超 registry.tolerance.relative 记为差异；
3. 输出 data/ssot_shadow_report.json + 控制台摘要，供 12-05 出 shadow 结论。

为什么需要「定位」而不是直接拼路径
----
CIO 已实测：靠 `path + '.history'` 猜，0 项可推导。各文件的序列命名不统一
（cpi_yoy / cpi / us_cpi），因此这里做候选枚举 + 命中登记，命中率本身就是
交付物：可定位的链才能进阻断，定位不了的必须人工在 registry 补 history 路径。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGISTRY = os.path.join(ROOT, "scripts", "ssot_registry.json")
OUT_JSON = os.path.join(ROOT, "data", "ssot_shadow_report.json")
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")

# 人工先验：指标 id → 各文件里可能的历史序列键名（按优先级）
KEY_HINTS = {
    "us_cpi_yoy": ["cpi_yoy", "cpi"],
    "us_gdp_yoy": ["gdp_growth", "gdp_yoy", "gdp"],
    "us_ppi_yoy": ["ppi_yoy", "ppi"],
    "us_unemployment": ["unemployment", "unrate"],
    "us_fed_funds": ["fed_funds", "fed_rate"],
    "us_yield_10y": ["yield_10y", "ust10y"],
    "us_yield_2y": ["yield_2y", "ust2y"],
    "usdcny": ["usdcny", "usd_cny"],
    "us_federal_debt": ["federal_debt", "debt"],
    "us_nonfarm_payrolls": ["nonfarm_payrolls_yoy", "nonfarm_payrolls"],
    "us_retail_sales": ["retail_sales"],
    "us_industrial_production": ["industrial_production"],
    "us_ism_pmi": ["ism_pmi", "pmi"],
}


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def deep_get(doc, dotted):
    cur = doc
    for seg in (dotted or "").split("."):
        if not seg:
            continue
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return None
    return cur


def manifest_hist_paths(rel_file):
    """从 freshness_manifest 取该文件已登记的 history 路径（含分组通配）。"""
    try:
        m = load(MANIFEST)
    except Exception:
        return []
    for item in m.get("items", []):
        if item.get("file") == rel_file:
            hp = item.get("history_path")
            dp = item.get("date_path") or ""
            out = []
            if hp:
                out.append(hp)
            if "*" in dp:
                out.append(dp)
            return out
    return []


def find_series(doc, indicator_id, dotted_path, explicit=None, rel_file=None):
    """在 doc 里定位一条 history 序列，返回 (series, 命中的路径, 说明)。"""
    if explicit:
        s = deep_get(doc, explicit)
        if isinstance(s, list) and s:
            return s, explicit, "registry 显式登记"
        return None, None, f"registry 登记路径不可达：{explicit}"

    leaf = (dotted_path or "").split(".")[-1]
    cands = []
    for k in KEY_HINTS.get(indicator_id, []) + [leaf, indicator_id]:
        if k and k not in cands:
            cands.append(k)
    # 去掉常见前缀/后缀再试一轮
    for k in list(cands):
        for variant in (k.replace("us_", ""), k.replace("_yoy", ""), k + "_yoy"):
            if variant and variant not in cands:
                cands.append(variant)

    # 1) 顶层 history.<key>
    hist = doc.get("history") if isinstance(doc, dict) else None
    if isinstance(hist, dict):
        for k in cands:
            s = hist.get(k)
            if isinstance(s, list) and s:
                return s, f"history.{k}", "顶层 history 命中"
    # 2) 路径所在分支的 history.<key>（如 us.history.cpi_yoy）
    branch = ".".join((dotted_path or "").split(".")[:-1])
    while branch:
        node = deep_get(doc, branch)
        if isinstance(node, dict) and isinstance(node.get("history"), dict):
            for k in cands:
                s = node["history"].get(k)
                if isinstance(s, list) and s:
                    return s, f"{branch}.history.{k}", "分支 history 命中"
        branch = ".".join(branch.split(".")[:-1])
    return None, None, "未定位到 history 序列（需在 registry 人工登记 history 路径）"


def points(series):
    """把 history 序列规范成 {date: value}。"""
    out = {}
    for el in series or []:
        if isinstance(el, dict):
            d = el.get("date") or el.get("period") or el.get("time")
            v = el.get("value", el.get("close", el.get("v")))
        elif isinstance(el, (list, tuple)) and len(el) >= 2:
            d, v = el[0], el[1]
        else:
            continue
        try:
            out[str(d)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def compare(m_pts, s_pts, tol_rel, tol_abs):
    common = sorted(set(m_pts) & set(s_pts))
    viol = []
    max_rel = 0.0
    for d in common:
        a, b = m_pts[d], s_pts[d]
        rel = abs(a - b) / abs(a) if a else (0.0 if not b else 1.0)
        max_rel = max(max_rel, rel)
        if rel > tol_rel and abs(a - b) > tol_abs:
            viol.append({"date": d, "master": a, "secondary": b, "rel": round(rel, 6)})
    return common, viol, max_rel


def main():
    reg = load(REGISTRY)
    tol = reg.get("tolerance", {}) or {}
    tol_rel = float(tol.get("relative", 0.01))
    tol_abs = float(tol.get("absolute", 0.05))

    file_cache = {}
    rows = []
    for ind in reg.get("indicators", []):
        iid = ind.get("id")
        master = ind.get("master") or {}
        m_file = master.get("file")
        m_path = master.get("path")
        m_doc = file_cache.setdefault(m_file, load(os.path.join(ROOT, m_file)))
        m_series, m_hit, m_note = find_series(m_doc, iid, m_path, master.get("history_path"), rel_file=m_file)
        m_pts = points(m_series)

        sec_rows = []
        for sec in ind.get("secondaries", []) or []:
            s_file = sec.get("file")
            s_path = sec.get("path")
            try:
                s_doc = file_cache.setdefault(s_file, load(os.path.join(ROOT, s_file)))
            except Exception as exc:
                sec_rows.append({"file": s_file, "resolved": False, "note": f"文件不可读：{exc}"})
                continue
            s_series, s_hit, s_note = find_series(s_doc, iid, s_path, sec.get("history_path"), rel_file=s_file)
            s_pts = points(s_series)
            if not m_pts or not s_pts:
                sec_rows.append({"file": s_file, "path": s_path, "resolved": False,
                                 "master_note": m_note, "note": s_note})
                continue
            common, viol, max_rel = compare(m_pts, s_pts, tol_rel, tol_abs)
            if len(common) < 3:
                sec_rows.append({"file": s_file, "path": s_path, "resolved": False,
                                 "master_series": m_hit, "secondary_series": s_hit,
                                 "note": f"两侧序列日期不重叠（共同 {len(common)} 期），疑似错配，不计入判定"})
                continue
            sec_rows.append({
                "file": s_file, "path": s_path, "resolved": True,
                "master_series": m_hit, "secondary_series": s_hit,
                "common_dates": len(common), "max_rel_diff": round(max_rel, 6),
                "violations": viol[:10], "violation_count": len(viol),
            })
        rows.append({
            "id": iid, "name": ind.get("name"), "unit": ind.get("unit"),
            "master": {"file": m_file, "path": m_path, "series": m_hit, "points": len(m_pts), "note": m_note},
            "secondaries": sec_rows,
        })

    total_sec = sum(len(r["secondaries"]) for r in rows)
    resolved = sum(1 for r in rows for s in r["secondaries"] if s.get("resolved"))
    viol_chains = sum(1 for r in rows for s in r["secondaries"] if s.get("violation_count"))
    report = {
        "mode": "shadow",
        "generated_at": datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
        "registry_version": reg.get("version"),
        "tolerance": {"relative": tol_rel, "absolute": tol_abs},
        "summary": {
            "indicators": len(rows),
            "chains": total_sec,
            "resolved_chains": resolved,
            "unresolved_chains": total_sec - resolved,
            "chains_with_diff": viol_chains,
            "resolved_rate": round(resolved / total_sec, 3) if total_sec else 0.0,
        },
        "note": "shadow 模式：只报不拦。resolved=False 的链必须在 registry 补 history_path 才能进阻断。",
        "rows": rows,
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"== SSOT history shadow（registry {report['registry_version']}）")
    print(f"指标 {len(rows)} · 链 {total_sec} · 可定位 {resolved} · 未定位 {total_sec - resolved} "
          f"· 有差异 {viol_chains}（命中率 {report['summary']['resolved_rate']:.0%}）")
    for r in rows:
        for s in r["secondaries"]:
            if not s.get("resolved"):
                continue
            flag = "✗" if s.get("violation_count") else "✓"
            print(f"  {flag} {r['id']:24s} {s['master_series']} vs {s['secondary_series']} "
                  f"共同{ s['common_dates'] }期 max_rel={s['max_rel_diff']:.4f}")
    print(f"报告：{os.path.relpath(OUT_JSON, ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
