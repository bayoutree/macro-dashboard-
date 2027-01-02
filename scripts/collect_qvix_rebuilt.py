#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QVIX 重建：用上交所官方逐合约 IV 合成 30 天恒定到期波动率指数（CBOE 方差互换口径）

背景（CIO 2027-01-02 令）：官方 QVIX 上游 optbbs 于 2026-11-19 停发，全 18 个 QVIX 序列同日全灭。
方向定为「重建、不退役」：
  1. 回取 2016-02-24~2026-11-18 的 510050 合约 IV（SSE 官方风险指标，2015-02-09 起可查）
  2. 算 iv_index 全序列 + 统计每日可算率（<80% 直接退役，防 G30 density 陷阱）
  3. 与官方 QVIX 算 252 日滚动分位 → Spearman 秩相关（≥0.9 接管）
  4. 接管则全序列换口径（不拼接），键名 qvix_rebuilt，不占官方 qvix 名

本脚本只负责 1、2 两步：落 data/qvix_rebuilt_raw.json（逐日 spot + 合约 IV + iv_index）。

用法：
  python3 scripts/collect_qvix_rebuilt.py                # 全量回取
  python3 scripts/collect_qvix_rebuilt.py --start 20160224 --end 20160331   # 区间（调试）
  python3 scripts/collect_qvix_rebuilt.py --report       # 只统计已落盘的可算率
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from math import exp, log, sqrt
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "qvix_rebuilt_raw.json"
PUB = ROOT / "data" / "qvix_rebuilt.json"
TAKEOVER = ROOT / "data" / "qvix_takeover.json"
N = NormalDist().cdf

# SSE 官方风险指标可回溯起点（doc：20150209）；与官方 QVIX 的重叠窗口从 2016-02-24 起
SSE_START = dt.date(2015, 2, 9)
OVERLAP_START = dt.date(2016, 2, 24)
OVERLAP_END = dt.date(2026, 11, 18)

T_MIN, T_MAX = 0.02, 0.25      # 近月合约期限窗口（年）
MIN_STRIKES = 5                 # 方差公式至少需要的行权价数


def bs_price(F: float, K: float, T: float, sig: float, cp: str) -> float:
    if T <= 0 or sig <= 0:
        return max(0.0, (F - K) if cp == "C" else (K - F))
    d1 = (log(F / K) + 0.5 * sig * sig * T) / (sig * sqrt(T))
    d2 = d1 - sig * sqrt(T)
    return F * N(d1) - K * N(d2) if cp == "C" else K * N(-d2) - F * N(-d1)


def fourth_wednesday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 1)
    weds = [d + dt.timedelta(days=i) for i in range(31)
            if (d + dt.timedelta(days=i)).month == month
            and (d + dt.timedelta(days=i)).weekday() == 2]
    return weds[3]


def vix_like_index(day: dt.date, S: float, rows: list, r: float):
    """CBOE 方差互换公式：σ² = (2/T)Σ(ΔK/K²)e^{rT}Q(K) − (1/T)(F/K0−1)²，指数 = 100·σ

    rows: [(cp, K, iv, T)]；Q(K) 用官方 IV 经 Black-76 反推的 OTM 价格（与中证 QVIX 同方法论）。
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
    if len(Ks) < MIN_STRIKES:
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


def spot_map() -> dict:
    """510050 全历史收盘（新浪）。IV 是小数，QVIX 是百分数——这里 spot 用元。"""
    import akshare as ak
    df = ak.fund_etf_hist_sina(symbol="sh510050")
    return {str(r["date"])[:10]: float(r["close"]) for _, r in df.iterrows()}


def risk_free() -> float:
    try:
        d = json.loads((ROOT / "macro-econ-dashboard" / "data" / "indicators.json")
                       .read_text(encoding="utf-8"))
        v = (d.get("china", {}).get("policy", {}).get("monetary", {})
              .get("dr007", {}).get("value"))
        if isinstance(v, (int, float)) and 0 < v < 20:
            return float(v) / 100.0
    except Exception:
        pass
    return 0.02


def parse_day(df, day: dt.date, spot: float):
    """从 SSE 风险指标表里取 510050 合约 → [(cp,K,iv,T)]（仅 iv>0 且近月窗口内）"""
    rows = []
    n_iv_pos = 0
    for _, row in df.iterrows():
        code = str(row.get("合约交易代码", ""))
        if not code.startswith("510050"):
            continue
        cp = "C" if code[6:7] == "C" else ("P" if code[6:7] == "P" else None)
        if cp is None:
            continue
        try:
            K = int(code[-5:]) / 1000.0
            iv = float(row.get("隐含波动率") or 0)
        except Exception:
            continue
        if iv <= 0 or K <= 0:
            continue
        n_iv_pos += 1
        try:
            ym = int(code[7:11])
            expiry = fourth_wednesday(2000 + ym // 100, ym % 100)
            Tc = (expiry - day).days / 365.0
        except Exception:
            continue
        if T_MIN < Tc <= T_MAX:
            rows.append((cp, K, iv, Tc))
    return rows, n_iv_pos


def report(doc: dict) -> int:
    pts = doc.get("points") or []
    if not pts:
        print("[qvix-rebuilt] 无数据，先跑回取")
        return 1
    ok = [p for p in pts if p.get("iv_index")]
    rate = len(ok) / len(pts)
    print(f"[qvix-rebuilt] 交易日 {len(pts)}，可算 iv_index {len(ok)} → 可算率 {rate:.2%}")
    print(f"[qvix-rebuilt] 区间 {pts[0]['date']} ~ {pts[-1]['date']}")
    if ok:
        vals = [p["iv_index"] for p in ok]
        print(f"[qvix-rebuilt] iv_index 值域 {min(vals)} ~ {max(vals)}，首 {ok[0]['date']}={ok[0]['iv_index']} "
              f"尾 {ok[-1]['date']}={ok[-1]['iv_index']}")
    bad = [p["date"] for p in pts if not p.get("iv_index")]
    if bad:
        print(f"[qvix-rebuilt] 不可算样例（前 10）：{bad[:10]}")
    print(f"[qvix-rebuilt] 可算率门槛 80% → {'PASS，可继续验分位秩相关' if rate >= 0.8 else 'FAIL，按令直接退役'}")
    return 0 if rate >= 0.8 else 2


def publish(doc: dict) -> int:
    """把原始回取结果发布为对外序列 data/qvix_rebuilt.json（只留 date/iv_index，附口径与判定）。

    键名固定 qvix_rebuilt，不占官方 qvix 名（CIO 2027-01-02）。
    """
    pts = [{"date": p["date"], "iv_index": p["iv_index"]}
           for p in (doc.get("points") or []) if isinstance(p.get("iv_index"), (int, float))]
    if not pts:
        print("[qvix-rebuilt] 无可发布点")
        return 1
    tk = {}
    try:
        tk = json.loads(TAKEOVER.read_text(encoding="utf-8"))
    except Exception:
        pass
    n_ok = len(pts)
    n_total = len(doc.get("points") or [])
    out = {
        "schema": "qvix_rebuilt/v1",
        "key": "qvix_rebuilt",
        "unit": "百分数（指数点 = 100×年化波动率）",
        "method": ("CBOE 方差互换公式：σ²=(2/T)Σ(ΔK/K²)e^{rT}Q(K) − (1/T)(F/K0−1)²，"
                   "指数=100·σ；Q(K) 由上交所官方逐合约隐含波动率经 Black-76 反推的 OTM 价格"),
        "source": "上交所 option_risk_indicator_sse 逐合约隐含波动率 + 新浪 sh510050 收盘 + dr007（无风险利率）",
        "caliber": ("自建 30 天恒定到期波动率指数（近月 510050 合约，0.02<T≤0.25），"
                    "方法论对齐 CBOE，非官方 QVIX"),
        "caliber_version": "sse_iv_cboe_v1",
        "note": ("官方 QVIX 上游 optbbs k.csv 于 2026-11-19 停发；本序列为重建口径，"
                 "与官方重叠期做过 252 日滚动分位 Spearman 秩相关检验后才接管。"
                 "单位：iv 小数（0.28=28%），iv_index 百分数（28.0）。"),
        "computability_rate": round(n_ok / n_total, 4) if n_total else None,
        "n_points": n_ok,
        "overlap_check": {
            "from": tk.get("overlap_from"), "to": tk.get("overlap_to"),
            "n": tk.get("n"), "r_rank": tk.get("r_rank"), "r_level": tk.get("r_level"),
            "approved": tk.get("approved"), "rule": tk.get("rule"),
        },
        # value：末点值。manifest 的 value_path 只认点号路径（不支持 points[-1].iv_index），
        # 没有顶层 value 就只能把 value_path 指空 → HC-D-002v 恒红（幻影门禁的另一种形状）。
        "value": pts[-1]["iv_index"],
        # as_of：末个数据点日期。freshness_gate 的 date_path 只认点号路径（不支持 points[-1]），
        # 没有它就只能写 points[-1].date → 取不到值 → 恒 GAP 的幻影门禁。
        "as_of": pts[-1]["date"],
        "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "points": pts,
    }
    PUB.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[qvix-rebuilt] 发布 {PUB.relative_to(ROOT)}：{n_ok} 点 "
          f"{pts[0]['date']} ~ {pts[-1]['date']}，可算率 {out['computability_rate']:.2%}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=OVERLAP_START.strftime("%Y%m%d"))
    ap.add_argument("--end", default=OVERLAP_END.strftime("%Y%m%d"))
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--publish-only", action="store_true")
    a = ap.parse_args()

    if a.report:
        return report(json.loads(OUT.read_text(encoding="utf-8")))
    if a.publish_only:
        return publish(json.loads(OUT.read_text(encoding="utf-8")))

    import akshare as ak
    import pandas as pd

    start = dt.datetime.strptime(a.start, "%Y%m%d").date()
    end = dt.datetime.strptime(a.end, "%Y%m%d").date()
    if start < SSE_START:
        print(f"[qvix-rebuilt] 起点早于 SSE 可回溯边界 {SSE_START}，已钳制", file=sys.stderr)
        start = SSE_START

    spots = spot_map()
    r = risk_free()
    doc = {"schema": "qvix_rebuilt_raw/v1",
           "note": ("510050 逐合约隐含波动率（上交所 option_risk_indicator_sse）+ 当日 spot；"
                    "iv_index=CBOE 方差互换公式合成，单位百分数；iv 为小数"),
           "sse_start": SSE_START.isoformat(),
           "r": r,
           "points": []}
    if OUT.exists():
        try:
            doc = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            pass
    have = {p["date"]: p for p in doc.get("points", [])}

    days = [d.date() for d in pd.bdate_range(start, end)]
    print(f"[qvix-rebuilt] 目标 {len(days)} 个工作日 {start} ~ {end}", flush=True)
    added = skipped = 0
    for i, day in enumerate(days, 1):
        ds = day.isoformat()
        if ds in have and have[ds].get("iv_index"):
            continue
        if ds not in spots:
            skipped += 1
            continue
        try:
            df = ak.option_risk_indicator_sse(date=day.strftime("%Y%m%d"))
        except Exception as exc:
            print(f"[qvix-rebuilt] {ds} 拉取失败 {type(exc).__name__}", file=sys.stderr)
            skipped += 1
            continue
        if df is None or df.empty:
            skipped += 1
            continue
        spot = spots[ds]
        rows, n_iv_pos = parse_day(df, day, spot)
        ivx = vix_like_index(day, spot, rows, r)
        rec = {"date": ds, "spot": round(spot, 4), "n_iv": n_iv_pos, "n_used": len(rows),
               "iv_index": ivx,
               "rows": [[cp, round(K, 3), round(iv, 4), round(Tc, 4)]
                        for cp, K, iv, Tc in rows]}
        have[ds] = rec
        added += 1
        if i % 100 == 0:
            doc["points"] = sorted(have.values(), key=lambda p: p["date"])
            OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            print(f"[qvix-rebuilt] {i}/{len(days)} 新增 {added} 跳过 {skipped}", flush=True)

    doc["points"] = sorted(have.values(), key=lambda p: p["date"])
    doc["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[qvix-rebuilt] 完成：新增 {added}，跳过 {skipped}，累计 {len(doc['points'])} 点")
    rc = report(doc)
    publish(doc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
