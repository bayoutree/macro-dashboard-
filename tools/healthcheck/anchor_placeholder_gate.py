#!/usr/bin/env python3
"""anchor_placeholder_gate.py - 年度锚点占位点门禁（按频率判，不按日期形态判）

为什么需要它（D-052 附五）：
  2020–2024 的「1 月 1 日」在 layer_3 五条序列里各有一批点，值是手写近似。
  jump_gate 只抓「跳变」，TIPS/30Y 因为错值碰巧贴近真值而不报警——**没报警不等于没错**。
  这个门禁不看跳变，只看「这个日期在这条序列的频率下可能不可能有观测」。

判据（CIO 2026-12-03 定）：
  · 日频序列出现 01-01 = 异常（美股元旦休市，不可能有观测）
  · 月频/年频序列日期为 X-01-01 = 正常锚点（值对不对另说，不在本门禁判）
  · 24/7 市场（±10 日几乎无缺口，如加密资产）= 正常
  「按频率判」落地成：看该点**邻近 ±10 日历日**的取点密度，而不是看整条序列的平均频率
  ——因为同一条序列可能前半段月频、后半段日频（30Y 就是 2025 下半年转日频）。

台账 data/rejected_points.json 是唯一真值：
  applied → 点必须已经不在；还在 = 执行器没跑（FAIL）
  pending → 只 WARN，但 expires_at 到期后转 FAIL（不给自己留免死金牌）
  exempt  → 结构性合法，放行并计数

用法：
  python tools/healthcheck/anchor_placeholder_gate.py
  python tools/healthcheck/anchor_placeholder_gate.py --selftest
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LEDGER = os.path.join(DATA, "rejected_points.json")
VAL_KEYS = ("value", "close", "score", "ratio")
COUNTRY_SEGS = {"us", "cn", "eu", "jp", "uk", "de", "global", "world", "all", "em"}
WINDOW = 10          # ±日历日
MIN_NEIGHBORS = 5    # 邻近点少于此数 → 视为月频/年频口径，不判
ALMOST_FULL = 16     # 20 天里出现 >=16 天 → 24/7 连续序列


def _d(s):
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except Exception:
        return None


def walk_histories(obj, prefix=""):
    """独立遍历器：产出 (dotted_path, history_list)。数组段用 name/id/key。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk_histories(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        if obj and all(isinstance(e, dict) and "date" in e for e in obj):
            yield prefix, obj
        else:
            for i, e in enumerate(obj):
                if isinstance(e, dict):
                    yield from walk_histories(e, f"{prefix}.{e.get('name') or e.get('id') or e.get('key') or i}")


def series_key(path):
    segs = path.split(".")
    if not segs:
        return ""
    if segs[-1] == "history" and len(segs) >= 2:
        if len(segs) >= 3 and segs[-2] in COUNTRY_SEGS:
            return segs[-3]
        return segs[-2]
    return segs[-1]


def classify(hist, date_str):
    """返回 (caliber, neighbors)：caliber ∈ daily / sparse / 247。"""
    D = _d(date_str)
    if D is None:
        return "sparse", 0
    days = set()
    for p in hist:
        dd = _d(p.get("date"))
        if dd and dd != D and abs((dd - D).days) <= WINDOW:
            days.add(dd)
    n = len(days)
    if n < MIN_NEIGHBORS:
        return "sparse", n
    # 20 个日历日里出现天数接近满额 → 24/7 连续市场
    if len(days) >= ALMOST_FULL:
        return "247", n
    return "daily", n


def load_ledger():
    try:
        with open(LEDGER, encoding="utf-8") as f:
            led = json.load(f)
    except Exception:
        return []
    return led.get("entries", [])


def _match(entries, key, date_str, rel=None):
    """台账匹配。条目可带 file 做**文件级限定**：不同文件的日期数组可能同名
    （fx_rates_sina 的 daily、其它文件的 daily），只按 series_key 匹配会张冠李戴 ——
    「台账写了、其实匹配到另一个文件」与「没登记」同样危险。"""
    for e in entries:
        if e.get("date") != date_str:
            continue
        if e.get("file") and rel and e["file"] != rel:
            continue
        keys = e.get("keys") or [e.get("series")]
        if key in keys:
            return e
    return None


def scan():
    entries = load_ledger()
    today = dt.date.today()
    violations, warns, exempt_hits = [], [], []
    expected = checked = 0
    files = sorted(glob.glob(os.path.join(DATA, "*.json")))
    arrays = 0
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception:
            continue
        rel = os.path.relpath(f, ROOT)
        for path, hist in walk_histories(doc):
            arrays += 1
            key = series_key(path)
            for p in hist:
                ds = str(p.get("date", ""))
                if len(ds) < 10 or ds[5:10] != "01-01":
                    continue
                expected += 1
                cal, n = classify(hist, ds)
                if cal != "daily":
                    checked += 1
                    continue
                checked += 1
                ent = _match(entries, key, ds, rel)
                loc = f"{rel} :: {path} @ {ds} = {p.get('value')}"
                if ent is None:
                    violations.append(f"未登记占位点 {loc}（邻近 {n} 点/±{WINDOW}日 → 日频口径，元旦不可能有观测）")
                elif ent.get("status") == "applied":
                    violations.append(f"台账标 applied 但点还在 {loc} → 执行器未生效（跑 scripts/apply_point_ledger.py --apply）")
                elif ent.get("status") == "exempt":
                    exempt_hits.append(loc)
                elif ent.get("status") == "pending":
                    exp = ent.get("expires_at")
                    if exp and _d(exp) and _d(exp) < today:
                        violations.append(f"pending 已过期（{exp}）未裁 {loc} → 到期转阻断")
                    else:
                        warns.append(f"待裁占位点 {loc}（expires {exp}）")
                else:
                    violations.append(f"台账状态非法（{ent.get('status')}）{loc}")

    print(f"[anchor-gate] 扫描 {len(files)} 文件 / {arrays} 个日期数组")
    print(f"[anchor-gate] G24 自证：01-01 点 checked={checked} / expected={expected}"
          f"{'（一致）' if checked == expected else '（不一致！）'}")
    print(f"[anchor-gate] 日频区间命中：待裁 {len(warns)} · 结构性豁免 {len(exempt_hits)} · 违规 {len(violations)}")
    for w in warns:
        print("  · WARN " + w)
    for e in exempt_hits:
        print("  · EXEMPT " + e)
    for v in violations:
        print("  ✗ " + v)
    ok = not violations and checked == expected
    print(f"[anchor-gate] {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


# ----------------------------------------------------------------------------
# selftest
# ----------------------------------------------------------------------------
def _mk(days_values):
    return [{"date": d, "value": v} for d, v in days_values]


def _daily(year, month=6):
    """造一条日频序列（跳过周末），围绕某月 1 日。"""
    out = []
    d = dt.date(year, month, 1) - dt.timedelta(days=10)
    while d <= dt.date(year, month, 1) + dt.timedelta(days=10):
        if d.weekday() < 5:
            out.append((d.isoformat(), 1.0))
        d += dt.timedelta(days=1)
    return out


def selftest():
    cases = []
    # 1) 日频 + 元旦点 → daily
    h = _mk(_daily(2022, month=1))
    h.append({"date": "2022-01-01", "value": 9.9})
    h.sort(key=lambda x: x["date"])
    cases.append(("日频序列元旦点判 daily", classify(h, "2022-01-01")[0] == "daily"))
    # 2) 月频（每年 12 点）→ sparse
    mh = _mk([(f"{y}-{m:02d}-01", 1.0) for y in (2021, 2022, 2023) for m in range(1, 13)])
    cases.append(("月频序列 X-01-01 判 sparse", classify(mh, "2022-01-01")[0] == "sparse"))
    # 3) 24/7（连续日历日无缺口）→ 247
    ch = _mk([((dt.date(2022, 1, 1) + dt.timedelta(days=k)).isoformat(), 1.0) for k in range(-10, 11) if k != 0])
    cases.append(("24/7 连续序列判 247", classify(ch, "2022-01-01")[0] == "247"))
    # 4) 混合序列：前半月频后半日频，只判日频那一侧
    mix = _mk([(f"{y}-{m:02d}-01", 1.0) for y in (2020, 2021) for m in range(1, 13)])
    mix += _mk([(d, 1.0) for d, _ in _daily(2026, month=1)])
    mix.append({"date": "2026-01-01", "value": 2.25})
    mix.sort(key=lambda x: x["date"])
    cases.append(("混合序列只判日频侧", classify(mix, "2026-01-01")[0] == "daily"
                  and classify(mix, "2021-01-01")[0] == "sparse"))
    # 5) 台账匹配（keys 命中 + 日期命中）
    ents = [{"series": "X", "keys": ["term_premium"], "date": "2020-01-01", "status": "applied"}]
    cases.append(("台账按 keys+date 命中", _match(ents, "term_premium", "2020-01-01") is not None
                  and _match(ents, "term_premium", "2021-01-01") is None))
    # 6) series_key 对分国别副本归一
    cases.append(("分国别副本归到同一序列",
                  series_key("cycle_layers.constraint_rate_regime.forward_looking.indicators.term_premium.us.history") == "term_premium"
                  and series_key("cross_analysis.high_rate_tracker.indicators.ACM期限溢价.history") == "ACM期限溢价"))

    ok = 0
    for name, passed in cases:
        print(f"  {'✓' if passed else '✗'} {name}")
        ok += 1 if passed else 0
    print(f"[anchor-gate --selftest] {ok}/{len(cases)}")
    return 0 if ok == len(cases) else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    return selftest() if args.selftest else scan()


if __name__ == "__main__":
    sys.exit(main())
