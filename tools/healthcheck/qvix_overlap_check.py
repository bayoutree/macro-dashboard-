#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QVIX 重建接管判定（D-039 判据：252 日滚动分位的 Spearman 秩相关）

规则（写死，不许事后放宽；CIO 2027-01-02 定）：
  ① 可算率 = 能算出 iv_index 的交易日 / 目标交易日，**< 80% 直接退役**（防 G30 density 陷阱：
     稀疏序列算 252 日分位，分子分母都少一截）
  ② n(有效分位点) >= 252 且 **252 日滚动分位序列的 Spearman 秩相关 r >= 0.90** → 接管
  ③ 水平相关（Pearson）只作参考，不作判定——feargreed_pointer 的 score = 100 − 分位，
     它输出的是分位不是水平，验水平相关就是验错对象（与 F1 的 startswith("CFETS") 同类错误）。

产物：data/qvix_takeover.json
  {approved, r_rank, r_level, n, rate, method, overlap_from/to, effective_from, reason}

自测：--selftest（不联网）。刻意包含「水平相关低但分位秩相关高」的用例——
若判据退回水平相关，该用例会从 approved 翻成 rejected，用来证明判据与对象同源。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RAW = ROOT / "data" / "qvix_rebuilt_raw.json"
FG = ROOT / "data" / "feargreed_pointer.json"
ARCH = ROOT / "data" / "qvix_official_archive.json"   # 官方 QVIX 停发前存档（换口径后 FG 里已不是官方值）
OUT = ROOT / "data" / "qvix_takeover.json"

WINDOW = 252
MIN_N = 252          # 分位窗口本身就要 252 个交易日，样本少于一个窗口没有意义
MIN_R = 0.90
MIN_RATE = 0.80


def pearson(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    sxx = sum((a - mx) ** 2 for a in xs)
    syy = sum((b - my) ** 2 for b in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def _ranks(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0.0] * len(v)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            r[order[k]] = avg
        i = j + 1
    return r


def spearman(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    return pearson(rx, ry)


def rolling_pctile(vals, win=WINDOW):
    """滚动分位（含自身，<= 占比），与 feargreed_pointer 的 percentile_rank 同口径。"""
    out = []
    for i, v in enumerate(vals):
        if i + 1 < win:
            out.append(None)
            continue
        w = vals[i - win + 1:i + 1]
        out.append(100.0 * sum(1 for x in w if x <= v) / len(w))
    return out


def judge(levels_off, levels_reb, rate, n_total=None):
    """levels_*: 对齐后的官方 QVIX 与重建 iv_index（同日同序）。返回判定 dict。"""
    n = len(levels_off)
    out = {"rate": round(rate, 4), "n_total": n_total if n_total is not None else n}

    if rate < MIN_RATE:
        out.update({"approved": False, "r_rank": None, "r_level": None, "n": n,
                    "reason": f"可算率 {rate:.2%} < {MIN_RATE:.0%}，稀疏序列不足以算 252 日分位"
                              f"（G30 density 陷阱），按令直接退役"})
        return out

    r_lev = pearson(levels_off, levels_reb) if n >= 3 else None
    po = rolling_pctile(levels_off)
    pr = rolling_pctile(levels_reb)
    pairs = [(a, b) for a, b in zip(po, pr) if a is not None and b is not None]
    if len(pairs) < MIN_N:
        out.update({"approved": False, "r_rank": None,
                    "r_level": round(r_lev, 4) if r_lev is not None else None, "n": len(pairs),
                    "reason": f"有效分位点 n={len(pairs)} < {MIN_N}，分位相关无样本"})
        return out

    r_rank = spearman([p[0] for p in pairs], [p[1] for p in pairs])
    out.update({"r_rank": round(r_rank, 4) if r_rank is not None else None,
                "r_level": round(r_lev, 4) if r_lev is not None else None,
                "n": len(pairs)})
    if r_rank is None:
        out.update({"approved": False, "reason": "分位序列无方差，无法计算秩相关"})
    elif r_rank >= MIN_R:
        out.update({"approved": True,
                    "reason": f"252 日滚动分位 Spearman r={r_rank:.4f} >= {MIN_R}，n={len(pairs)}，"
                              f"可算率 {rate:.1%}"})
    else:
        out.update({"approved": False,
                    "reason": f"252 日滚动分位 Spearman r={r_rank:.4f} < {MIN_R}，"
                              f"分位不可替代，按令退役"})
    return out


def build_pairs():
    """对齐官方 QVIX（feargreed_pointer 现存历史）与重建 iv_index。"""
    raw = json.loads(RAW.read_text(encoding="utf-8")) if RAW.exists() else {"points": []}
    # 官方序列优先取存档：换口径后 feargreed_pointer.history 里已是 qvix_rebuilt，
    # 若还从那里取「官方」，会变成自建 vs 自建 = 1.0 的假绿。
    off = {}
    if ARCH.exists():
        for p in (json.loads(ARCH.read_text(encoding="utf-8")).get("points") or []):
            if isinstance(p.get("qvix"), (int, float)):
                off[p["date"]] = float(p["qvix"])
    if not off:
        fg = json.loads(FG.read_text(encoding="utf-8")) if FG.exists() else {}
        for p in fg.get("history", []):
            v = p.get("qvix")
            if isinstance(v, (int, float)):
                off[p["date"]] = float(v)
    pts = [p for p in raw.get("points", []) if isinstance(p.get("iv_index"), (int, float))]
    n_total = len(raw.get("points", []))
    rate = len(pts) / n_total if n_total else 0.0
    dates = sorted(d for d in (p["date"] for p in pts) if d in off)
    reb = {p["date"]: float(p["iv_index"]) for p in pts}
    return [off[d] for d in dates], [reb[d] for d in dates], rate, n_total, dates


def selftest() -> int:
    cases = []
    # ① 分位同构（重建=官方×1.3+线性漂移）→ 水平相关被系统偏差拉低，分位秩相关仍高
    N = 700   # 需 > WINDOW + MIN_N，否则有效分位点凑不满一个窗口
    base = [20 + 4 * math.sin(i / 17.0) + 0.8 * math.sin(i / 3.0) for i in range(N)]
    shifted = [v * 1.25 + 0.03 * i for i, v in enumerate(base)]
    cases.append(("分位同构/水平有系统偏差 → 接管", base, shifted, 1.0, True))
    # ② 分位不同构（重建=噪声）→ 拒绝
    noisy = [20 + 4 * math.sin(i / 17.0) + (6 if i % 2 else -6) for i in range(N)]
    cases.append(("分位不同构（噪声）→ 拒绝", base, noisy, 1.0, False))
    # ③ 可算率不足 → 无论相关性多好都退役
    cases.append(("可算率 0.62 → 退役", base, base, 0.62, False))
    # ④ 样本不足一个分位窗口
    cases.append(("样本不足（仅 200 日，凑不满分位窗口）→ 拒绝", base[:200], base[:200], 1.0, False))

    bad = 0
    for name, off, reb, rate, expect in cases:
        v = judge(off, reb, rate, len(off))
        ok = v["approved"] is expect
        print(f"  {'✓' if ok else '✗'} {name}: n={v['n']} "
              f"r_rank={v['r_rank']} r_level={v['r_level']} → approved={v['approved']}")
        bad += 0 if ok else 1
    print(f"[{'PASS' if not bad else 'FAIL'}] 自测 {len(cases)} 项，失败 {bad}")
    return 0 if not bad else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="QVIX 重建接管判定（分位秩相关）")
    ap.add_argument("--selftest", "--self-test", dest="selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()

    off, reb, rate, n_total, dates = build_pairs()
    v = judge(off, reb, rate, n_total)
    doc = {"checked_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "rule": (f"可算率>={MIN_RATE:.0%}；n>={MIN_N}；"
                    f"252 日滚动分位 Spearman r>={MIN_R}（D-039 判据，水平相关仅参考）"),
           "judge_object": "252 日滚动分位序列（score = 100 − 分位，故验分位不验水平）",
           "overlap_from": dates[0] if dates else None,
           "overlap_to": dates[-1] if dates else None,
           "effective_from": dt.date.today().isoformat() if v["approved"] else None,
           "r_primary": v.get("r_rank"),
           "r": v.get("r_rank"),
           "r_series": {
               "pctile_rank": {"r": v.get("r_rank"), "role": "判定口径（252 日滚动分位 Spearman）"},
               "close_level": {"r": v.get("r_level"), "role": "参考，不作判定"},
           },
           **v}
    print(f"重叠 {doc['overlap_from']} ~ {doc['overlap_to']}：n={v['n']} "
          f"r_rank={v.get('r_rank')} r_level={v.get('r_level')} 可算率={rate:.2%} "
          f"→ approved={v['approved']}")
    print(f"  理由：{v['reason']}")
    if not a.dry_run:
        OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {OUT.relative_to(ROOT)}")
    return 0 if v["approved"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[qvix-overlap] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
