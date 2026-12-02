#!/usr/bin/env python3
"""timing_history_gaps.py — 择时历史（timing_history.json）缺口台账自动重建

背景（2026-12-02 HC-D-043）：
  data/timing_history_gaps.json 原为**手工台账**（verified_by 松子 2026-11-12），
  但 freshness_manifest 里登记成 "history_guard 产物"、要求 generated_at 不超 10 个交易日。
  实际全仓没有任何脚本写它 → 过了 10 个交易日必然转 WARN/STALE，而且永远只能靠人改日期。
  这条门禁项天生不可能长期通过，属"幻影门禁"：只会贡献噪音，稀释真信号。

本脚本把「客观部分」自动化，人写的解释保留：
  1. 交易日历取 data/break_net_asset_rate.json 的 history 日期（全A日频，5304 点，
     每天由 collect_microstructure 刷新）——用真实交易日而不是"工作日近似"，
     长假自动不算缺口，不需要维护节假日表。
  2. 在 [timing_history 首点, 日历末点] 区间内，日历有而 timing_history 无的交易日
     = 缺口；连续交易日聚成一段。
  3. 与旧台账重叠的缺口，继承人工写的 reason / action / verified_by（解释不丢）；
     新缺口自动填 pipeline_gap 说明。旧台账里不再成立的条目（如已确认的节假日）
     自然消失——它们本就不是缺口。
  4. 写 generated_at=now，门禁项的 date_path 由此刷新。

输出：data/timing_history_gaps.json
用法：python3 scripts/timing_history_gaps.py [--dry-run]
"""
import json
import sys
from datetime import datetime
from pathlib import Path

DATA = Path(__file__).parent.parent / "data"
TIMING = DATA / "timing_history.json"
CALENDAR = DATA / "break_net_asset_rate.json"
OUT = DATA / "timing_history_gaps.json"

MAX_SPAN_DAYS = 4000


def _load(p: Path):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _dates_from_timing(doc) -> list:
    rows = doc if isinstance(doc, list) else doc.get("history", [])
    out = []
    for r in rows:
        d = r.get("date") if isinstance(r, dict) else None
        if isinstance(d, str) and len(d) >= 10:
            out.append(d[:10])
    return sorted(set(out))


def _dates_from_calendar(doc) -> list:
    rows = doc.get("history", []) if isinstance(doc, dict) else doc
    out = []
    for r in rows:
        d = r.get("date") if isinstance(r, dict) else None
        if isinstance(d, str) and len(d) >= 10:
            out.append(d[:10])
    return sorted(set(out))


def _consecutive_runs(dates: list, calendar_index: dict) -> list:
    """按「交易日相邻」聚段（用日历索引判断相邻，跨周末/长假不断段）。"""
    runs = []
    for d in dates:
        if runs and calendar_index[d] == calendar_index[runs[-1][-1]] + 1:
            runs[-1].append(d)
        else:
            runs.append([d])
    return runs


def build_gaps(dry_run: bool = False) -> dict:
    timing_dates = _dates_from_timing(_load(TIMING))
    cal_dates = _dates_from_calendar(_load(CALENDAR))
    if not timing_dates:
        raise RuntimeError("timing_history 无有效日期")
    if not cal_dates:
        raise RuntimeError("交易日历（break_net_asset_rate.history）无有效日期")

    cal_index = {d: i for i, d in enumerate(cal_dates)}
    start, end = timing_dates[0], cal_dates[-1]
    if end < start:
        raise RuntimeError(f"日历末点 {end} 早于序列首点 {start}，数据异常")
    span = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days
    if span > MAX_SPAN_DAYS:
        raise RuntimeError(f"区间跨度过大（{span} 天），疑似脏数据，拒绝重建")

    present = set(timing_dates)
    expected = [d for d in cal_dates if start <= d <= end]
    missing = [d for d in expected if d not in present]

    old = {}
    if OUT.exists():
        try:
            for g in _load(OUT).get("gaps", []):
                old[(g.get("start"), g.get("end"))] = g
        except Exception:
            old = {}

    today = datetime.now().strftime("%Y-%m-%d")
    gaps = []
    for run in _consecutive_runs(missing, cal_index):
        s, e = run[0], run[-1]
        n = len(run)
        inherited = None
        for (os_, oe_), g in old.items():
            if not (os_ and oe_):
                continue
            if os_ <= e and oe_ >= s:
                inherited = g
                break
        if inherited:
            gaps.append({
                "start": s, "end": e, "trading_days": n,
                "kind": inherited.get("kind", "pipeline_gap"),
                "reason": inherited.get("reason", ""),
                "action": inherited.get("action", "不插值、不回补；前端曲线按真实点连线，不补虚拟点"),
                "verified_by": inherited.get("verified_by", "auto:timing_history_gaps"),
                "carried_over": True,
            })
        else:
            kind = "same_day_pending" if s == e == today else "pipeline_gap"
            reason = ("当日跑批尚未落盘（本脚本先于 sync 运行则属正常，连续出现需查链路）"
                      if kind == "same_day_pending" else
                      f"该区间 {n} 个交易日有 A 股成交、但 timing_history 无对应点："
                      "日更链路未产出或未落盘（非上游数据停发）")
            gaps.append({
                "start": s, "end": e, "trading_days": n, "kind": kind,
                "reason": reason,
                "action": "不插值、不回补；前端曲线按真实点连线，不补虚拟点",
                "verified_by": "auto:timing_history_gaps",
                "carried_over": False,
            })

    gaps.sort(key=lambda g: g["start"])
    total = sum(g["trading_days"] for g in gaps)
    _now = datetime.now()
    doc = {
        # [2026-12-02 复验修正] 原来只写 generated_at（ISO 带时分秒），而 freshness_manifest 的
        # date_path 指的就是 generated_at → freshness_gate.date_key() 只认 YYYY-MM-DD，
        # 解析失败一律判 GAP —— 等于又造了一条天生不可能通过的门禁项。
        # 现在同时写 as_of（纯日期）供门禁判定，generated_at 保留时分秒供人看。
        "as_of": _now.date().isoformat(),
        "generated_at": _now.isoformat(timespec="seconds"),
        "file": "data/timing_history.json",
        "caliber": ("timing_history 是「A股择时综合评分」的日频序列（composite_score/stage/dimensions）。"
                    "本文件只记录该序列的断档说明，不做插值、不回补。"),
        "rule": "缺口如实保留；跨缺口禁止计算斜率/动量/环比（与 v4 data_gap_note 的 score_policy 同规则）。",
        "calendar_source": ("data/break_net_asset_rate.json#history（全A日频交易日历，"
                            f"{len(cal_dates)} 个交易日，末点 {cal_dates[-1]}）"),
        "summary": {
            "timing_points": len(timing_dates),
            "range": [start, end],
            "gap_segments": len(gaps),
            "gap_trading_days": total,
            "carried_over": sum(1 for g in gaps if g.get("carried_over")),
        },
        "gaps": gaps,
    }

    print(f"📊 timing_history {len(timing_dates)} 点 / 区间 {start} ~ {end}")
    print(f"   交易日历 {len(cal_dates)} 点（末点 {cal_dates[-1]}），区间内应有 {len(expected)} 个交易日")
    print(f"   缺口 {len(gaps)} 段 / {total} 个交易日（继承人工说明 {doc['summary']['carried_over']} 段）")
    for g in gaps:
        print(f"   - {g['start']}~{g['end']} {g['trading_days']}d [{g['kind']}] {g['reason'][:50]}")

    if dry_run:
        print("🔸 DRY-RUN，不写文件")
        return doc

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    print(f"💾 已写入 {OUT}（generated_at={doc['generated_at']}）")
    return doc


if __name__ == "__main__":
    try:
        build_gaps(dry_run="--dry-run" in sys.argv)
    except Exception as e:
        print(f"❌ timing_history_gaps 重建失败: {type(e).__name__}: {e}")
        sys.exit(1)
