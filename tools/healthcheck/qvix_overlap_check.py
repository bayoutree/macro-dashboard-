#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QVIX 自算接管判定（队列第 12 项）

规则（写死，不许事后放宽）：
  n >= 20 个重叠交易日 且 Pearson r >= 0.90  → approved，自算 ATM IV 可接管
  否则 → 不接管（QVIX 断更走阻断/灰灯，不许拿未验证的自算值冒充 QVIX）

产物：data/qvix_takeover.json
  {approved, r, n, checked_at, effective_from, reason}
collect_qvix.py 读该文件决定是否用自算值。

自测：--selftest（不联网），验证高相关→approved、低相关→拒绝、样本不足→拒绝。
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
SELF = ROOT / "data" / "qvix_selfcalc.json"
FG = ROOT / "data" / "feargreed_pointer.json"
OUT = ROOT / "data" / "qvix_takeover.json"
MIN_N = 20
MIN_R = 0.90


def pearson(xs: list, ys: list):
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


def judge(pairs: list) -> dict:
    xs = [p[1] for p in pairs]   # QVIX
    ys = [p[2] for p in pairs]   # 自算 ATM IV
    r = pearson(xs, ys)
    n = len(pairs)
    out = {"n": n, "r": round(r, 4) if r is not None else None}
    if n < MIN_N:
        out.update({"approved": False,
                    "reason": f"重叠样本不足：n={n} < {MIN_N}（每个交易日 +1，需约 {MIN_N} 个交易日）"})
    elif r is None:
        out.update({"approved": False, "reason": "序列无方差，无法计算相关性"})
    elif r >= MIN_R:
        out.update({"approved": True, "reason": f"r={r:.3f} >= {MIN_R}，n={n}"})
    else:
        out.update({"approved": False, "reason": f"r={r:.3f} < {MIN_R}，自算口径不足以接管"})
    return out


def build_pairs() -> list:
    self_doc = json.loads(SELF.read_text(encoding="utf-8")) if SELF.exists() else {"points": []}
    fg = json.loads(FG.read_text(encoding="utf-8")) if FG.exists() else {}
    qvix = {p["date"]: p.get("qvix") for p in fg.get("history", [])
            if isinstance(p.get("qvix"), (int, float))}
    pairs = []
    for p in self_doc.get("points", []):
        d = p.get("date")
        iv = p.get("iv_index") or p.get("atm_iv")   # 优先模型无关指数（与 QVIX 同方法论）
        if d in qvix and isinstance(iv, (int, float)) and isinstance(qvix[d], (int, float)):
            pairs.append((d, qvix[d], iv))
    pairs.sort()
    return pairs


def selftest() -> int:
    base = [(f"2026-12-{i+1:02d}", 14 + 0.1 * i, 13 + 0.09 * i) for i in range(25)]
    noise = [(f"2026-12-{i+1:02d}", 14 + 0.1 * i, 13 + (0.5 if i % 2 else -0.5)) for i in range(25)]
    cases = [("高相关 25 点→接管", base, True),
             ("低相关 25 点→拒绝", noise, False),
             ("样本不足 10 点→拒绝", base[:10], False)]
    bad = 0
    for name, pairs, expect in cases:
        v = judge(pairs)
        ok = v["approved"] is expect
        print(f"  {'✓' if ok else '✗'} {name}: n={v['n']} r={v['r']} → approved={v['approved']}（{v['reason']}）")
        bad += 0 if ok else 1
    print(f"[{'PASS' if not bad else 'FAIL'}] 自测 {len(cases)} 项，失败 {bad}")
    return 0 if not bad else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="QVIX 自算接管判定")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    pairs = build_pairs()
    v = judge(pairs)
    doc = {"checked_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "rule": f"n>={MIN_N} 且 r>={MIN_R}",
           "overlap_from": pairs[0][0] if pairs else None,
           "overlap_to": pairs[-1][0] if pairs else None,
           "effective_from": dt.date.today().isoformat() if v["approved"] else None,
           **v}
    print(f"重叠 {doc['overlap_from']} ~ {doc['overlap_to']}：n={v['n']} r={v['r']} "
          f"→ approved={v['approved']}（{v['reason']}）")
    if not args.dry_run:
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
