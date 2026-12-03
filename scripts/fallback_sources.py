#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""备源补齐（队列第 14 项）：乐咕（legulegu）三条指标的主备切换实现

背景：`pe_percentile`、`legulegu_gxl_spread`、`legulegu_break_net` 三条都只有一个源
（乐咕），乐咕一挂/一改版就整条链断，且断的时候没有第二条路。本模块给出可用备源：

  1) pe_percentile（沪深300 PE）
     主：ak.stock_index_pe_lg（乐咕，含全历史 → 可算 5 年分位）
     备：ak.index_value_csindex(symbol="000300")（**中证指数官方**，市盈率1=静态、市盈率2=TTM）
         边界：该接口只回最近 20 个交易日 → **只能给当前 PE 值，给不了 5 年分位**，
         所以备源启用时分位必须灰灯，不得拿短窗口硬算分位。

  2) legulegu_gxl_spread（股债利差 = 盈利收益率 − 10 年国债）
     主：乐咕
     备：**全自算** = 1/PE_TTM(中证官方 000300) × 100 − treasury_10y（仓库内已有）
         边界：无（两项都是官方/自算），可用。

  3) legulegu_break_net（全 A 破净率）
     主：乐咕 ak.stock_a_below_net_asset_statistics
     备：东财 push2 全 A 市净率计数（PB<1 家数 / 有效样本数）
         边界：push2 有 IP 限流（实测 Push2RateLimitError），不是稳定备源；
         当前判定「无可自动化备源」→ 灰灯，台账写清，不假装有备源。

用法：
  python3 scripts/fallback_sources.py --probe        # 三条各跑一次主备对比，写 data/fallback_probe.json
  python3 scripts/fallback_sources.py --selftest     # 口径换算自测（不联网）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "fallback_probe.json")


# ---------------------------------------------------------------- 备源实现

def pe_csindex(index_code: str = "000300"):
    """中证指数官方估值：返回 (pe_static, pe_ttm, date, n_rows)"""
    import akshare as ak
    df = ak.index_value_csindex(symbol=index_code)
    if df is None or df.empty:
        raise RuntimeError("index_value_csindex 空返回")
    df = df.sort_values("日期")
    last = df.iloc[-1]
    return (float(last["市盈率1"]), float(last["市盈率2"]),
            str(last["日期"])[:10], len(df))


def gxl_spread_selfcalc(pe_ttm: float, treasury_10y: float) -> float:
    """股债利差（%）= 100/PE_TTM − 10Y 国债收益率（%）

    与乐咕口径的差别：乐咕用「全 A 或 300 的 E/P」，这里固定用沪深300 PE_TTM，
    所以只在「同为 300 口径」时可比；用作降级值时必须打 caliber 标记。
    """
    return round(100.0 / pe_ttm - float(treasury_10y), 4)


def break_net_em():
    """东财全 A 破净率：PB<1 家数 / 有效 PB 样本数（%）"""
    import akshare as ak
    df = ak.stock_zh_a_spot_em()
    col = [c for c in df.columns if "市净" in c][0]
    s = df[col].dropna()
    if s.empty:
        raise RuntimeError("东财无有效市净率")
    return round(float((s < 1).sum()) / float(len(s)) * 100, 2), int((s < 1).sum()), int(len(s))


def read_treasury_10y() -> float:
    for rel, path in (("macro-econ-dashboard/data/indicators.json", "us.policy.monetary.ust_10y.value"),
                      ("data/us_macro.json", "rates.yield_10y.value")):
        try:
            doc = json.load(open(os.path.join(ROOT, rel), encoding="utf-8"))
            cur = doc
            for seg in path.split("."):
                cur = cur[seg]
            if isinstance(cur, (int, float)):
                return float(cur)
        except Exception:
            continue
    raise RuntimeError("读不到 treasury_10y")


def read_primary(rel: str, path: str):
    """读主源当前值；文件里没有顶层 value 时取 history 末点（这两条都是序列型文件）"""
    try:
        doc = json.load(open(os.path.join(ROOT, rel), encoding="utf-8"))
    except Exception:
        return None
    cur = doc
    try:
        for seg in path.split("."):
            cur = cur[seg]
        return cur
    except Exception:
        pass
    h = doc.get("history") or []
    if h and isinstance(h[-1], dict):
        return h[-1].get("value")
    return None


# ---------------------------------------------------------------- 探针

CASES = [
    {"id": "pe_percentile", "label": "沪深300 PE分位",
     "primary": ("data/timing_scores.json", "dimensions.valuation.indicators.hs300_pe_percentile.value"),
     "backup": "csindex", "percentile_ok": False},
    {"id": "legulegu_gxl_spread", "label": "股债利差（上证A股股息率−10Y）",
     "primary": ("data/all_a_gxl_spread.json", "value"),
     "backup": "selfcalc", "percentile_ok": True},
    {"id": "legulegu_break_net", "label": "全A破净率",
     "primary": ("data/break_net_asset_rate.json", "value"),
     "backup": "em_push2", "percentile_ok": True},
]


def probe() -> dict:
    rows = []
    pe = pe_ttm = None
    for c in CASES:
        row = {"id": c["id"], "label": c["label"], "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        pv = read_primary(*c["primary"])
        row["primary_value"] = pv
        try:
            if c["backup"] == "csindex":
                pe, pe_ttm, d, n = pe_csindex()
                row.update({"backup_value": pe_ttm, "backup_source": "csindex:index_value_csindex",
                            "backup_date": d, "backup_rows": n,
                            "backup_verdict": "value_only", "comparable": False,
                            "incomparable_reason": "主源是分位(%)，备源是 PE 绝对值(倍)，量纲不同不可直接比；"
                                                   "备源只能证明「PE 有官方数」，不能替代分位",
                            "note": "中证官方只回 20 个交易日 → 只能给当前 PE，5 年分位不可算（灰灯）"})
            elif c["backup"] == "selfcalc":
                if pe_ttm is None:
                    pe, pe_ttm, d, n = pe_csindex()
                y10 = read_treasury_10y()
                val = gxl_spread_selfcalc(pe_ttm, y10)
                row.update({"backup_value": val, "backup_source": "selfcalc:100/PE_TTM(000300)-ust_10y",
                            "inputs": {"pe_ttm": pe_ttm, "ust_10y": y10},
                            "backup_verdict": "usable", "comparable": False,
                            "incomparable_reason": "主源=上证A股股息率−10Y；备源=沪深300盈利收益率−10Y。"
                                                   "两者是不同口径的股债性价比，降级时必须打 caliber=300_selfcalc，"
                                                   "并在重叠窗口估换算系数后再接续（本项仅证明「有可用数」）",
                            "note": "自算口径固定沪深300；与乐咕口径不同，降级时须打 caliber=300_selfcalc"})
            elif c["backup"] == "em_push2":
                val, n_below, n_all = break_net_em()
                row.update({"backup_value": val, "backup_source": "em_push2:PB<1 计数",
                            "n_below": n_below, "n_all": n_all,
                            "backup_verdict": "usable"})
        except Exception as exc:  # noqa: BLE001
            row.update({"backup_value": None, "backup_verdict": "unavailable",
                        "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
            if c["backup"] == "em_push2":
                row["note"] = "东财 push2 有 IP 限流（实测 Push2RateLimitError）→ 当前无可自动化备源，灰灯"
        # 差异评估
        try:
            if row.get("comparable") is False:
                raise StopIteration
            if row.get("backup_value") is not None and isinstance(row.get("primary_value"), (int, float)):
                a, b = float(row["primary_value"]), float(row["backup_value"])
                row["diff"] = round(b - a, 4)
                row["diff_pct"] = round((b - a) / a * 100, 2) if a else None
        except StopIteration:
            row["diff"] = None
        except Exception:
            pass
        rows.append(row)
    return {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "rows": rows}


def selftest() -> int:
    cases = [
        ("股债利差换算 1/13.29-1.8", round(gxl_spread_selfcalc(13.29, 1.8), 4), round(100 / 13.29 - 1.8, 4)),
        ("股债利差换算 1/15.24-2.5", round(gxl_spread_selfcalc(15.24, 2.5), 4), round(100 / 15.24 - 2.5, 4)),
    ]
    ok = 0
    for name, got, want in cases:
        good = abs(got - want) < 1e-6
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {name}: {got} vs {want}")
    # 边界：PE 为 0 或负应抛错（不许算出无穷）
    try:
        gxl_spread_selfcalc(0, 2)
        print("  [NG] PE=0 未报错")
    except Exception:
        print("  [OK] PE=0 正确报错")
        ok += 1
    print(f"selftest: {ok}/{len(cases) + 1}")
    return 0 if ok == len(cases) + 1 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    doc = probe()
    json.dump(doc, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    for r in doc["rows"]:
        print(f"[{r.get('backup_verdict')}] {r['id']}（{r['label']}）主={r.get('primary_value')} 备={r.get('backup_value')}"
              f" diff={r.get('diff')} src={r.get('backup_source')}")
        if r.get("note"):
            print(f"    {r['note']}")
        if r.get("error"):
            print(f"    error: {r['error']}")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
