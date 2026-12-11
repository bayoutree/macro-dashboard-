#!/usr/bin/env python3
# 【已停用 2026-12-10】文本锚点随 update_data.py 重构失效（260,392→225,331 字节），continue-on-error 静默吞掉 abort；改由产物层门禁承担。保留仅作留档。
# -*- coding: utf-8 -*-
"""apply_p0_patch.py — 给 scripts/update_data.py 打「消费层门禁」补丁（幂等、匹配不到即中止）

三处：
  P1 _fear_greed_score_ssot：真值源 status!=ok 或 as_of 超 5 天 → 返回 None
  P2 _calc_margin_buying 失败分支：抄上期时打 status=stale / counted=False
  P3 _weighted_score：统一门禁，降级或日频超 5 天的子项权重置 0

注意：本补丁是「提前拦住」，不是唯一防线。产物层的硬保证是
tools/healthcheck/post_gate_fix.py（跑在采集之后，幂等）。两者都保留。

用法：python3 tools/apply_p0_patch.py [scripts/update_data.py] [--check]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

MARK = "P0-1 消费层门禁 2026-12-04"

PATCHES = [
    ("P1_fear_greed_ssot",
     '''        raw = fg.get("score")
        if raw is None:
            return None''',
     '''        # [P0-1 消费层门禁 2026-12-04] 真值源自己说「不可用」时，不许把旧值当有效值计分。
        if str(fg.get("status") or "ok").lower() in (
                "degraded", "stale", "offline", "error", "missing", "pending"):
            logger.warning(
                f"      恐贪指数: 真值源 status={fg.get('status')}（as_of={fg.get('as_of')}），按不可用处理")
            return None
        _as_of = fg.get("as_of")
        if _as_of:
            try:
                _age = (datetime.now().date() - datetime.strptime(str(_as_of)[:10], "%Y-%m-%d").date()).days
                if _age > 5:
                    logger.warning(f"      恐贪指数: 真值源 as_of={_as_of} 龄期 {_age} 天 > 5，按不可用处理")
                    return None
            except Exception:
                pass
        raw = fg.get("score")
        if raw is None:
            return None'''),
    ("P2_margin_buying_stale_tag",
     '''            return prev_score, prev_val, dict(prev_ind) if isinstance(prev_ind, dict) else {}''',
     '''            # [P0-1 消费层门禁 2026-12-04] 抄上期必须自报陈旧，否则旧值以 20% 权重静默参与打分
            _extra = dict(prev_ind) if isinstance(prev_ind, dict) else {}
            _extra.update({
                "status": "stale",
                "counted": False,
                "stale_reason": f"上游取数失败，抄上期（as_of={prev_ind.get('as_of')}）",
            })
            return prev_score, prev_val, _extra'''),
    ("P3_weighted_score_gate",
     '''        for key, ind in indicators.items():
            w = ind.get("sub_weight", 0)
            s = ind.get("score", 50)''',
     '''        for key, ind in indicators.items():
            # [P0-1 消费层门禁 2026-12-04] 统一门禁：降级/陈旧子项不得计权（兜住所有抄上期路径）
            _st = str(ind.get("status") or "").lower()
            _bad = _st in ("degraded", "stale", "offline", "error", "missing", "pending") \\
                or ind.get("counted") is False
            if not _bad:
                _freq = str(ind.get("freq") or "").lower()
                _ao = ind.get("as_of") or ind.get("data_date")
                if _ao and ("日" in _freq or "daily" in _freq):
                    try:
                        _age = (datetime.now().date() - datetime.strptime(str(_ao)[:10], "%Y-%m-%d").date()).days
                        if _age > 5:
                            _bad = True
                            ind.setdefault("stale_reason", f"as_of={_ao} 已 {_age} 天未更新")
                    except Exception:
                        pass
            if _bad and float(ind.get("sub_weight") or 0) > 0:
                logger.warning(f"      门禁: {key} status={_st or 'stale'}，权重 {ind.get('sub_weight')}→0")
                ind["sub_weight"] = 0
                ind["counted"] = False
            w = ind.get("sub_weight", 0)
            s = ind.get("score", 50)'''),
]


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    p = Path(args[0] if args else "scripts/update_data.py")
    check_only = "--check" in sys.argv
    if not p.exists():
        print(f"找不到 {p}", file=sys.stderr)
        return 2
    text = p.read_text(encoding="utf-8")
    if MARK in text:
        print(f"已打过补丁（{MARK}），跳过")
        return 0
    new = text
    for name, old, rep in PATCHES:
        n = new.count(old)
        if n != 1:
            print(f"ABORT {name}: 目标片段出现 {n} 次（应为 1），文件版本可能已变，需人工核对", file=sys.stderr)
            return 3
        new = new.replace(old, rep, 1)
        print(f"  ok {name}")
    if len(new) < len(text) * 0.95 or "def main" not in new:
        print(f"ABORT: 新内容异常 {len(text)} → {len(new)}", file=sys.stderr)
        return 4
    if check_only:
        print("check 通过，未写盘")
        return 0
    tmp = p.with_name(p.stem + ".tmp.py")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, p)
    print(f"已写入 {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
