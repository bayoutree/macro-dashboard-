#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""history 内部突变门禁（G20 扩展 / D-051）

背景（2026-12-03 CIO 裁决）：
`credit_spread_ig` 在 2025-12-02 从 0.82 直接跳到 3.5873、2026-09-03 又跳回 0.81——
两次断崖都在**序列内部**，而 G20 只看跨日末点环比，`freshness_gate` 只看末点新旧，
`history_guard` 只看点数增减，三道门禁没有一道会看一眼「中间那段是不是疯了」。
于是 358bp（危机水平）在 layer_3 信用环境里挂了 8 个月，真值 81bp（宽松）。

判据：
  相邻两点（日频 gap ≤ 7 自然日、周频 ≤14、月频 ≤50、季频 ≤120）之间
  |Δ| / |前值| > 50% → FAIL。
  gap 超阈值的不判（年度锚点 2020-01-01→2021-01-01 这类稀疏点是另一类问题，
  用 gap 阈值区分，避免把「一年一跳」当成数据错）。

豁免：`data/history_jump_exempt.json`，每条 {file, id|path, date, reason, expires_at}
  · 到期（expires_at < 今天）自动失效 → 重新 FAIL（G19：台账必须有期限，不得继承）
  · 只有「真市场事件」才配豁免，且 reason 必须给出可核对的证据（如 SP500 当日跌幅）

用法：
  python3 tools/healthcheck/history_jump_gate.py            # 全量扫 manifest
  python3 tools/healthcheck/history_jump_gate.py --json out.json
  python3 tools/healthcheck/history_jump_gate.py --selftest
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
MANIFEST = ROOT / "data" / "freshness_manifest.json"
EXEMPT = ROOT / "data" / "history_jump_exempt.json"
BASELINE = ROOT / "data" / "history_jump_baseline.json"   # 首见日台账（区分「新出现」与「存量」）

THRESHOLD = 0.50
MAX_GAP_DAYS = {"daily": 7, "weekly": 14, "monthly": 50, "quarterly": 120}
DEFAULT_GAP = 7


def _load(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


_MISSING = object()


def deep_get(doc, path: str):
    cur = doc
    for seg in (path or "").split("."):
        if not seg:
            continue
        if seg.endswith("[]"):
            seg = seg[:-2]
        if isinstance(cur, dict):
            if seg not in cur:
                return _MISSING
            cur = cur[seg]
        elif isinstance(cur, list):
            if not cur or not isinstance(cur[0], dict) or seg not in cur[0]:
                return _MISSING
            cur = cur[0][seg]
        else:
            return _MISSING
    return cur


def points_of(node) -> list:
    """从节点取 [{date,value}]：支持「列表本身」与「带 history 的 dict」。"""
    if isinstance(node, dict):
        node = node.get("history")
    if not isinstance(node, list):
        return []
    out = []
    for x in node:
        if not isinstance(x, dict):
            continue
        d = x.get("date") or x.get("period")
        v = x.get("value", x.get("close"))
        if d is None or not isinstance(v, (int, float)):
            continue
        out.append({"date": str(d)[:10], "value": float(v)})
    out.sort(key=lambda x: x["date"])
    return out


def _d(s: str):
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y-%m-%dT%H:%M:%S"):
        try:
            return dt.datetime.strptime(s[:len(fmt.replace("%Y", "0000"))], fmt).date()
        except Exception:
            continue
    return None


SPIKE_MULT = 12.0


def find_jumps(points: list, max_gap: int, threshold: float = THRESHOLD,
               spike_mult: float = SPIKE_MULT) -> list:
    """相邻点（gap ≤ max_gap 天）相对变化超阈值 **且** 是序列自身噪声的极端离群 → 列出。

    只看相对变化会把「本来就在 0-100 之间乱跳的分位/评分序列」全部误报
    （fear_greed 单日 1.19→21.83 是 +1734%，但那是分位口径的正常抖动）。
    所以加第二道判据：本次跳变幅度必须是该序列自身相邻变动的 12 倍中位数以上
    ——即「相对于它自己的日常噪声是离群的」。IG 利差中位日变动 0.01%，
    断崖 2.76% = 276 倍 → 命中；分位序列中位日变动 3.57 点，跳 20 点 = 5.6 倍 → 放过。
    """
    deltas = [abs(b["value"] - a["value"]) for a, b in zip(points, points[1:])]
    base = statistics.median(deltas) if deltas else 0.0
    # 序列自身量级：|prev| 小于量级的 10% 时，相对变化率没有意义（跨零附近 0.03→0.35 就是 +1000%）
    scale = statistics.median([abs(x["value"]) for x in points]) if points else 0.0
    out = []
    for prev, cur in zip(points, points[1:]):
        d0, d1 = _d(prev["date"]), _d(cur["date"])
        if d0 is None or d1 is None:
            continue
        gap = (d1 - d0).days
        if gap <= 0 or gap > max_gap:
            continue
        p = prev["value"]
        if p == 0:
            continue
        if p * cur["value"] < 0:      # 跨零跳变：分红率−国债这类序列本就会穿零，相对变化率无意义
            continue
        if scale > 0 and abs(p) < 0.1 * scale:
            continue
        ratio = abs(cur["value"] - p) / abs(p)
        if ratio <= threshold:
            continue
        delta = abs(cur["value"] - p)
        # 相对自身噪声的离群判定（base=0 的极平稳序列：任何跳变都算离群）
        if base > 0 and delta <= spike_mult * base:
            continue
        out.append({"from": prev["date"], "from_value": p, "to": cur["date"],
                    "to_value": cur["value"], "gap_days": gap,
                    "change_pct": round(ratio * 100, 1),
                    "x_median": round(delta / base, 1) if base > 0 else None})
    return out


def load_exempt() -> list:
    doc = _load(EXEMPT, {}) or {}
    rows = doc.get("items") if isinstance(doc, dict) else doc
    return rows if isinstance(rows, list) else []


def series_verdict(item: dict, rows: list) -> str:
    """系列级定性（口径不适合相对判据）→ 返回原因；无则空串。

    只接受 `kind="series"` + `verdict="ignore_derived"`，且必须写 reason。
    这类序列（0-100 滚动分位、同比增速）的相对变化率本身没有意义，
    硬套 50% 阈值只会把正常抖动报成断崖——放行的是**判据不适配**，不是数据正确。
    真正的数值正确性由值域校验（unit_check）与末点核对负责。
    """
    for r in rows:
        if not isinstance(r, dict) or r.get("kind") != "series":
            continue
        if r.get("verdict") != "ignore_derived" or not r.get("reason"):
            continue
        key = r.get("id") or ""
        if key and key != (item.get("id") or ""):
            continue
        if r.get("file") and r["file"] != item.get("file"):
            continue
        return f"系列级放行（{r.get('verdict')}）：{r.get('reason')}"
    return ""


def is_exempt(jump: dict, item: dict, rows: list, today: dt.date) -> tuple:
    """返回 (命中?, 说明)。到期的豁免不生效（G19）。"""
    for r in rows:
        if not isinstance(r, dict):
            continue
        if str(r.get("date") or "")[:10] != jump["to"]:
            continue
        if r.get("file") and r["file"] != item.get("file"):
            continue
        key = r.get("id") or r.get("path") or ""
        if key and key not in (item.get("id") or "") and key not in (item.get("history_path") or ""):
            continue
        exp = str(r.get("expires_at") or "")[:10]
        if not exp:
            return False, f"豁免缺 expires_at（视为无效标记，G19）"
        if exp < today.isoformat():
            return False, f"豁免已到期（{exp}），需复验后重新登记"
        return True, f"已豁免至 {exp}：{r.get('reason', '')}"
    return False, ""


def _jump_key(j: dict, item: dict) -> str:
    return f"{item.get('file')}|{j['to']}|{j['from']}"


def load_baseline(path: Path) -> dict:
    doc = _load(path, {}) or {}
    rows = doc.get("jumps") if isinstance(doc, dict) else doc
    return rows if isinstance(rows, dict) else {}


def scan(manifest_path: Path = MANIFEST, exempt_path: Path = EXEMPT,
         root: Path = ROOT, today: dt.date | None = None,
         baseline_path: Path | None = None) -> dict:
    today = today or dt.date.today()
    man = _load(manifest_path, {}) or {}
    items = man.get("items") if isinstance(man, dict) else man
    items = items or []
    global EXEMPT
    old_exempt = EXEMPT
    EXEMPT = exempt_path
    try:
        rows = load_exempt()
    finally:
        EXEMPT = old_exempt
    baseline_path = baseline_path or (root / "data" / "history_jump_baseline.json")
    base = load_baseline(baseline_path)
    fails, exempted, skipped = [], [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        if (it.get("status") or "active") in ("retired", "offline"):
            skipped.append({"id": it.get("id"), "why": it.get("status")})
            continue
        f = root / (it.get("file") or "")
        if not f.exists():
            continue
        doc = _load(f)
        if doc is None:
            continue
        node = deep_get(doc, it.get("history_path") or "")
        pts = points_of(node)
        if len(pts) < 2:
            continue
        gap = MAX_GAP_DAYS.get((it.get("freq") or "daily").lower(), DEFAULT_GAP)
        sv = series_verdict(it, rows)
        if sv:
            skipped.append({"id": it.get("id"), "why": sv})
            continue
        for j in find_jumps(pts, gap):
            hit, why = is_exempt(j, it, rows, today)
            key = _jump_key(j, it)
            seen = base.get(key)
            row = {**j, "id": it.get("id"), "file": it.get("file"), "why": why,
                   "key": key,
                   "first_seen": (seen or {}).get("first_seen") or today.isoformat(),
                   "is_new": seen is None}
            (exempted if hit else fails).append(row)
            base[key] = {"first_seen": row["first_seen"], "last_seen": today.isoformat(),
                         "item": it.get("id"), "triaged": bool(hit),
                         "change_pct": j["change_pct"]}
    new_fails = [x for x in fails if x["is_new"]]
    try:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(
            {"schema": "history_jump_baseline/v1", "updated_at": today.isoformat(),
             "note": "序列内部突变首见日台账：is_new=True（首次出现）的未定性断崖立即阻断；"
                     "存量未定性项列入观察清单，一周后按误报率裁决是否升级阻断。",
             "jumps": base}, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[jump-gate] baseline 写入失败：{exc}", file=sys.stderr)
    return {"generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "scanned": len(items), "threshold": THRESHOLD,
            "fail": fails, "exempted": exempted, "skipped": len(skipped),
            "new_fail": new_fails, "persisted_fail": [x for x in fails if not x["is_new"]]}


def _selftest() -> int:
    import tempfile
    ok = total = 0
    tmp = Path(tempfile.mkdtemp())
    (tmp / "data").mkdir()
    pts = [{"date": f"2026-01-{d:02d}", "value": 1.0} for d in range(1, 6)]
    pts.append({"date": "2026-01-06", "value": 3.6})          # +260% 断崖
    pts.append({"date": "2026-01-07", "value": 0.9})          # -75% 断崖
    (tmp / "data" / "d.json").write_text(json.dumps({"ind": {"x": {"history": pts}}}), encoding="utf-8")
    # 稀疏年度锚点：一年一跳不判
    sparse = [{"date": "2020-01-01", "value": 2.5}, {"date": "2021-01-01", "value": 0.9}]
    (tmp / "data" / "sparse.json").write_text(
        json.dumps({"ind": {"y": {"history": sparse}}}), encoding="utf-8")
    man = {"items": [
        {"id": "dense", "file": "data/d.json", "history_path": "ind.x.history", "freq": "daily", "status": "active"},
        {"id": "sparse", "file": "data/sparse.json", "history_path": "ind.y.history", "freq": "daily", "status": "active"},
    ]}
    (tmp / "data" / "m.json").write_text(json.dumps(man), encoding="utf-8")

    def case(name, want_fail, exempt_items=None, today=None):
        nonlocal ok, total
        total += 1
        ep = tmp / "data" / "exempt.json"
        ep.write_text(json.dumps({"items": exempt_items or []}), encoding="utf-8")
        r = scan(tmp / "data" / "m.json", ep, tmp, today or dt.date(2026, 6, 1))
        got = len(r["fail"])
        if got == want_fail:
            ok += 1
            print(f"  PASS {name}: fail={got}")
        else:
            print(f"  FAIL {name}: 期望 fail={want_fail} 得到 {got}")

    case("无豁免 → 2 处断崖全报", 2)
    case("年度锚点（gap=365d）不判", 2)
    case("豁免有效 → 只报 1 处", 1, [{"id": "dense", "date": "2026-01-06", "reason": "测试",
                                  "expires_at": "2026-12-31"}])
    case("豁免到期 → 失效重报", 2, [{"id": "dense", "date": "2026-01-06", "reason": "测试",
                                 "expires_at": "2026-05-31"}])
    case("豁免缺 expires_at → 无效", 2, [{"id": "dense", "date": "2026-01-06", "reason": "测试"}])
    case("两条豁免 → 0", 0, [{"id": "dense", "date": "2026-01-06", "reason": "a", "expires_at": "2026-12-31"},
                            {"id": "dense", "date": "2026-01-07", "reason": "b", "expires_at": "2026-12-31"}])
    # 新出现 vs 存量：同一份数据连跑两次，第二次两处断崖都应判为「存量」（观察期，不阻断）
    total += 1
    ep = tmp / "data" / "exempt.json"
    ep.write_text(json.dumps({"items": []}), encoding="utf-8")
    bp = tmp / "data" / "base_fresh.json"
    if bp.exists():
        bp.unlink()
    r1 = scan(tmp / "data" / "m.json", ep, tmp, dt.date(2026, 6, 1), baseline_path=bp)
    r2 = scan(tmp / "data" / "m.json", ep, tmp, dt.date(2026, 6, 2), baseline_path=bp)
    if len(r1.get("new_fail") or []) == 2 and len(r2.get("new_fail") or []) == 0 \
            and len(r2.get("persisted_fail") or []) == 2:
        ok += 1
        print("  PASS 首见分级：首跑 2 条新出现（立即阻断）→ 二跑 0 新 / 2 存量（观察期）")
    else:
        print(f"  FAIL 首见分级: r1.new={len(r1.get('new_fail') or [])} "
              f"r2.new={len(r2.get('new_fail') or [])} r2.persist={len(r2.get('persisted_fail') or [])}")
    # 阈值边界：正好 50% 不报，50.1% 报
    total += 1
    flat = [{"date": f"2026-02-{d:02d}", "value": 2.0 + (0.01 if d % 2 else 0)} for d in range(1, 21)]
    edge = find_jumps(flat + [{"date": "2026-02-21", "value": 3.0}], 7)      # 正好 +50%
    edge2 = find_jumps(flat + [{"date": "2026-02-21", "value": 3.02}], 7)     # +51%
    # 分位/评分序列的剧烈但正常的抖动 → 不应报（自身噪声大）
    ranky = [{"date": f"2026-03-{d:02d}", "value": v} for d, v in
             enumerate([10, 15, 8, 22, 12, 30, 9, 18, 25, 11, 14, 20, 7, 28, 16, 1.19], start=1)]
    edge3 = find_jumps(ranky + [{"date": "2026-03-17", "value": 21.83}], 7)
    if not edge and edge2 and not edge3:
        ok += 1
        print("  PASS 阈值边界：+50.0% 不报 / +51% 报 / 分位序列 +1734% 不报（噪声内）")
    else:
        print(f"  FAIL 阈值边界: edge={edge} edge2={edge2} edge3={edge3}")
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="history 内部突变门禁（>50% 相邻点跳变）")
    ap.add_argument("--manifest", default=str(MANIFEST))
    ap.add_argument("--exempt", default=str(EXEMPT))
    ap.add_argument("--json", default=str(ROOT / "data" / "history_jump_report.json"))
    ap.add_argument("--selftest", "--self-test", action="store_true", dest="selftest")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    r = scan(Path(a.manifest), Path(a.exempt))
    try:
        Path(a.json).write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[jump-gate] 报告写入失败：{exc}", file=sys.stderr)
    print(f"[jump-gate] 扫描 {r['scanned']} 条 · 阈值 ±{int(THRESHOLD*100)}% · "
          f"FAIL {len(r['fail'])}（新出现 {len(r.get('new_fail') or [])} / 存量 {len(r.get('persisted_fail') or [])}）"
          f" · 已豁免 {len(r['exempted'])} · 跳过下线/退休 {r['skipped']}")
    for x in r["fail"]:
        print(f"  ✗ {x['id']:38s} {x['from']}({x['from_value']}) → {x['to']}({x['to_value']}) "
              f"{x['change_pct']}%  gap={x['gap_days']}d {x['why']}")
    for x in r["exempted"]:
        print(f"  · {x['id']:38s} {x['to']} {x['change_pct']}%  {x['why']}")
    if r.get("new_fail"):
        print("[jump-gate] FAIL（立即阻断）：出现**新**的未定性断崖——未知风险必须红，"
              "先定性再放行（豁免登记 data/history_jump_exempt.json）")
        return 1
    if r["fail"]:
        print(f"[jump-gate] WARN（观察期）：{len(r['fail'])} 处存量未定性断崖已在基线，"
              "按 CIO 裁决观察 1 周后按误报率决定是否升级阻断")
        return 0
    print("[jump-gate] PASS：无未定性的序列内部断崖")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[jump-gate] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
