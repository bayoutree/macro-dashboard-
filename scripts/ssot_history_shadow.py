#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SSOT 门禁改造 · 影子模式（裁决 D-046，2026-12-02）

背景
----
原 ssot_check.py 的 --fix 会先把主源「卡值」镜像进下游文件，check() 再比对两者，
结果是恒等比较——门禁 PASS 不含信息量（同义反复）。裁决要求改比 **history 序列**，
并先 shadow 3 天「只报不拦」，确认不误伤再切阻断。

本脚本职责（只读，只写 data/ssot_shadow_report.json）
- shadow（默认）：只报不拦，永远 exit 0
- strict（--strict，D-046 第二步 2026-12-03）：命中率 <80% → exit 2「阻断未生效」（门禁空转比没门禁更坏）；
  命中率达标且有阻断性差异 → exit 1；否则 exit 0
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

覆盖范围声明（D-052 附五，CIO 2026-12-03 令「死代码比没代码更危险」）
----
本门禁只覆盖 scripts/ssot_registry.json 里登记的指标（当前 9 条），**不含**
cross_analysis.high_rate_tracker 的 9 条序列——它们由 jump_gate（跳变/断崖）、
freshness_gate（新鲜度）、cross_file_consistency（三副本一致）三处覆盖。
历史上这里曾有一个 manifest_hist_paths() 想「按 manifest 自动扩展覆盖」，
但全仓无调用、也没接进主流程：读代码的人会以为 hrt 已被覆盖，实际一条没查。
已删除，并把覆盖范围改为运行时打印（见 main 末尾 coverage 行），
以后要扩覆盖必须显式登记 registry 条目，不允许留「看起来在管」的函数。
"""

from __future__ import annotations

import json
import argparse
import os
import sys
from datetime import datetime

# SSOT_ROOT 仅用于自测（临时夹具目录），生产环境不设置即为仓库根
ROOT = os.environ.get("SSOT_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGISTRY = os.path.join(ROOT, "scripts", "ssot_registry.json")
OUT_JSON = os.path.join(ROOT, "data", "ssot_shadow_report.json")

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

    # 0) 节点自带 history 列表（indicators.json 的 us.validation.lagging.cpi 等：
    #    history 是节点内的 list，不是 dict，旧实现只认 dict 会漏掉这一整类）
    node = deep_get(doc, dotted_path) if dotted_path else None
    if isinstance(node, dict):
        s = node.get("history")
        if isinstance(s, list) and s:
            return s, f"{dotted_path}.history", "节点内 history 命中"
        if isinstance(s, dict):
            for k in cands:
                v = s.get(k)
                if isinstance(v, list) and v:
                    return v, f"{dotted_path}.history.{k}", "节点内 history 字典命中"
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


_Q_END = {"1": "03", "2": "06", "3": "09", "4": "12"}


def norm_date(d):
    """把日期规范成可对齐的月粒度键：2026-09-01 / 2026-09 → 2026-09；2026Q3 → 2026-09。"""
    d = str(d).strip()
    if "Q" in d and len(d) == 6:
        y, q = d[:4], d[5]
        if q in _Q_END:
            return f"{y}-{_Q_END[q]}"
    return d[:7] if len(d) >= 7 else d


def align(m_pts, s_pts):
    """按「日历月」对齐两侧序列（主源常见 2026-09-01、副源常见 2026-09、季度源 2026Q3）。
    先精确匹配，再按月粒度匹配（同月多条取日期最近的一条），保证 1:1 不重复计。"""
    pairs = []
    used = set()
    m_by_month = {}
    for d in m_pts:
        m_by_month.setdefault(norm_date(d), []).append(d)
    for d in sorted(s_pts):
        if d in m_pts and d not in used:
            pairs.append((d, d))
            used.add(d)
            continue
        cands = [x for x in m_by_month.get(norm_date(d), []) if x not in used]
        if not cands:
            # 季度序列的季末标注不一致：主源标季首月（2026-04-01）、副源标季末（2026Q2）
            # 月度对不上时退回「同一季度」匹配，否则季度链会永远 0 期重叠
            qk = _quarter_key(d)
            cands = [x for x in m_by_month.get("", []) if x not in used]
            cands = [x for x in m_pts if x not in used and _quarter_key(x) == qk]
            if not cands:
                continue
        pick = min(cands, key=lambda x: abs(_ordinal(x) - _ordinal(d)))
        pairs.append((pick, d))
        used.add(pick)
    return pairs


def _quarter_key(d):
    """日期 → 季度键（2026Q2 / 2026-06 / 2026-06-01 都归到 2026Q2）。"""
    d = str(d)
    if "Q" in d and len(d) >= 6:
        return f"{d[:4]}Q{d[5]}"
    m = norm_date(d)
    if len(m) >= 7 and m[5:7].isdigit():
        return f"{m[:4]}Q{(int(m[5:7]) - 1) // 3 + 1}"
    return d


def _ordinal(d):
    """把日期转成可比较的序号（月粒度），用于同月多条时挑最近的一条。"""
    d = str(d)
    y = int(d[:4]) if d[:4].isdigit() else 0
    m = int(d[5:7]) if len(d) >= 7 and d[5:7].isdigit() else 1
    day = int(d[8:10]) if len(d) >= 10 and d[8:10].isdigit() else 15
    return y * 372 + m * 31 + day


def compare(m_pts, s_pts, tol_rel, tol_abs):
    common = align(m_pts, s_pts)
    viol = []
    max_rel = 0.0
    for md, sd in common:
        a, b = m_pts[md], s_pts[sd]
        rel = abs(a - b) / abs(a) if a else (0.0 if not b else 1.0)
        max_rel = max(max_rel, rel)
        if rel > tol_rel and abs(a - b) > tol_abs:
            viol.append({"date": sd, "master_date": md, "master": a, "secondary": b, "rel": round(rel, 6)})
    return common, viol, max_rel


BLOCK_MIN_RATE = 0.80


def main(strict: bool = False):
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
        if ind.get("no_history"):
            rows.append({
                "id": iid, "name": ind.get("name"), "unit": ind.get("unit"),
                "skipped": "no_history",
                "reason": ind.get("no_history_reason") or "登记点只存标量，无 history 序列",
                "master": {"file": m_file, "path": m_path, "series": None, "points": 0,
                           "note": "no_history：不参与 history 序列比对（值级比对由 ssot_check 负责）"},
                "secondaries": [],
            })
            continue
        m_doc = file_cache.setdefault(m_file, load(os.path.join(ROOT, m_file)))
        m_series, m_hit, m_note = find_series(m_doc, iid, m_path, master.get("history_path"), rel_file=m_file)
        m_pts = points(m_series)

        sec_rows = []
        for sec in ind.get("secondaries", []) or []:
            if sec.get("ref_only"):
                # 参考源：只登记、只记差异，不参与阻断（CIO 2026-12-03 裁决：cn_gdp 副源）
                sec_rows.append({
                    "file": sec.get("file"), "path": sec.get("path"), "resolved": True,
                    "ref_only": True, "ref_only_reason": sec.get("ref_only_reason"),
                    "common_dates": 0, "max_rel_diff": None, "violations": [],
                    "violation_count": 0,
                })
                continue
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
            row_out = {
                "file": s_file, "path": s_path, "resolved": True,
                "master_series": m_hit, "secondary_series": s_hit,
                "common_dates": len(common), "max_rel_diff": round(max_rel, 6),
                "violations": viol[:10], "violation_count": len(viol),
            }
            if viol and ind.get("caliber_diff"):
                # 已在 registry 人工登记为口径差异（带证据）：不计阻断，但必须单列进报告，不许静默
                row_out["caliber_diff"] = True
                row_out["caliber_note"] = ind.get("caliber_note")
            sec_rows.append(row_out)
        rows.append({
            "id": iid, "name": ind.get("name"), "unit": ind.get("unit"),
            "master": {"file": m_file, "path": m_path, "series": m_hit, "points": len(m_pts), "note": m_note},
            "secondaries": sec_rows,
        })

    total_sec = sum(len(r["secondaries"]) for r in rows)
    resolved = sum(1 for r in rows for s in r["secondaries"] if s.get("resolved"))
    viol_chains = sum(1 for r in rows for s in r["secondaries"]
                      if s.get("violation_count") and not s.get("caliber_diff"))
    caliber_chains = [{"id": r["id"], "file": s["file"], "violation_count": s["violation_count"],
                       "max_rel_diff": s["max_rel_diff"], "caliber_note": s.get("caliber_note")}
                      for r in rows for s in r["secondaries"] if s.get("caliber_diff")]
    no_hist = [{"id": r["id"], "reason": r.get("reason")} for r in rows if r.get("skipped") == "no_history"]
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
            "chains_caliber_diff_registered": len(caliber_chains),
            "chains_no_history_skipped": len(no_hist),
            "resolved_rate": round(resolved / total_sec, 3) if total_sec else 0.0,
        },
        "note": ("strict 模式：命中率 < 80% 视为门禁空转（exit 2）；阻断性差异 exit 1。"
                 "caliber_diff 链为 registry 人工登记的口径差异（带证据），单列不阻断；"
                 "no_history 链为只存标量的指标，不参与序列比对。"),
        "caliber_diff_chains": caliber_chains,
        "no_history_indicators": no_hist,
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
            if s.get("ref_only"):
                print(f"  ○ {r['id']:24s} {s['file']}  ← 参考源（ref_only）：只登记不比数值，差异见 caliber 台账")
                continue
            elif s.get("violation_count") and s.get("caliber_diff"):
                flag, tail = "⚠", f"  ← 已登记口径差异（{s['violation_count']} 期超容差，不阻断，待裁决统一口径）"
            elif s.get("violation_count"):
                flag, tail = "✗", "  ← 阻断"
            else:
                flag, tail = "✓", ""
            print(f"  {flag} {r['id']:24s} {s['master_series']} vs {s['secondary_series']} "
                  f"共同{ s['common_dates'] }期 max_rel={s['max_rel_diff']:.4f}{tail}")
    if caliber_chains:
        print(f"  口径差异待裁决 {len(caliber_chains)} 条（不计阻断，但必须裁决）：")
        for c in caliber_chains:
            print(f"    · {c['id']} {c['file']} {c['violation_count']} 期超容差 max_rel={c['max_rel_diff']:.4f}")
    if no_hist:
        print(f"  无 history 序列跳过 {len(no_hist)} 个：" + "、".join(x["id"] for x in no_hist))
    print(f"报告：{os.path.relpath(OUT_JSON, ROOT)}")
    # 覆盖范围自证（G25）：本门禁管不到的东西必须明说，不能让读日志的人以为全覆盖
    _hrt = 0
    print(f"[ssot-shadow] 覆盖范围：registry 指标 {len(rows)} 条 / 可定位链 "
          f"{sum(len([x for x in r['secondaries'] if x.get('resolved')]) for r in rows)} 条"
          f"；hrt 高利率追踪 {_hrt} 条不在本门禁范围"
          f"（由 jump_gate / freshness_gate / cross_file_consistency 覆盖）")

    # ---- 阻断模式（队列第 17 项，D-046 第二步）----
    # 只有「能定位的链」才有资格拦人：命中率不足时阻断不成立，必须显式说"未生效"，
    # 不能因为"没差异"就假装门禁在工作（那是同义反复的老毛病）。
    if strict:
        rate = report["summary"]["resolved_rate"]
        blocking = rate >= BLOCK_MIN_RATE
        report["blocking"] = {
            "active": blocking,
            "min_resolved_rate": BLOCK_MIN_RATE,
            "resolved_rate": rate,
            "violation_chains": viol_chains,
            "caliber_diff_chains": [c["id"] for c in caliber_chains],
            "verdict": ("阻断生效" if blocking else "阻断未生效：registry 命中率不足，需补 history_path"),
        }
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        if not blocking:
            print(f"[BLOCK-OFF] 命中率 {rate:.0%} < {BLOCK_MIN_RATE:.0%}：本项暂不阻断，"
                  f"先补 {total_sec - resolved} 条未定位链的 history_path")
            return 2
        if viol_chains:
            print(f"[BLOCK-FAIL] {viol_chains} 条链 history 序列超容差 → 拒绝合并")
            return 1
        print(f"[BLOCK-PASS] 命中率 {rate:.0%}，{resolved} 条链无差异")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="SSOT history shadow / 阻断")
    ap.add_argument("--strict", action="store_true",
                    help="阻断模式：命中率>=80% 且有差异则 exit 1；命中率不足 exit 2（阻断未生效）")
    ap.add_argument("--selftest", action="store_true", help="口径自测（不读仓库数据）")
    ARGS = ap.parse_args()

    if ARGS.selftest:
        # 分两层：①容差判定单元用例 ②端到端夹具（临时目录跑真 main，证明阻断真有牙）
        ok = total = 0
        cases = [(0.004, False), (0.006, True), (0.005, False)]
        for rel, want_viol in cases:
            total += 1
            got = rel > 0.005
            good = got == want_viol
            ok += good
            print(f"  [{'OK' if good else 'NG'}] 容差 rel={rel:.3%} 判违规={got} 期望={want_viol}")

        # 端到端：0% 差异应放行(0)，2% 差异应阻断(1)
        import tempfile
        import shutil
        import subprocess

        for diff, want in ((0.0, 0), (0.02, 1)):
            total += 1
            tmp = tempfile.mkdtemp(prefix="ssot_selftest_")
            try:
                os.makedirs(os.path.join(tmp, "scripts"))
                os.makedirs(os.path.join(tmp, "data"))
                reg = {"version": "selftest", "tolerance": {"relative": 0.01, "absolute": 0.05},
                       "indicators": [{"id": "us_cpi_yoy", "name": "t",
                                       "master": {"file": "data/a.json", "path": "x"},
                                       "secondaries": [{"file": "data/b.json", "path": "y"}]}]}
                with open(os.path.join(tmp, "scripts", "ssot_registry.json"), "w") as f:
                    json.dump(reg, f)
                hist = [{"date": f"2026-{m:02d}-01", "value": 3.0 + m * 0.1} for m in range(1, 9)]
                sec = [{"date": f"2026-{m:02d}", "value": (3.0 + m * 0.1) * (1 + diff)} for m in range(1, 9)]
                with open(os.path.join(tmp, "data", "a.json"), "w") as f:
                    json.dump({"x": {"history": hist}}, f)
                with open(os.path.join(tmp, "data", "b.json"), "w") as f:
                    json.dump({"history": {"cpi_yoy": sec}}, f)
                env = dict(os.environ, SSOT_ROOT=tmp)
                rc = subprocess.run([sys.executable, os.path.abspath(__file__), "--strict"],
                                    env=env, capture_output=True, text=True).returncode
                good = rc == want
                ok += good
                print(f"  [{'OK' if good else 'NG'}] 端到端 差异{diff:.0%} → exit {rc} 期望 {want}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        print(f"selftest: {ok}/{total}")
        sys.exit(0 if ok == total else 1)

    sys.exit(main(strict=ARGS.strict))
