#!/usr/bin/env python3
"""apply_point_ledger.py - 点位处置台账执行器（删点/改值，幂等）

背景（D-052 附五，CIO 2026-12-03 裁决）：
  hrt「ACM期限溢价」「10Y实际利率(TIPS)」各有 5 个 2020–2024 的 1 月 1 日占位点，
  值不在 FRED 观测里（NYSE 1/1 休市），且与前后真值不连续（ACM 2022-01-01 0.8 vs
  前一交易日 -0.0588）。溯源 909aa12（2026-09-03「16个US指标从FRED拉取真实历史数据」）
  ——那次批量补数给 5 条 layer_3 序列各插了 2020–2024 的年度锚点，值多为手写近似。
  它们能活到今天，是因为 update_json.update_indicator_history 的合并语义是
  「日期不存在才写入」（if date not in existing），**已存在的错值永远不会被 FRED 覆盖**。

台账 data/rejected_points.json 是唯一真值：
  action=drop  → 从所有副本删掉该 (series, date) 点
  action=set   → 把该点改成上游真值（月频序列的 X-01-01 是正常锚点，只能改不能删）
  status       → applied（已执行）/ pending（待 CIO 裁，gate 只 WARN）/ exempt（结构性合法）

设计要点：
  · 幂等：点已不存在 → 记 already，不报错；可反复跑。
  · 分母自证（G24）：每条 entry 声明 expected_targets，实跑核对找到几处，
    少一处就打印 MISMATCH 并 exit 1（避免「台账写了、实际没改到那份副本」）。
  · 留痕：删/改同时在指标节点上写 rejected_points / corrected_points（与
    all_a_gxl_spread.json 同一套），任何人打开数据就能看到「这里原本有个错值」。

用法：
  python scripts/apply_point_ledger.py --dry-run
  python scripts/apply_point_ledger.py --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "data" / "rejected_points.json"
FILES = ["data/cycle_position_v4.json", "data/cycle_position_v3.json", "data/cycle_position.json"]

VAL_KEYS = ("value", "close", "score", "ratio")


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save(p, d):
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def val_of(pt):
    for k in VAL_KEYS:
        if k in pt:
            return pt[k]
    return None


def find_histories(obj, prefix=""):
    """遍历出所有 (dotted_path, history_list, node_dict)。

    dotted_path 用 name/id/key 作数组段（与 history_guard 口径一致，避免下标漂移）。
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            yield from find_histories(v, sub)
    elif isinstance(obj, list):
        if obj and all(isinstance(e, dict) and "date" in e for e in obj):
            yield prefix, obj, None
        else:
            for i, e in enumerate(obj):
                if not isinstance(e, dict):
                    continue
                key = e.get("name") or e.get("id") or e.get("key") or i
                yield from find_histories(e, f"{prefix}.{key}")


COUNTRY_SEGS = {"us", "cn", "eu", "jp", "uk", "de", "global", "world", "all", "em"}


def series_of(path, hist, node):
    """从路径推出该 history 属于哪条序列。

    hrt 用 name 段（cross_analysis.high_rate_tracker.indicators.<name>.history），
    层内用指标键（...forward_looking.indicators.<key>.history）；
    分国别副本 <key>.us.history 归到同一个 <key>，两处一起处置。
    """
    segs = path.split(".")
    if not segs or segs[-1] != "history":
        return segs[-1] if segs else ""
    if len(segs) >= 3 and segs[-2] in COUNTRY_SEGS:
        return segs[-3]
    return segs[-2]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not (args.apply or args.dry_run):
        ap.error("必须指定 --apply 或 --dry-run")

    led = load(LEDGER)
    entries = led.get("entries", [])
    docs = {f: load(ROOT / f) for f in FILES if (ROOT / f).exists()}

    # 预扫描：每份文件里 (序列键 -> [(path, hist, node)])
    index = {}
    for f, doc in docs.items():
        idx = {}
        for path, hist, node in find_histories(doc):
            if not path.endswith(".history"):
                continue
            key = series_of(path, hist, node)
            # 节点 = 该 history 的宿主 dict（用于写留痕）
            holder = None
            cur = doc
            parts = path.split(".")
            for p in parts[:-1]:
                if isinstance(cur, dict) and p in cur:
                    cur = cur[p]
                elif isinstance(cur, list):
                    hit = None
                    for e in cur:
                        if isinstance(e, dict) and (e.get("name") or e.get("id") or e.get("key")) == p:
                            hit = e
                            break
                    if hit is None:
                        cur = None
                        break
                    cur = hit
                else:
                    cur = None
                    break
            holder = cur
            idx.setdefault(key, []).append((path, hist, holder))
        index[f] = idx

    changed = 0
    problems = []
    report = []
    for ent in entries:
        series = ent["series"]
        date = ent["date"]
        action = ent.get("action", "drop")
        status = ent.get("status", "applied")
        keys = ent.get("keys") or [series]
        if action not in ("drop", "set"):
            continue
        if status != "applied":
            continue
        expect = ent.get("expected_targets")
        found = 0
        # [2027-01-02 扩面] 显式定点条目：序列不在 FILES 里、history 也不叫 history
        # （如 data/fx_rates_sina.json 的 daily、data/fomc_calendar.json 的 target_range_history）。
        # 台账是本项目的唯一真值，执行器不能只认自己熟悉的那几个文件形态 ——
        # 「登记了但执行器走不到」和「没登记」是同一类幻影。
        if ent.get("file") and ent.get("path"):
            _f = ent["file"]
            _fp = ROOT / _f
            if not _fp.exists():
                problems.append(f"{ent.get('id')}: 声明 file={_f} 但文件不存在")
                continue
            if _f not in docs:
                docs[_f] = load(_fp)
            _doc = docs[_f]
            _cur = _doc
            _okp = True
            for _seg in ent["path"].split("."):
                if isinstance(_cur, dict) and _seg in _cur:
                    _cur = _cur[_seg]
                else:
                    _okp = False
                    break
            if not _okp or not isinstance(_cur, list):
                problems.append(f"{ent.get('id')}: 声明 path={ent['path']} 在 {_f} 里不可达")
                continue
            _pos = [i for i, q in enumerate(_cur) if str(q.get("date")) == date]
            if not _pos:
                report.append(f"  ALREADY {_f} {ent['path']} {date}（点已不存在，幂等）")
                continue
            _old = _cur[_pos[0]]
            if action == "drop":
                if args.apply:
                    _cur.pop(_pos[0])
                changed += 1
                report.append(f"  DROP {_f} {ent['path']} {date} value={val_of(_old)}")
            else:
                _new = ent["new_value"]
                if val_of(_old) == _new:
                    report.append(f"  SAME {_f} {ent['path']} {date} = {_new}")
                    continue
                if args.apply:
                    _cur[_pos[0]] = {**_old, "value": _new}
                changed += 1
                report.append(f"  SET  {_f} {ent['path']} {date} {val_of(_old)} -> {_new}")
            if expect is not None and expect != 1:
                problems.append(f"{ent.get('id')} {date}: 定点条目 expected_targets 必须为 1，"
                                f"声明 {expect}")
            continue
        for f, idx in index.items():
            for key in keys:
                for path, hist, holder in idx.get(key, []):
                    pos = [i for i, p in enumerate(hist) if str(p.get("date")) == date]
                    if not pos:
                        continue
                    found += 1
                    i = pos[0]
                    old = val_of(hist[i])
                    if action == "drop":
                        if args.apply:
                            hist.pop(i)
                            if isinstance(holder, dict):
                                rp = holder.setdefault("rejected_points", [])
                                if not any(r.get("date") == date for r in rp if isinstance(r, dict)):
                                    rp.append({
                                        "date": date,
                                        "value": old,
                                        "reason": ent.get("reason", ""),
                                        "evidence": ent.get("evidence", ""),
                                        "source_commit": ent.get("source_commit"),
                                        "decided_by": ent.get("decided_by"),
                                        "applied_at": datetime.now().strftime("%Y-%m-%d"),
                                        "by": "scripts/apply_point_ledger.py",
                                    })
                        changed += 1
                        report.append(f"  DROP {f} {path} {date} value={old}")
                    else:
                        new = ent["new_value"]
                        if old == new:
                            # 幂等：值已正确 → 不重写、不重复记账
                            report.append(f"  SAME {f} {path} {date} = {new}")
                            continue
                        if args.apply:
                            hist[i] = {**hist[i], "value": new}
                            if isinstance(holder, dict):
                                cp = holder.setdefault("corrected_points", [])
                                if not any(r.get("date") == date for r in cp if isinstance(r, dict)):
                                    cp.append({
                                        "date": date,
                                        "old_value": old,
                                        "new_value": new,
                                        "reason": ent.get("reason", ""),
                                        "evidence": ent.get("evidence", ""),
                                        "source_commit": ent.get("source_commit"),
                                        "decided_by": ent.get("decided_by"),
                                        "applied_at": datetime.now().strftime("%Y-%m-%d"),
                                        "by": "scripts/apply_point_ledger.py",
                                    })
                        changed += 1
                        report.append(f"  SET  {f} {path} {date} {old} -> {new}")
        if expect is not None and found != expect:
            problems.append(f"{series} {date}: expected_targets={expect} 实际命中 {found}")

    for line in report:
        print(line)

    if args.apply:
        for f, doc in docs.items():
            save(ROOT / f, doc)

    total_entries = sum(1 for e in entries if e.get("status", "applied") == "applied"
                        and e.get("action") in ("drop", "set"))
    print(f"[point-ledger] {'APPLIED' if args.apply else 'DRY-RUN'} "
          f"entries={total_entries} 命中点位={changed}")
    if problems:
        print("[point-ledger] 分母不闭合（G24）：", file=sys.stderr)
        for p in problems:
            print("  ✗ " + p, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
