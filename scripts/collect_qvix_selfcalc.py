#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QVIX 自算接管：50ETF 期权近月平值隐含波动率（队列第 12 项）

背景：optbbs k.csv 自 2026-11-19 起末行全空，QVIX 断更；自算 ATM IV 作为接管源，
      但必须先证明「与 QVIX 重叠期相关性 >= 0.9」才允许接管（tools/healthcheck/qvix_overlap_check.py 判定）。

口径：
  spot   510050 收盘（新浪 fund_etf_hist_sina，备源东财 fund_etf_hist_em）
  chain  华夏上证50ETF期权近月合约（option_finance_board）
  IV     每张合约用 Black-76（F=spot·e^{rT}）二分反解，r 取 dr007（缺省 2%）
  ATM    取 |K/F−1| <= 2% 的合约，看涨/看跌 IV 各取均值，最终 atm_iv = 两侧均值 ×100

输出：data/qvix_selfcalc.json（逐日累积，供重叠相关性检验）
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sys
from math import exp, log, sqrt
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "qvix_selfcalc.json"
N = NormalDist().cdf


def bs_price(F: float, K: float, T: float, sig: float, cp: str) -> float:
    if T <= 0 or sig <= 0:
        return max(0.0, (F - K) if cp == "C" else (K - F))
    d1 = (log(F / K) + 0.5 * sig * sig * T) / (sig * sqrt(T))
    d2 = d1 - sig * sqrt(T)
    return F * N(d1) - K * N(d2) if cp == "C" else K * N(-d2) - F * N(-d1)


def implied_vol(price: float, F: float, K: float, T: float, cp: str):
    intrinsic = max(0.0, (F - K) if cp == "C" else (K - F))
    if price <= intrinsic + 1e-6:
        return None
    lo, hi = 1e-4, 3.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs_price(F, K, T, mid, cp) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def vix_like_index(day: dt.date, S: float, rows: list, r: float):
    """模型无关隐含波动率指数（CBOE VIX 公式，用上交所官方逐合约 IV 反推 OTM 价）

    σ² = (2/T)Σ(ΔK/K²)e^{rT}Q(K) − (1/T)(F/K0 − 1)²，指数 = 100·σ
    与中证 QVIX 同方法论（方差互换），比「平值 IV 平均」更接近 QVIX。
    rows: [(cp, K, iv, T)]，取最大 T（近月）为当日期限
    """
    if not rows:
        return None
    T = max(x[3] for x in rows)
    F = S * exp(r * T)
    q = {}
    for cp, K, iv, Tc in rows:
        if abs(Tc - T) > 1e-9:
            continue
        if (cp == "C" and K >= F) or (cp == "P" and K <= F):
            q[K] = bs_price(F, K, T, iv, cp)
    Ks = sorted(q)
    if len(Ks) < 5:
        return None
    K0 = min(Ks, key=lambda k: abs(k - F))
    s2 = 0.0
    for i, k in enumerate(Ks):
        dk = ((Ks[i + 1] - Ks[i - 1]) / 2 if 0 < i < len(Ks) - 1
              else (Ks[1] - Ks[0] if i == 0 else Ks[-1] - Ks[-2]))
        s2 += dk / (k * k) * exp(r * T) * q[k]
    s2 = 2 / T * s2 - (1 / T) * (F / K0 - 1) ** 2
    if s2 <= 0:
        return None
    return round(100 * sqrt(s2), 2)


def spot_510050():
    try:
        import akshare as ak
        df = ak.fund_etf_hist_sina(symbol="sh510050")
        row = df.iloc[-1]
        return float(row["close"]), str(row["date"])[:10], "sina:sh510050"
    except Exception as exc:
        import akshare as ak
        end = dt.date.today().strftime("%Y%m%d")
        start = (dt.date.today() - dt.timedelta(days=20)).strftime("%Y%m%d")
        df = ak.fund_etf_hist_em(symbol="510050", period="daily",
                                 start_date=start, end_date=end, adjust="")
        row = df.iloc[-1]
        return float(row["收盘"]), str(row["日期"])[:10], "em:510050"


def risk_free():
    try:
        # [2026-12-03 修] 原路径 data/indicators.json 不存在（真源在 macro-econ-dashboard/data/），
        # 异常被 except 吞掉 → 永远回落到硬编码 0.02，DR007 真实 1.381% 从未被用上（静默错误读取）
        d = json.loads((ROOT / "macro-econ-dashboard" / "data" / "indicators.json")
                       .read_text(encoding="utf-8"))
        v = (d.get("china", {}).get("policy", {}).get("monetary", {})
              .get("dr007", {}).get("value"))
        if isinstance(v, (int, float)) and 0 < v < 20:
            return float(v) / 100.0
    except Exception:
        pass
    return 0.02


def fourth_wednesday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 1)
    weds = [d + dt.timedelta(days=i) for i in range(31)
            if (d + dt.timedelta(days=i)).month == month
            and (d + dt.timedelta(days=i)).weekday() == 2]
    return weds[3]


def pick_chain(today: dt.date):
    """取最近到期月份的合约表；返回 (df, expiry, tag)"""
    import akshare as ak
    cands = []
    y, m = today.year, today.month
    for k in range(0, 3):
        mm = m + k
        yy = y + (mm - 1) // 12
        mm = (mm - 1) % 12 + 1
        expiry = fourth_wednesday(yy, mm)
        if expiry <= today:
            continue
        cands.append((expiry, f"{yy % 100:02d}{mm:02d}"))
    cands.sort()
    last_err = None
    for expiry, tag in cands:
        for end_month in (tag, f"{tag[0]}{int(tag[1:])}"):
            try:
                df = ak.option_finance_board(symbol="华夏上证50ETF期权", end_month=end_month)
                if df is not None and not df.empty:
                    codes = "".join(str(x) for x in df["合约交易代码"].head(5))
                    if tag in codes:
                        return df, expiry, tag
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"近月合约表取不到：{last_err}")


def backfill(start: str, end: str) -> int:
    """用上交所官方风险指标（option_risk_indicator_sse）回补 ATM IV 历史，用于与 QVIX 建重叠窗口

    每行给 合约交易代码 + 隐含波动率；行权价从代码末 5 位解析（如 ...A02650 → 2.650）。
    ATM 判定：|K/spot − 1| <= 2%，看涨/看跌各取均值。spot 取新浪 510050 当日收盘。
    """
    import akshare as ak
    import pandas as pd

    spot_hist = ak.fund_etf_hist_sina(symbol="sh510050")
    spot_map = {str(r["date"])[:10]: float(r["close"]) for _, r in spot_hist.iterrows()}
    r = risk_free()

    doc = {"schema": "qvix_selfcalc/v1",
           "note": "50ETF 近月平值 IV；live=快照反解，backfill=上交所风险指标回补；接管需 r>=0.9",
           "source_used": "selfcalc:atm_iv", "points": []}
    if OUT.exists():
        try:
            doc = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            pass
    pts = {p["date"]: p for p in doc.get("points", [])}

    days = [d.date() for d in pd.bdate_range(start, end)]
    added, skipped = 0, []
    for day in days:
        if day.weekday() >= 5:
            continue
        ds = day.isoformat()
        if ds not in spot_map:
            skipped.append(f"{ds}(无现货)")
            continue
        try:
            df = ak.option_risk_indicator_sse(date=day.strftime("%Y%m%d"))
        except Exception as exc:
            skipped.append(f"{ds}({type(exc).__name__})")
            continue
        if df is None or df.empty:
            skipped.append(f"{ds}(空)")
            continue
        spot = spot_map[ds]
        near, allrows = [], []
        for _, row in df.iterrows():
            code = str(row.get("合约交易代码", ""))
            if not code.startswith("510050"):
                continue
            cp = "C" if "C" in code[6:7] else "P"
            try:
                K = int(code[-5:]) / 1000.0
                iv = float(row.get("隐含波动率") or 0)
            except Exception:
                continue
            if iv <= 0 or K <= 0:
                continue
            try:
                ym = int(code[7:11])
                expiry = fourth_wednesday(2000 + ym // 100, ym % 100)
                Tc = (expiry - day).days / 365.0
            except Exception:
                continue
            if 0.02 < Tc <= 0.25:
                allrows.append((cp, K, iv, Tc))
            if abs(K / spot - 1) <= 0.02:
                near.append({"cp": cp, "K": K, "iv": iv})
        if len(near) < 4:
            skipped.append(f"{ds}(平值不足 {len(near)})")
            continue
        calls = [x["iv"] for x in near if x["cp"] == "C"]
        puts = [x["iv"] for x in near if x["cp"] == "P"]
        iv_c = sum(calls) / len(calls) if calls else None
        iv_p = sum(puts) / len(puts) if puts else None
        parts = [v for v in (iv_c, iv_p) if v]
        if not parts:
            skipped.append(f"{ds}(无 IV)")
            continue
        vix_like = vix_like_index(day, spot, allrows, r)
        pts[ds] = {"date": ds, "atm_iv": round(sum(parts) / len(parts) * 100, 2),
                   "iv_index": vix_like,
                   "iv_call": round(iv_c * 100, 2) if iv_c else None,
                   "iv_put": round(iv_p * 100, 2) if iv_p else None,
                   "spot": spot, "spot_src": "sina:sh510050", "r": r,
                   "n_atm": len(near), "method": "sse_risk_indicator"}
        added += 1

    doc["points"] = [pts[k] for k in sorted(pts)]
    doc["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] 回补 {start}~{end}：新增/更新 {added} 天，累计 {len(doc['points'])} 点；"
          f"跳过 {len(skipped)} 天 {skipped[:6]}")
    return 0 if added else 2


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="QVIX 自算 ATM IV（live 快照 / backfill 官方回补）")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--start", default="2026-09-01")
    ap.add_argument("--end", default=dt.date.today().isoformat())
    a = ap.parse_args()
    if a.backfill:
        return backfill(a.start, a.end)

    import akshare as ak  # noqa: F401
    today = dt.date.today()
    spot, spot_date, spot_src = spot_510050()
    df, expiry, tag = pick_chain(today)
    r = risk_free()
    T = max((expiry - today).days, 1) / 365.0
    F = spot * exp(r * T)

    rows = []
    for _, row in df.iterrows():
        code = str(row["合约交易代码"])
        cp = "C" if "C" in code[6:7] else "P"
        try:
            K = float(row["行权价"])
            px = float(row["当前价"])
        except Exception:
            continue
        if px <= 0 or K <= 0:
            continue
        v = implied_vol(px, F, K, T, cp)
        if v:
            rows.append({"cp": cp, "K": K, "iv": v, "px": px})

    near = [x for x in rows if abs(x["K"] / F - 1) <= 0.02]
    if len(near) < 4:
        print(f"[FAIL] 平值合约不足：{len(near)} 张（总 {len(rows)}）")
        return 2
    calls = [x["iv"] for x in near if x["cp"] == "C"]
    puts = [x["iv"] for x in near if x["cp"] == "P"]
    iv_c = sum(calls) / len(calls) if calls else None
    iv_p = sum(puts) / len(puts) if puts else None
    parts = [v for v in (iv_c, iv_p) if v]
    atm = sum(parts) / len(parts) * 100

    point = {"date": spot_date, "atm_iv": round(atm, 2),
             "iv_call": round(iv_c * 100, 2) if iv_c else None,
             "iv_put": round(iv_p * 100, 2) if iv_p else None,
             "spot": spot, "spot_src": spot_src, "expiry": expiry.isoformat(),
             "days": (expiry - today).days, "T": round(T, 4), "r": r,
             "n_contracts": len(rows), "n_atm": len(near),
             "stamped_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    doc = {"schema": "qvix_selfcalc/v1",
           "note": "50ETF 近月平值 IV（Black-76 反解）；接管需重叠期 r>=0.9",
           "source_used": "selfcalc:atm_iv", "points": []}
    if OUT.exists():
        try:
            doc = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            pass
    pts = [p for p in doc.get("points", []) if p.get("date") != point["date"]]
    pts.append(point)
    pts.sort(key=lambda p: p["date"])
    doc["points"] = pts
    doc["updated_at"] = point["stamped_at"]
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[OK] {point['date']} ATM IV={point['atm_iv']}%（call={point['iv_call']} put={point['iv_put']}）"
          f" spot={spot}({spot_src}) expiry={point['expiry']} T={point['T']} "
          f"合约 {point['n_contracts']}/平值 {point['n_atm']}；累积 {len(pts)} 点")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[qvix-selfcalc] 运行错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(2)
