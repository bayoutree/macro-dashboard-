#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""manifest 补登记（CIO 2026-12-03 第 5 项口径：只补真指标，不补派生字段）

背景：manifest_diff 把「脚本读过的所有 JSON 路径」都当成数据依赖，实测 78 条待补登记。
逐条落地核对后发现，78 条里绝大多数**不是上游数据依赖**，而是三类：
  · series      节点带 history 序列 → 真指标序列，**该登记**（可用 freshness/history_guard 兜住）
  · derived     读的是自己/同链路刚算出来的派生字段（overall_score / state / phase / signal /
                dimension_scores / bull_score / threshold_* …）→ 登记进 freshness_manifest 无意义
                （它不是上游数据，没有「发布延迟」概念），归 info
  · missing     读的文件根本不存在 → **静默错误读取**，比漏登记更危险，归 FAIL 并单独列出
  · policy      评分代码里硬编码的指标 id（不是数据路径）→ 需人工判定是否仍有数据源，归 info

本脚本只做一件事：**按数据形状分类**，并对 series 类生成可直接并入 freshness_manifest.json 的条目
（value_path/date_path/history_path/freq 全部从真实数据推导，critical=false、severity_on_gap=warn，
note 标 auto-backfill 待复核）。dry-run 默认，--apply 才写。

用法：
  python3 tools/healthcheck/backfill_manifest.py                 # dry-run，打印分类与将写入的条目
  python3 tools/healthcheck/backfill_manifest.py --apply         # 写入 data/freshness_manifest.json
  python3 tools/healthcheck/backfill_manifest.py --report 路径.md  # 同时产人读清单
  python3 tools/healthcheck/backfill_manifest.py --selftest
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BACKFILL = ROOT / "data" / "manifest_backfill_list.json"
MANIFEST = ROOT / "data" / "freshness_manifest.json"
CLASS_OUT = ROOT / "data" / "manifest_backfill_class.json"

DERIVED_HINTS = (
    "score", "scores", "state", "phase", "signal", "status", "stage", "level", "light",
    "assessment", "bias", "range", "rank", "percentile", "threshold", "desc", "note",
    "label", "name", "unit", "change", "trend", "direction", "position",
)


def _load(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def deep_get(doc, path: str):
    """点路径取值；`[]` 视为「取列表首元素」（与 manifest_diff 的口径一致）。"""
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
            if not cur:
                return _MISSING
            cur = cur[0]
            if isinstance(cur, dict):
                if seg not in cur:
                    return _MISSING
                cur = cur[seg]
            else:
                return _MISSING
        else:
            return _MISSING
    return cur


class _Missing:
    def __repr__(self):
        return "<missing>"


_MISSING = _Missing()


def _is_series(node) -> bool:
    return isinstance(node, list) and len(node) >= 2 and all(
        isinstance(x, dict) and ("date" in x or "period" in x) for x in node[:3])


FREQ_THRESH = {
    "daily": {"fresh_max_trading_days": 5, "watch_max_trading_days": 10},
    "weekly": {"fresh_max_trading_days": 10, "watch_max_trading_days": 20},
    "monthly": {"fresh_max_days": 45, "watch_max_days": 75},
    "quarterly": {"fresh_max_days": 110, "watch_max_days": 145},
}


def _freq_of(history: list) -> str:
    ds = []
    for x in history[-13:]:
        raw = x.get("date") if isinstance(x, dict) else x
        txt = str(raw).strip()
        m = re.match(r"^(\d{4})\s*Q([1-4])$", txt, re.I)
        if m:  # 季度标签 2026Q3 → 季末月
            ds.append(dt.date(int(m.group(1)), int(m.group(2)) * 3, 1))
            continue
        try:
            ds.append(dt.date.fromisoformat(txt[:10]))
        except Exception:
            m2 = re.match(r"^(\d{4})-(\d{1,2})$", txt)
            if m2:
                ds.append(dt.date(int(m2.group(1)), int(m2.group(2)), 1))
            continue
    if len(ds) < 3:
        return "monthly"
    gaps = [(ds[i + 1] - ds[i]).days for i in range(len(ds) - 1)]
    gaps = [g for g in gaps if g > 0]
    if not gaps:
        return "monthly"
    g = statistics.median(gaps)
    if g <= 4:
        return "daily"
    if g <= 12:
        return "weekly"
    if g <= 45:
        return "monthly"
    if g <= 100:
        return "quarterly"
    return "monthly"


def classify_item(item: dict) -> dict:
    """对一条待补登记项做分类；返回 {class, reason, manifest_entry?}。"""
    kind = item.get("kind")
    if kind == "policy":
        return {"class": "policy", "reason": "评分代码硬编码的指标 id（非数据路径），需人工判定是否仍有数据源"}
    src = item.get("source") or ""
    path = item.get("path") or ""
    f = ROOT / src
    if not f.exists():
        return {"class": "missing", "reason": f"读取的文件不存在（静默错误读取）：{src}"}
    doc = _load(f)
    if doc is None:
        return {"class": "missing", "reason": f"文件无法解析为 JSON：{src}"}
    # 1) 路径本身就是 history 列表
    node = deep_get(doc, path)
    base_path = path
    if node is _MISSING:
        return {"class": "derived", "reason": "路径在文件中不可达（脚本用了默认值兜底），非数据依赖"}
    if path.endswith(".history") or path.endswith("history[]"):
        base_path = path.split(".history")[0]
        node = deep_get(doc, base_path)
    # 2) 向上找最近的带 history 的节点
    segs = path.replace("[]", "").split(".")
    cand = None
    for k in range(len(segs), 0, -1):
        p = ".".join(segs[:k])
        n = deep_get(doc, p)
        if isinstance(n, dict) and _is_series(n.get("history")):
            cand = (p, n, False)
            break
        if isinstance(n, list) and _is_series(n):   # 节点本身就是点列表（prices.gold）
            cand = (p, {"history": n}, True)
            break
    if cand is None:
        leaf = segs[-1].lower()
        hint = "派生字段" if any(h in leaf for h in DERIVED_HINTS) else "非序列字段（无 history）"
        return {"class": "derived", "reason": f"{hint}：{path}"}
    np, nd, direct = cand
    # [2026-12-04] 父节点是活序列，但读取的是**由该序列现算的派生字段**（percentile 分位带、
    # 状态灯、评分…）→ 归 derived，不登记成监测序列。
    # 反例：interest_to_revenue.percentile.current_rank 被向上归到 interest_to_revenue 的
    # history，判成 series 并进「真指标欠账」台账挂了很久——它不是上游数据依赖，
    # 没有「发布延迟」概念，登记进 freshness 只会造幻影断更。
    _rest = segs[len(np.split(".")):] if np else []
    if _rest and any(h in _rest[-1].lower() for h in DERIVED_HINTS):
        return {"class": "derived",
                "reason": f"父序列 {np} 的派生展示字段（现算，无上游延迟）：{path}"}
    # 回退/存档子分支（cn/us/legacy/archive）：父节点自带活 history 时，子分支只是历史存档，
    # 或「顶层 history 缺失才迁移」的回退源（update_json.py 的 credit_spread_ig.us /
    # realized_volatility.us / cn_real_rate.cn 即此类）→ 不单独登记为监测序列，否则活序列在父节点、
    # 子分支永远停在冻结点，会被误判成断更（2026-12-03 三条假断更即此因）。
    _np_node = np[:-len(".history")] if np.endswith(".history") else np
    if _np_node.rsplit(".", 1)[-1].lower() in ("cn", "us", "legacy", "archive"):
        parent = _np_node.rsplit(".", 1)[0]
        pn = deep_get(doc, parent)
        if isinstance(pn, dict) and _is_series(pn.get("history")):
            return {"class": "fallback",
                    "reason": f"回退/存档子分支：父节点 {parent} 自带活 history "
                              f"{len(pn.get('history'))} 点，子分支仅作历史存档或顶层缺失时的迁移源，不单独登记"}
    hist = nd.get("history") or []
    if direct:  # 路径本身就是序列
        history_path = date_path = value_path = np
    else:
        history_path = f"{np}.history"
        if isinstance(nd.get("current"), (int, float)):
            value_path = f"{np}.current"
        elif isinstance(nd.get("value"), (int, float)):
            value_path = f"{np}.value"
        else:
            value_path = history_path
        date_path = f"{np}.as_of" if nd.get("as_of") else history_path
    iid = "_".join([x for x in np.split(".") if x not in ("indicators", "history", "cycle_layers")][-3:])
    iid = iid.replace("[]", "") or "series"
    return {"class": "series", "reason": f"节点带 history {len(hist)} 点", "manifest_entry": {
        "id": iid,
        "file": src,
        "date_path": date_path,
        "value_path": value_path,
        "history_path": history_path,
        "freq": _freq_of(hist),
        "calendar": "CN" if ("cn" in np.lower() or "china" in src) else "US",
        "lag_days": 1,
        **FREQ_THRESH[_freq_of(hist)],
        "history_count_tolerance": 0.05,
        "critical": False,
        "severity_on_gap": "warn",
        "status": "active",
        "note": f"[auto-backfill 2026-12-03] 由 backfill_manifest.py 从 {item.get('where', '')} 的读取路径 "
                f"{np} 推导（history {len(hist)} 点）；阈值取保守默认值，需人工复核后收紧。",
    }}


def run(apply: bool = False, report: Path | None = None) -> dict:
    bf = _load(BACKFILL) or {}
    items = bf.get("items") or []
    if not items:
        print(f"[FAIL] 无待补登记基线：{BACKFILL}")
        return {"ok": False}
    rows = []
    for it in items:
        c = classify_item(it)
        rows.append({**{k: it.get(k) for k in ("kind", "source", "path", "id", "where")}, **c})
    buckets = {}
    for r in rows:
        buckets.setdefault(r["class"], []).append(r)
    man = _load(MANIFEST) or {"version": 1, "updated": "", "calendar": "CN", "items": []}
    have = {i.get("id") for i in man.get("items", [])}
    new_entries, seen = [], set()
    for r in buckets.get("series", []):
        e = r.get("manifest_entry")
        if not e:
            continue
        node = e["history_path"][:-len(".history")] if e["history_path"].endswith(".history") else e["history_path"]
        node = node.replace(".history", "")
        if node in seen or e["id"] in have:   # 同一节点被多处读取 → 只登记一次
            continue
        seen.add(node)
        new_entries.append(e)
    print("== 78 条待补登记分类（第 5 项口径：只补真指标）==")
    for k in ("series", "derived", "policy", "fallback", "missing"):
        print(f"  {k:8s} {len(buckets.get(k, [])):3d} 条")
    for r in buckets.get("missing", []):
        print(f"  [MISSING] {r['source']} :: {r['path']} ← {r['reason']}")
    print(f"== 可并入 freshness_manifest 的 series 条目：{len(new_entries)} 条 ==")
    for e in new_entries:
        print(f"  + {e['id']:34s} {e['file']:34s} {e['value_path']:60s} {e['freq']}")
    if apply and new_entries:
        man.setdefault("items", []).extend(new_entries)
        man["updated"] = dt.date.today().isoformat()
        MANIFEST.write_text(json.dumps(man, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[APPLY] 已写入 {MANIFEST.relative_to(ROOT)}，现共 {len(man['items'])} 条")
    CLASS_OUT.write_text(json.dumps({
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "total": len(rows),
        "counts": {k: len(v) for k, v in buckets.items()},
        "rows": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] 分类结果 → {CLASS_OUT.relative_to(ROOT)}")
    if report:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(_render_md(buckets, len(rows), new_entries), encoding="utf-8")
        print(f"[OK] 人读清单 → {report}")
    return {"ok": True, "counts": {k: len(v) for k, v in buckets.items()},
            "new_entries": len(new_entries)}


def _render_md(buckets: dict, total: int, new_entries: list) -> str:
    L = ["# manifest 补登记清单（78 条 → 分类收敛）", "",
         f"生成：{dt.date.today().isoformat()}　来源：`data/manifest_backfill_list.json`（{total} 条）", "",
         "口径：**只把带 history 序列的真指标登记进 freshness_manifest**；派生字段/硬编码 id 不进 manifest。", "",
         "## 汇总", "", "| 类 | 条数 | 处置 |", "| --- | --- | --- |",
         f"| series（真指标序列） | {len(buckets.get('series', []))} | 登记进 freshness_manifest（critical=false/warn，阈值待复核） |",
         f"| derived（派生字段） | {len(buckets.get('derived', []))} | info，不登记（读的是自己算出来的分数/状态，无发布延迟概念） |",
         f"| policy（硬编码 id） | {len(buckets.get('policy', []))} | info，需人工判定是否仍有数据源 |",
         f"| fallback（回退/存档子分支） | {len(buckets.get('fallback', []))} | 不登记（父节点活 history 已覆盖；子分支冻结点会被误判断更） |",
         f"| missing（读不存在的文件） | {len(buckets.get('missing', []))} | **FAIL，静默错误读取，必须修** |", ""]
    if buckets.get("missing"):
        L += ["## missing：静默错误读取（优先修）", ""]
        for r in buckets["missing"]:
            L.append(f"- `{r['source']}` :: `{r['path']}` ← {r['reason']}（{r.get('where')}）")
        L.append("")
    if new_entries:
        L += ["## series：已登记条目", "", "| id | file | value_path | freq |", "| --- | --- | --- | --- |"]
        for e in new_entries:
            L.append(f"| `{e['id']}` | `{e['file']}` | `{e['value_path']}` | {e['freq']} |")
        L.append("")
    if buckets.get("derived"):
        L += ["## derived：派生字段（不登记，仅备案）", ""]
        for r in buckets["derived"]:
            L.append(f"- `{r['source']}` :: `{r['path']}` ← {r['reason']}")
        L.append("")
    if buckets.get("fallback"):
        L += ["## fallback：回退/存档子分支（不登记）", ""]
        for r in buckets["fallback"]:
            L.append(f"- `{r['source']}` :: `{r['path']}` ← {r['reason']}")
        L.append("")
    if buckets.get("policy"):
        L += ["## policy：评分代码硬编码 id（需人工判定）", ""]
        for r in buckets["policy"]:
            L.append(f"- `{r.get('id')}`（{r.get('where')}）")
        L.append("")
    return "\n".join(L)


def _selftest() -> int:
    import tempfile
    global ROOT
    ok = 0
    total = 0
    tmp = Path(tempfile.mkdtemp())
    (tmp / "d").mkdir()
    (tmp / "d" / "s.json").write_text(json.dumps({
        "ind": {"x": {"current": 1.2, "history": [
            {"date": "2026-09-01", "value": 1.1}, {"date": "2026-10-01", "value": 1.15},
            {"date": "2026-11-01", "value": 1.2}]}},
        "score": 55, "state": "up", "nested": {"scores": [1, 2, 3]},
    }), encoding="utf-8")
    old = ROOT
    ROOT = tmp

    def case(name, item, want):
        nonlocal ok, total
        total += 1
        got = classify_item(item)["class"]
        if got == want:
            ok += 1
            print(f"  PASS {name}: {got}")
        else:
            print(f"  FAIL {name}: 期望 {want} 得到 {got}")

    case("history 节点 → series", {"kind": "read", "source": "d/s.json", "path": "ind.x.current"}, "series")
    case("history 列表本身 → series", {"kind": "read", "source": "d/s.json", "path": "ind.x.history"}, "series")
    case("history 子键 → series", {"kind": "read", "source": "d/s.json", "path": "ind.x.history[].value"}, "series")
    case("overall score → derived", {"kind": "read", "source": "d/s.json", "path": "score"}, "derived")
    case("state 文本 → derived", {"kind": "read", "source": "d/s.json", "path": "state"}, "derived")
    case("不可达路径 → derived", {"kind": "read", "source": "d/s.json", "path": "nope.x"}, "derived")
    case("文件不存在 → missing", {"kind": "read", "source": "d/none.json", "path": "x"}, "missing")
    case("policy → policy", {"kind": "policy", "id": "bill_rate"}, "policy")
    # 回退/存档子分支：父节点有活 history → 子分支不登记（否则冻结点被误判成断更）
    (tmp / "d" / "f.json").write_text(json.dumps({
        "ind": {
            "y": {"current": 0.96, "history": [
                {"date": "2026-11-27", "value": 0.97}, {"date": "2026-11-30", "value": 0.96}],
                "us": {"current": 0.85, "history": [
                    {"date": "2026-09-01", "value": 3.57}, {"date": "2026-09-02", "value": 3.5722}]}},
            "z": {"us": {"current": 1.0, "history": [
                {"date": "2026-09-01", "value": 1.0}, {"date": "2026-09-02", "value": 1.1}]}},
        }}), encoding="utf-8")
    case("父节点有活 history + us 存档 → fallback",
         {"kind": "read", "source": "d/f.json", "path": "ind.y.us.history"}, "fallback")
    case("父节点无 history、us 是唯一源 → series",
         {"kind": "read", "source": "d/f.json", "path": "ind.z.us.history"}, "series")
    ROOT = old
    # freq 推导
    total += 1
    if _freq_of([{"date": f"2026-{m:02d}-01", "value": 1} for m in range(1, 7)]) == "monthly":
        ok += 1
        print("  PASS freq 月频推导")
    else:
        print("  FAIL freq 月频推导")
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="manifest 补登记（只补真指标）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--report", default=None)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    r = run(apply=a.apply, report=Path(a.report) if a.report else None)
    return 0 if r.get("ok") else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[backfill_manifest] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
