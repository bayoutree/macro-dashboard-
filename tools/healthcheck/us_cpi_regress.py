#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""us_cpi 链 12 个月回归（队列第 13 项）

目的：证明「卡片值 / history / 上游」三者同源，且过去 12 个月逐点可复算。
上游：FRED CPIAUCSL（fredgraph.csv，官方直连；不走第三方封装）
复算：yoy_t = (cpi_t / cpi_{t-12} − 1) × 100
比对：data/us_macro.json 的 lagging.cpi_yoy（value/date + history 末 12 点）
容差：|差| <= 0.05 个百分点（月度序列本身保留 4 位小数，正常应 < 0.001）

产物：月度巡检/2026-12/us_cpi_12月回归_<日期>.md/.json
退出码：0 全部在容差内；1 有超差；2 执行异常
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TOL_PP = 0.05
URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL&cosd=2015-01-01"


CACHE = ROOT / "data" / "raw" / "cpiaucsl.csv"


def fetch_cpi():
    """取 CPIAUCSL：先试 FRED 直连（2 次，30s 超时），失败则用本地缓存并显式标注来源

    返回 (cpi_dict, mode, note)：mode ∈ {"fred","cache"}。缓存只是避免网络抖动阻塞回归，
    报告里必须写明本轮用的是哪一个，不能把缓存当实时上游。
    """
    last = None
    for i in range(2):
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": "songzi-regress/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode("utf-8", "ignore")
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(raw, encoding="utf-8")
            cpi = _parse(raw)
            if cpi:
                return cpi, "fred", f"FRED 直连，{len(cpi)} 条"
        except Exception as exc:
            last = exc
            time.sleep(3)
    if CACHE.exists():
        raw = CACHE.read_text(encoding="utf-8")
        cpi = _parse(raw)
        stamp = dt.datetime.fromtimestamp(CACHE.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        return cpi, "cache", f"FRED 不可达（{type(last).__name__}），用本地缓存 {stamp}，{len(cpi)} 条"
    raise RuntimeError(f"FRED 取数失败且无缓存：{type(last).__name__}: {last}")


def _parse(raw: str) -> dict:
    out = {}
    for row in csv.DictReader(io.StringIO(raw)):
        d = row.get("observation_date") or row.get("DATE")
        v = row.get("CPIAUCSL")
        if not d or v in (None, "", "."):
            continue
        out[d] = float(v)
    return dict(sorted(out.items()))


def yoy_series(cpi: dict, missing: list | None = None) -> dict:
    """日历月对齐的同比：t 与 t-12（按 YYYY-MM 配对），任一端缺值则该月不可算

    ⚠️ 不能用索引位移：上游存在整月缺值（如 CPIAUCSL 2025-10 为空），
    索引 shift(12) 会悄悄变成「13 个月前」，把 3.7173 错算成 4.0233。
    """
    have = {k[:7]: v for k, v in cpi.items() if v is not None}
    out = {}
    for ym, cur in have.items():
        y, m = int(ym[:4]), int(ym[5:7])
        prev_ym = f"{y-1:04d}-{m:02d}"
        prev = have.get(prev_ym)
        if prev is None:
            if missing is not None:
                missing.append(ym)
            continue
        out[f"{ym}-01"] = round((cur / prev - 1) * 100, 4)
    return dict(sorted(out.items()))


def _selftest() -> int:
    """同比自检：日历月对齐（缺月必须跳过，不许索引位移成 13 个月）。"""
    ok = total = 0
    raw = ("observation_date,CPIAUCSL\n"
           "2025-09-01,300.0\n"
           "2025-10-01,.\n"        # 上游停发（政府停摆期）→ 必须跳过
           "2025-11-01,302.0\n"
           "2026-09-01,311.1519\n"
           "2026-10-01,313.0\n"
           "2026-11-01,313.5\n")
    cpi = _parse(raw)
    total += 1
    if len(cpi) == 5 and "2025-10-01" not in cpi:
        ok += 1; print("  [OK] 缺值行被跳过（5 个有效点）")
    else:
        print(f"  [NG] 缺值行处理：{len(cpi)} 点")

    miss = []
    yoy = yoy_series(cpi, miss)
    total += 1
    if "2026-10-01" not in yoy and "2026-10" in miss:
        ok += 1; print("  [OK] 2025-10 缺值 → 2026-10 同比不可算（进 missing）")
    else:
        print(f"  [NG] 2026-10 应不可算，实际 yoy={yoy.get('2026-10-01')}")

    total += 1
    want = round((311.1519 / 300.0 - 1) * 100, 4)
    if abs(yoy.get("2026-09-01", 0) - want) < 1e-9:
        ok += 1; print(f"  [OK] 2026-09 同比按 t-12 配对 = {want}")
    else:
        print(f"  [NG] 2026-09 同比 {yoy.get('2026-09-01')}（期望 {want}）")

    # 造 25 个月、中间缺 2025-10 的序列：索引 shift(12) 会错位成 13 个月
    keys = []
    y, m = 2024, 7
    while (y, m) <= (2026, 11):
        if (y, m) != (2025, 10):
            keys.append(f"{y:04d}-{m:02d}-01")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    long_cpi = {k: 300.0 + i for i, k in enumerate(keys)}
    good_yoy = yoy_series(long_cpi)
    vals = list(long_cpi.values())
    bad = round((vals[keys.index("2026-09-01")] / vals[keys.index("2026-09-01") - 12] - 1) * 100, 4)
    total += 1
    if abs(good_yoy["2026-09-01"] - bad) > 1e-6:
        ok += 1
        print(f"  [OK] 索引位移会算成 {bad}，日历对齐 {good_yoy['2026-09-01']} → 证明不能用 shift(12)")
    else:
        print(f"  [NG] 两种算法结果相同（{bad}），夹具没造出缺月错位")
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="us_cpi 12 个月回归")
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--out-dir", default=str(Path("/Coze/Drive/看板维护/月度巡检/2026-12")))
    args = ap.parse_args()

    cpi, mode, note = fetch_cpi()
    if len(cpi) < 24:
        print(f"[FAIL] 上游序列过短：{len(cpi)}")
        return 2
    missing = []
    calc = yoy_series(cpi, missing)

    # 卡片侧：us_macro.json（看板卡值）
    us = json.loads((ROOT / "data" / "us_macro.json").read_text(encoding="utf-8"))
    node = us.get("lagging", {}).get("cpi_yoy", {})
    # 链条侧：indicators.json（manifest us_cpi 指向的真源节点）
    ind_node = {}
    try:
        ind = json.loads((ROOT / "macro-econ-dashboard" / "data" / "indicators.json").read_text(encoding="utf-8"))
        ind_node = ind["us"]["validation"]["lagging"]["cpi"]
    except Exception:
        pass
    # history 日期可能是 "2026-09" 或 "2026-09-01"，统一按 YYYY-MM 对齐
    hist_src = ind_node.get("history") or node.get("history") or []
    hist = {str(h["date"])[:7]: h.get("value") for h in hist_src
            if isinstance(h.get("value"), (int, float))}

    keys = sorted(calc)[-args.months:]
    rows = []
    for k in keys:
        ours = hist.get(k[:7])
        diff = None if ours is None else round(ours - calc[k], 4)
        rows.append({"month": k[:7], "fred_yoy": calc[k], "ours": ours, "diff_pp": diff,
                     "status": "MISSING" if ours is None else ("OK" if abs(diff) <= TOL_PP else "OUT")})

    card = {"value": node.get("value"), "date": str(node.get("date"))[:10]}
    chain = {"value": ind_node.get("value"), "date": str(ind_node.get("date"))[:10],
             "history_len": len(ind_node.get("history") or [])}
    latest_month = keys[-1]
    card_diff = None if not isinstance(card["value"], (int, float)) else round(card["value"] - calc[latest_month], 4)
    chain_diff = None if not isinstance(chain["value"], (int, float)) else round(chain["value"] - calc[latest_month], 4)

    # 幻影值体检：错位算法产物（4.0233 / 4.0806）是否残留；3.7173 是正确值，不再视为幻影
    phantom = []
    for p in sorted((ROOT / "data").glob("*.json")):
        try:
            _t = p.read_text(encoding="utf-8")
            if "4.0806" in _t or "4.0233" in _t:
                phantom.append(str(p.relative_to(ROOT)))
        except Exception:
            pass

    bad = [r for r in rows if r["status"] != "OK"]
    diffs_ok = all(d is None or abs(d) <= TOL_PP for d in (card_diff, chain_diff))
    verdict = "PASS" if not bad and diffs_ok and not phantom else "FAIL"

    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / f"us_cpi_12月回归_{dt.date.today():%Y%m%d}.md"
    lines = [f"# us_cpi 链 12 个月回归（{ts}）", "",
             f"- 上游：FRED `CPIAUCSL`（{note}，末点 {list(cpi)[-1]}）",
             f"- 复算口径：`yoy = (CPI_t / CPI_(t-12) − 1) × 100`",
             f"- 比对对象：`data/us_macro.json → lagging.cpi_yoy`（value/date + history）",
             f"- 容差：|差| ≤ {TOL_PP} 个百分点",
             f"- 判定：**{verdict}**", "",
             "## 逐月比对（最近 12 个月）", "",
             "| 月份 | FRED 复算 yoy | 看板 history | 差(pp) | 状态 |", "|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['month']} | {r['fred_yoy']} | {r['ours'] if r['ours'] is not None else '缺失'} | "
                     f"{r['diff_pp'] if r['diff_pp'] is not None else '-'} | {r['status']} |")
    lines += ["", "## 卡值一致性", "",
              f"- 卡片 value={card['value']} / date={card['date']}",
              f"- FRED 复算 {latest_month} = {calc[latest_month]}",
              f"- 差 = {card_diff} pp（容差 {TOL_PP}）",
              f"- 链条 value={chain['value']} / date={chain['date']}（history {chain['history_len']} 点），"
              f"与 FRED {latest_month} 差 = {chain_diff} pp", "",
              "## 幻影值体检（错位算法产物 4.0233 / 4.0806）", "",
              "- 注：3.7173 = 2026-09 真实日历同比（336.298/324.245），非幻影；"
              "4.0233/4.0806 才是「索引位移 12 落到 2025-08」的错位结果。", "",
              f"- 命中文件：{phantom if phantom else '无（已清零）'}", "",
              "## 结论", ""]
    if verdict == "PASS":
        lines.append("卡片值、history 末 12 点、FRED 官方复算三者一致，12 个月内逐点可复算，无旧卡值残留。")
    else:
        lines.append("存在超差/缺失/残留，需修链后再合并（见上表 OUT/MISSING 行）。")
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / f"us_cpi_12月回归_{dt.date.today():%Y%m%d}.json").write_text(
        json.dumps({"generated_at": ts, "verdict": verdict, "tolerance_pp": TOL_PP,
                    "upstream": {"series": "CPIAUCSL", "mode": mode, "note": note,
                                 "observations": len(cpi), "last": list(cpi)[-1]},
                    "rows": rows, "card": {**card, "fred_yoy": calc[latest_month],
                                           "diff_pp": card_diff},
                    "phantom_shift_values": phantom,
                    "upstream_missing_months": sorted(missing)}, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[{verdict}] 12 个月逐点：OK {len(rows)-len(bad)} / 异常 {len(bad)}；"
          f"卡值差 {card_diff} pp；错位幻影残留 {len(phantom)}")
    for r in bad:
        print(f"  ✗ {r['month']}：ours={r['ours']} fred={r['fred_yoy']} diff={r['diff_pp']} {r['status']}")
    print(f"报告：{md}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[us-cpi-regress] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
