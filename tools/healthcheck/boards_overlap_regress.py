#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主备源重叠窗口值级回归（队列第 11 项）

背景：行业集中度主源=申万一级 31 行业（同口径续接历史），备源=同花顺 90 行业。
两者分类粗细不同，HHI 不可直接相等，必须证明「换算系数稳定」才允许备源接管，否则只能灰灯。

做法：
  1. 同一天同时抓主源与备源，各自算 HHI×10000（不加值域守卫）
  2. 记 ratio = sw / ths，逐日累积到 data/boards_overlap.json
  3. 统计 n / k=mean(ratio) / sd / CV=sd/k / 极差
  4. 判定：n>=5 且 CV<=10% → 可换算（collect_microstructure 用 k 换算）
           n>=5 且 CV>10%  → 不可换算（备源只做「有值但灰灯」）
           n<5             → 样本不足，暂不可换算

退出码：0 可换算；1 不可换算/样本不足（不阻断主流程，仅备源不可自动接管）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = ROOT / "data" / "boards_overlap.json"
sys.path.insert(0, str(ROOT / "scripts"))


def verdict_of(ratios: list) -> dict:
    """由重叠样本给出换算判定（纯函数，供主流程与自测共用）"""
    n = len(ratios)
    out = {"n": n}
    if not n:
        out["verdict"] = "无重叠样本"
        return out
    k = statistics.mean(ratios)
    sd = statistics.pstdev(ratios) if n > 1 else 0.0
    cv = (sd / k) if k else None
    out.update({"k": round(k, 4), "sd": round(sd, 4),
                "cv": round(cv, 4) if cv is not None else None,
                "min": min(ratios), "max": max(ratios)})
    if n < 5:
        out["verdict"] = "样本不足（n<5），备源暂不可自动换算"
    elif cv is not None and cv <= 0.10:
        out["verdict"] = f"可换算（CV={cv:.1%}<=10%，k={k:.4f}）"
    else:
        out["verdict"] = f"不可换算（CV={cv:.1%}>10%），备源只灰灯"
    return out


def convert(raw_ths_hhi: float, k: float) -> float:
    """备源 HHI → 主源口径（collect_microstructure 的换算口径，必须与此一致）"""
    return round(raw_ths_hhi * k, 1)


def selftest() -> int:
    cases = [
        ("稳定样本→可换算", [2.80, 2.86, 2.87, 2.88, 2.92], "可换算"),
        ("波动样本→不可换算", [2.0, 3.4, 2.2, 3.8, 2.5], "不可换算"),
        ("样本不足", [2.867], "样本不足"),
    ]
    bad = 0
    for name, ratios, expect in cases:
        v = verdict_of(ratios)
        ok = str(v["verdict"]).startswith(expect)
        print(f"  {'✓' if ok else '✗'} {name}: n={v['n']} k={v.get('k')} CV={v.get('cv')} → {v['verdict']}")
        bad += 0 if ok else 1
    # 采集侧备源分支：k 稳定时换算、不稳定时灰灯（直接测 resolve_hhi，不联网）
    import collect_microstructure as CM
    boards = [{"name": f"b{i}", "amount": 100 + i} for i in range(90)]
    orig = CM._load_overlap_coef
    try:
        CM._load_overlap_coef = lambda: (2.867, 0.03, 5)
        got = CM.resolve_hhi(boards, "ths_90", False)
        raw = CM.calc_industry_concentration(boards, guard=False)[0]
        ok = got[0] is not None and abs(got[0] - round(raw * 2.867, 1)) <= 0.2
        print(f"  {'✓' if ok else '✗'} 备源换算分支（k 稳定）：raw={raw} → {got[0]}")
        bad += 0 if ok else 1
        CM._load_overlap_coef = lambda: (2.867, 0.35, 5)
        got2 = CM.resolve_hhi(boards, "ths_90", False)
        ok2 = got2[0] is None
        print(f"  {'✓' if ok2 else '✗'} 备源灰灯分支（CV 超限）：value={got2[0]}")
        bad += 0 if ok2 else 1
    finally:
        CM._load_overlap_coef = orig
    conv = convert(377.5, 2.867)
    ok = abs(conv - 1082.3) <= 1.0
    print(f"  {'✓' if ok else '✗'} 换算口径：377.5 × 2.867 = {conv}（实测主源 1082.3）")
    bad += 0 if ok else 1
    print(f"[{'PASS' if not bad else 'FAIL'}] 自测 {len(cases)+3} 项，失败 {bad}")
    return 0 if not bad else 1


def hhi(boards) -> float:
    total = sum(b["amount"] for b in boards)
    h = sum((b["amount"] / total * 100 / 100) ** 2 for b in boards)
    return round(h * 10000, 1)


def main() -> int:
    ap = argparse.ArgumentParser(description="行业板块主备源重叠窗口回归")
    ap.add_argument("--dry-run", action="store_true", help="只算不写")
    ap.add_argument("--selftest", action="store_true", help="判定逻辑 + 换算口径自测（不联网）")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    import collect_microstructure as CM

    rec = {"date": dt.date.today().isoformat()}
    try:
        sw_boards, _, _ = CM.fetch_industry_boards_sw()
        rec["sw"] = hhi(sw_boards)
        rec["sw_boards"] = len(sw_boards)
    except Exception as exc:
        print(f"[FAIL] 主源不可用：{type(exc).__name__}: {exc}")
        return 1
    try:
        ths_boards, _, _ = CM.fetch_industry_boards_ths()
        rec["ths"] = hhi(ths_boards)
        rec["ths_boards"] = len(ths_boards)
    except Exception as exc:
        print(f"[FAIL] 备源不可用：{type(exc).__name__}: {exc}")
        return 1

    rec["ratio"] = round(rec["sw"] / rec["ths"], 4)

    doc = {"schema": "boards_overlap/v1", "note": "行业集中度主备源同日重叠回归；k=sw/ths",
           "points": [], "stats": {}}
    if OUT.exists():
        try:
            doc = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            pass
    pts = [p for p in doc.get("points", []) if p.get("date") != rec["date"]]
    pts.append(rec)
    pts.sort(key=lambda p: p["date"])
    doc["points"] = pts

    ratios = [p["ratio"] for p in pts if p.get("ratio")]
    stats = verdict_of(ratios)
    doc["stats"] = stats
    doc["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print(f"今日：sw={rec['sw']}（{rec['sw_boards']} 行业） ths={rec['ths']}（{rec['ths_boards']} 行业） "
          f"ratio={rec['ratio']}")
    print(f"重叠窗口：n={stats['n']} k={stats.get('k')} CV={stats.get('cv')} "
          f"min={stats.get('min')} max={stats.get('max')}")
    print(f"判定：{stats.get('verdict')}")
    if not args.dry_run:
        OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {OUT.relative_to(ROOT)}")
    return 0 if str(stats.get("verdict", "")).startswith("可换算") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[boards-regress] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
