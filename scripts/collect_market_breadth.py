#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
市场宽度采集：涨跌家数比（情绪维度第 3 个子项，D-048 恢复路径）

背景（CIO 2026-12-03 裁决）
--------------------------
情绪维度可用子项只剩 fund_3y_annual（3 年基金收益，本质是收益指标不是情绪指标）
和 turnover_rate（换手率）→ 2/5 低于出分下限，判灰灯。恢复路径要求补 1 个日频情绪子项，
M 重算为 4（fear_greed 待恢复占 1 位 + fund_3y + turnover + 新增 1），可用 3/4 即可出分。
首选涨跌家数比：交易所日频、最贴情绪定义（普涨=贪婪、普跌=恐惧）。

数据源
------
AKShare `stock_market_activity_legu()`（乐咕乐股·市场活跃度）：
  上涨 / 下跌 / 平盘 / 涨停 / 跌停 / 活跃度 / 统计日期。东财 spot 接口全量拉 5000 行太重，不用。

口径（写死，避免以后漂移）
--------------------------
ratio      = 上涨家数 / 下跌家数（下跌为 0 时记 None，不写 inf）
up_share   = 上涨 / (上涨 + 下跌)          # 0~1，剔除平盘与停牌，避免停牌日稀释
score      = round(up_share * 100, 1)      # 0~100，越高越贪婪
阈值       底部 <35 / 顶部 >65（与其它情绪子项方向一致：score 高=贪婪）

产物
----
data/market_breadth.json
  { "updated_at", "source", "latest": {date, up, down, flat, ratio, up_share, score},
    "history": [ {date, up, down, flat, ratio, up_share, score}, ... ] }
history 按日期去重、升序；每日只留当日最终值（14:00 后取到的为准，重复跑覆盖同日）。

用法
----
python3 scripts/collect_market_breadth.py            # 采集并写盘（非交易时段沿用最近交易日）
python3 scripts/collect_market_breadth.py --offline  # 不联网，只体检现有文件
python3 scripts/collect_market_breadth.py --selftest # 口径自测（5 例）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "market_breadth.json")
CST = timezone(timedelta(hours=8))

BOTTOM = 35.0
TOP = 65.0


def score_of(up: int, down: int) -> tuple[float | None, float | None]:
    """返回 (ratio, score)。口径见文件头，写死在这里，采集与自测共用同一实现。"""
    if down is None or up is None:
        return None, None
    ratio = round(up / down, 4) if down > 0 else None
    base = up + down
    if base <= 0:
        return ratio, None
    up_share = up / base
    return ratio, round(up_share * 100, 1)


def fetch() -> dict:
    import akshare as ak

    df = ak.stock_market_activity_legu()
    kv = {str(r["item"]).strip(): r["value"] for _, r in df.iterrows()}
    up = int(float(kv["上涨"]))
    down = int(float(kv["下跌"]))
    flat = int(float(kv.get("平盘", 0) or 0))
    stamp = str(kv.get("统计日期") or "")
    date = stamp[:10] if len(stamp) >= 10 else datetime.now(CST).strftime("%Y-%m-%d")
    ratio, score = score_of(up, down)
    return {"date": date, "up": up, "down": down, "flat": flat,
            "ratio": ratio, "up_share": round(up / (up + down), 4) if up + down else None,
            "score": score, "raw_time": stamp}


def merge(doc: dict, point: dict) -> dict:
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    hist = [h for h in hist if h.get("date") != point["date"]]
    hist.append({k: point.get(k) for k in ("date", "up", "down", "flat", "ratio", "up_share", "score")})
    hist.sort(key=lambda x: str(x.get("date")))
    doc["history"] = hist
    doc["latest"] = {k: point.get(k) for k in ("date", "up", "down", "flat", "ratio", "up_share", "score")}
    doc["updated_at"] = datetime.now(CST).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    doc["source"] = "AKShare stock_market_activity_legu（乐咕乐股·市场活跃度，交易所日频）"
    doc["caliber"] = {"ratio": "上涨家数/下跌家数", "score": "上涨/(上涨+下跌)×100",
                      "excluded": "平盘、停牌不计入分母", "bottom": f"<{BOTTOM}", "top": f">{TOP}"}
    return doc


def load() -> dict:
    if not os.path.exists(OUT):
        return {"history": []}
    return json.load(open(OUT, encoding="utf-8"))


def selftest() -> int:
    cases = [
        ("普涨 3000/1000", 3000, 1000, 3.0, 75.0),
        ("均衡 1500/1500", 1500, 1500, 1.0, 50.0),
        ("普跌 1000/3000", 1000, 3000, 0.3333, 25.0),
        ("极端 4000/100", 4000, 100, 40.0, 97.6),
        ("下跌为 0", 3000, 0, None, 100.0),
    ]
    ok = 0
    for name, up, down, want_r, want_s in cases:
        r, s = score_of(up, down)
        good = (r == want_r) and (s == want_s)
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {name}: ratio={r} score={s} 期望 {want_r}/{want_s}")
    # 合并去重：同日重复采集只留一条，历史升序
    doc = merge({"history": [{"date": "2026-12-01", "score": 40}]},
                {"date": "2026-12-01", "up": 2000, "down": 2000, "flat": 0, "ratio": 1.0,
                 "up_share": 0.5, "score": 50})
    dup_ok = len(doc["history"]) == 1 and doc["history"][0]["score"] == 50
    ok += dup_ok
    print(f"  [{'OK' if dup_ok else 'NG'}] 同日去重覆盖：{doc['history']}")
    print(f"selftest: {ok}/{len(cases) + 1}")
    return 0 if ok == len(cases) + 1 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="市场宽度：涨跌家数比（情绪维度子项）")
    ap.add_argument("--offline", action="store_true", help="不联网，只体检现有文件")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    doc = load()
    if args.offline:
        latest = doc.get("latest") or {}
        print(f"[offline] latest={latest.get('date')} ratio={latest.get('ratio')} "
              f"score={latest.get('score')} 历史 {len(doc.get('history') or [])} 点")
        return 0 if latest.get("score") is not None else 1

    try:
        point = fetch()
    except Exception as exc:
        print(f"[FAIL] 采集失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    doc = merge(doc, point)
    json.dump(doc, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[ok] {point['date']} 上涨 {point['up']} / 下跌 {point['down']} "
          f"→ ratio={point['ratio']} score={point['score']}；历史 {len(doc['history'])} 点")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
