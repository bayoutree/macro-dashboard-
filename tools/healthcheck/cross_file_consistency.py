#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G3-跨文件：同指标在多份产物里的值必须一致（源 vs 源，不只页面 vs 源）

背景：2026-12-03 us_cpi 出现跨文件双值——indicators.json=3.7173@2026-09 与
us_macro.json=4.0806@2026-10 同时在页面上，差 0.31pp。既有门禁只比「页面 vs 源」，
不管「源 vs 源」，于是两个源各自自洽、合起来矛盾。

本脚本维护一张「同指标多登记处」清单（GROUPS），逐组比对：
  1. date 一致（月频指标按 YYYY-MM 比，容许 YYYY-MM 与 YYYY-MM-DD 写法差异）
  2. value 一致（容差 tol，默认 0.01）
  3. history 末点与 value 一致（防「改了卡值忘了改序列」）
任一不符 → FAIL，exit 1。

用法：
  python3 tools/healthcheck/cross_file_consistency.py            # 校验
  python3 tools/healthcheck/cross_file_consistency.py --selftest # 一键自测（造漂移，必须变红）
  python3 tools/healthcheck/cross_file_consistency.py --json     # 机器可读
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "data", "cross_file_consistency.json")

# 同指标多登记处：一处改动必须同步全部登记处
GROUPS = [
    {
        "id": "us_cpi_yoy",
        "label": "美国 CPI 同比（%）",
        "tol": 0.01,
        "members": [
            {"name": "indicators.us.validation.lagging.cpi",
             "file": "macro-econ-dashboard/data/indicators.json",
             "path": "us.validation.lagging.cpi"},
            {"name": "indicators.us.economic_cycle.quadrant_indicators.cpi",
             "file": "macro-econ-dashboard/data/indicators.json",
             "path": "us.economic_cycle.quadrant_indicators.cpi"},
            {"name": "us_macro.lagging.cpi_yoy",
             "file": "data/us_macro.json",
             "path": "lagging.cpi_yoy"},
        ],
    },
    {
        "id": "us_gdp",
        "label": "美国 GDP 同比（%）",
        "tol": 0.02,
        "members": [
            {"name": "indicators.us.validation.coincident.gdp",
             "file": "macro-econ-dashboard/data/indicators.json",
             "path": "us.validation.coincident.gdp"},
            {"name": "indicators.us.economic_cycle.quadrant_indicators.gdp",
             "file": "macro-econ-dashboard/data/indicators.json",
             "path": "us.economic_cycle.quadrant_indicators.gdp"},
        ],
    },
]


_NAME_SEL = __import__("re").compile(r"^(\w+)\[name=(.+)\]$")


def deep_get(doc, path):
    cur = doc
    for seg in path.split("."):
        _m = _NAME_SEL.match(seg)
        if _m:
            # [D-052 附四] 按 name 定位数组元素：indicators[name=核心PCE]
            lst = cur.get(_m.group(1)) if isinstance(cur, dict) else None
            if not isinstance(lst, list):
                return None
            hit = next((x for x in lst if isinstance(x, dict) and x.get("name") == _m.group(2)), None)
            if hit is None:
                return None
            cur = hit
            continue
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def ym(s):
    """把 2026-09 / 2026-09-01 统一成 2026-09"""
    return str(s)[:7] if s else None


def hist_tail(node):
    h = node.get("history") or []
    if not h:
        return None
    last = h[-1]
    if isinstance(last, dict):
        return ym(last.get("date")), last.get("value")
    if isinstance(last, (list, tuple)) and len(last) >= 2:
        return ym(last[0]), last[1]
    return None


def load(files_cache, rel):
    if rel in files_cache:
        return files_cache[rel]
    p = os.path.join(ROOT, rel)
    try:
        with open(p, encoding="utf-8") as f:
            files_cache[rel] = json.load(f)
    except Exception as e:  # noqa: BLE001
        files_cache[rel] = {"__error__": f"{type(e).__name__}: {e}"}
    return files_cache[rel]


# [D-052 附四] 高利率跟踪器 9 条 × 三副本（v4 / v3 / 兜底副本）一致性
# 事故背景：2026-12-03 兜底副本 cycle_position.json 里 ECI 还是 -2.71@2024、名字还是
# 「5Y-5Y远期实际利率」，v4 加载失败回退时页面就显示旧错值——三副本没有任何门禁比对。
_HRT_NAMES = [
    "全球储蓄-投资缺口", "美国利息/财政收入", "TFP 5年均值", "ECI 5年均值",
    "10Y实际利率(TIPS)", "ACM期限溢价", "30Y盈亏平衡通胀", "高收益债利差", "核心PCE",
]
_HRT_FILES = [
    ("v4", "data/cycle_position_v4.json"),
    ("v3", "data/cycle_position_v3.json"),
    ("兜底副本", "data/cycle_position.json"),
]
for _n in _HRT_NAMES:
    GROUPS.append({
        "id": f"hrt_three_copies::{_n}",
        "label": f"高利率跟踪器·{_n}（v4/v3/兜底副本一致）",
        "tol": 1e-6,
        # hrt 的 last_updated 是「期末规范化」日期（年度值按 12-31、季度按季末），
        # 而 history 锚点保留原始标注（2024 / 2026Q3 / 2025-01-01）——
        # 两者语义相同、字符串不同，做日期字符串比对必假阳；值比对照旧保留。
        "tail_check": False,
        "members": [
            {"name": f"{lbl}.{_n}", "file": f,
             "path": f"cross_analysis.high_rate_tracker.indicators[name={_n}]",
             "value_key": "current_value", "date_key": "last_updated"}
            for lbl, f in _HRT_FILES
        ],
    })


def check(groups=GROUPS, files_cache=None):
    files_cache = {} if files_cache is None else files_cache
    results = []
    for g in groups:
        rows = []
        for m in g["members"]:
            doc = load(files_cache, m["file"])
            if "__error__" in doc:
                rows.append({"name": m["name"], "status": "FAIL", "why": f"读不到文件：{doc['__error__']}"})
                continue
            node = deep_get(doc, m["path"])
            if not isinstance(node, dict):
                rows.append({"name": m["name"], "status": "FAIL", "why": f"路径不存在：{m['path']}"})
                continue
            _vk = m.get("value_key") or "value"
            _dk = m.get("date_key") or "date"
            val, date = node.get(_vk), ym(node.get(_dk))
            tail = hist_tail(node)
            rows.append({"name": m["name"], "status": "OK", "value": val, "date": date,
                         "history_tail": tail})
        # 组内比对
        ok_rows = [r for r in rows if r["status"] == "OK"]
        issues = []
        for r in rows:
            if r["status"] != "OK":
                issues.append(f"{r['name']}：{r['why']}")
        if len(ok_rows) >= 2:
            base = ok_rows[0]
            for r in ok_rows[1:]:
                if r["date"] != base["date"]:
                    issues.append(f"日期不一致：{base['name']}={base['date']} vs {r['name']}={r['date']}")
                try:
                    diff = abs(float(r["value"]) - float(base["value"]))
                except (TypeError, ValueError):
                    issues.append(f"值非数值：{r['name']}={r['value']!r}")
                    continue
                if diff > g["tol"]:
                    issues.append(f"值不一致（差 {round(diff, 4)} > {g['tol']}）："
                                  f"{base['name']}={base['value']} vs {r['name']}={r['value']}")
        for r in ok_rows if g.get("tail_check", True) else []:
            t = r.get("history_tail")
            if t and t[0] and t[1] is not None:
                if t[0] != r["date"]:
                    issues.append(f"history 末点日期 {t[0]} ≠ 卡值日期 {r['date']}（{r['name']}）")
                else:
                    try:
                        if abs(float(t[1]) - float(r["value"])) > g["tol"]:
                            issues.append(f"history 末点值 {t[1]} ≠ 卡值 {r['value']}（{r['name']}）")
                    except (TypeError, ValueError):
                        pass
        results.append({"id": g["id"], "label": g["label"], "tol": g["tol"],
                        "members": rows, "issues": issues,
                        "status": "FAIL" if issues else "PASS"})
    return results


def selftest():
    """造三类漂移，必须变红：①值漂移 ②日期漂移 ③history 末点漂移"""
    import copy
    cases = []
    for kind in ("value", "date", "hist"):
        cache = {}
        # 预热真实文件
        for g in GROUPS:
            for m in g["members"]:
                load(cache, m["file"])
        base = copy.deepcopy(cache)
        g = GROUPS[0]
        if kind == "hist":
            # 找带 history 的登记处（us_macro.lagging.cpi_yoy 的序列在顶层 history.cpi_yoy）
            cands = [mm for mm in g["members"]
                     if (deep_get(cache[mm["file"]], mm["path"]) or {}).get("history")]
            m = cands[0]
        else:
            m = g["members"][-1]
        node = deep_get(cache[m["file"]], m["path"])
        if kind == "value":
            node["value"] = round(float(node["value"]) + 0.31, 4)
        elif kind == "date":
            node["date"] = "2026-10-01"
        else:
            _h = node.get("history") or []
            if _h and isinstance(_h[-1], dict):
                _h[-1]["value"] = round(float(_h[-1]["value"]) + 0.5, 4)
        res = check(files_cache=cache)
        red = any(r["status"] == "FAIL" for r in res)
        cases.append({"case": kind, "expect": "FAIL", "got": "FAIL" if red else "PASS",
                      "ok": red})
        cache.clear()
        cache.update(base)
    # 正例：真实仓库必须 PASS
    real = check()
    cases.append({"case": "repo_clean", "expect": "PASS",
                  "got": "PASS" if all(r["status"] == "PASS" for r in real) else "FAIL",
                  "ok": all(r["status"] == "PASS" for r in real)})
    passed = sum(1 for c in cases if c["ok"])
    for c in cases:
        print(f"  [{'OK' if c['ok'] else 'NG'}] {c['case']}: expect {c['expect']} got {c['got']}")
    print(f"selftest: {passed}/{len(cases)}")
    return 0 if passed == len(cases) else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    res = check()
    bad = [r for r in res if r["status"] == "FAIL"]
    for r in res:
        print(f"[{r['status']}] {r['id']}（{r['label']}）")
        for m in r["members"]:
            print(f"    - {m['name']}: {m.get('value')} @ {m.get('date')}")
        for i in r["issues"]:
            print(f"    ! {i}")
    try:
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump({"generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                       "groups": res}, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass
    print(f"结论：{'PASS' if not bad else 'FAIL'}（{len(res) - len(bad)}/{len(res)} 组一致）")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
