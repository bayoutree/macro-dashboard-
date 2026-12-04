#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""派生/上游序列「全量重算比对」门禁（G31，CIO 2026-12-04 裁定）

## 为什么需要这道门禁

`realized_volatility` 的旧序列错了几年没人发现：面板 2026-03 显示 31%，真实 14%，
差一倍多——**让风险看起来是实际的两倍**。它躲过了所有既有门禁，因为：

  · `freshness_gate` 只看末点新旧 → 序列每天都有新点，永远「新鲜」
  · `history_guard` 只看点数只增不减 → 一天 append 一个，很健康
  · `jump_gate` 相对阈值 → 31 本身平稳爬升，没有断崖
  · 值域校验 → 31 完全落在 0–150% 的合法区间

它唯一的病是：**它是「只 append」维护的派生量**。某天漏采、某天换了窗口长度、
某天源数据修订，错值就留在序列里，然后一路走下去。这类错误不会报警，只会悄悄变形。

CIO 的裁定：滚动累积的派生序列，必须定期全量重算并比对，不能只 append；
比对超阈值就整段替换并留痕。本脚本就是这条裁定的机器化落地。

## 判据（四类，都要报）

  · `mean_abs` / `max_abs`：重叠日期的平均/最大绝对差 —— 抓「值算错了」
  · `store_only`：存量有、重算没有的日期 —— 抓「不可复现点」（插值残留、源已撤回）
  · `src_only`：重算有、存量没有的日期 —— 抓「漏采」（append 逻辑漏了某天）
  · `stale`：上次审计距今天数 > interval_days —— 抓「这道门禁自己停了」

`store_only` 默认零容忍（比例 > 0 即 FAIL），因为「源里没有的点」等于不可复现，
而不可复现的点会永久污染分位分母。确需保留的（如台账里裁决保留的）走
`known_store_only` 限期登记，到期未裁决 → FAIL（G19：台账必须有期限，不得继承）。

## 用法

    python3 tools/healthcheck/derived_recompute_check.py            # 全量比对（CI 用）
    python3 tools/healthcheck/derived_recompute_check.py --json out.json
    python3 tools/healthcheck/derived_recompute_check.py --selftest

退出码：0 = 全 PASS/WARN；1 = 有 FAIL。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REGISTRY = ROOT / "data" / "derived_series_registry.json"
REPORT = ROOT / "data" / "derived_recompute_report.json"

_MISSING = object()


def _load(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def deep_get(doc, path: str):
    cur = doc
    for seg in (path or "").split("."):
        if not seg:
            continue
        if isinstance(cur, dict):
            if seg not in cur:
                return _MISSING
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return _MISSING
    return cur


def points_of(node) -> list:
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
        out.append((str(d)[:10], float(v)))
    out.sort(key=lambda t: t[0])
    return out


def recompute(kind: str, src: list, params: dict) -> list:
    """按 kind 从源序列重算。返回 [(date, value)]。"""
    if kind == "identity":
        return list(src)
    if kind == "rolling_vol":
        n = int(params.get("n") or 20)
        ann = float(params.get("annualize") or 252)
        ddof = int(params.get("ddof") or 1)
        out = []
        for i in range(n, len(src)):
            rets = [math.log(src[j][1] / src[j - 1][1]) for j in range(i - n + 1, i + 1)]
            mu = sum(rets) / n
            var = sum((r - mu) ** 2 for r in rets) / (n - ddof)
            out.append((src[i][0], round(math.sqrt(var * ann) * 100, 2)))
        return out
    raise ValueError(f"未知 kind：{kind}")


def check_item(item: dict, root: Path, today: dt.date, defaults: dict) -> dict:
    ident = item.get("id") or item.get("label") or "?"
    rec = {"id": ident, "label": item.get("label") or ident, "kind": item.get("kind")}
    store = points_of(deep_get(_load(root / (item.get("file") or ""), {}) or {},
                               item.get("path") or ""))
    src = points_of(deep_get(_load(root / ((item.get("source") or {}).get("file") or ""), {}) or {},
                             (item.get("source") or {}).get("path") or ""))
    rec["stored_n"], rec["source_n"] = len(store), len(src)
    if len(store) < 2 or len(src) < 2:
        rec.update(status="FAIL", why=f"序列不可用（存量 {len(store)} 点 / 源 {len(src)} 点）")
        return rec
    try:
        exp = recompute(item.get("kind") or "identity", src, item.get("params") or {})
    except Exception as exc:
        rec.update(status="FAIL", why=f"重算失败：{exc}")
        return rec
    exp_map = dict(exp)
    sto_map = dict(store)
    overlap = sorted(set(sto_map) & set(exp_map))
    store_only = sorted(set(sto_map) - set(exp_map))
    src_only = sorted(set(exp_map) - set(sto_map))
    # 滚动窗口源（FRED 对 ICE BofA 只免费给约 3 年、SP500 约 10 年）：窗口每天前移，最老的点掉出去。
    # 这类点**必须保留**——存量是它唯一的存档，删了就永久没了。所以「源里没有」有两种相反成因，
    # 混成一个数就会做出相反的决定（我上一轮就是这么把 19 个真实点判成插值残留的）：
    #   · aged_out：早于源窗口起点 → 滚动滑出，正常，保留，只核对滑出速度
    #   · orphan  ：在源窗口**内部**却对不上 → 插值/伪造，零容忍
    _src_first = min(exp_map) if exp_map else ""
    aged_out, orphan = [], []
    for _d in store_only:
        (aged_out if (_src_first and _d < _src_first) else orphan).append(_d)
    store_only = orphan
    # 尾补点：源落后 1 个交易日时由次级源补的最后一天，是**合法**的存量超出，不是不可复现点。
    # 单独计数并写进报告，别让它和「插值残留」混在一个数里——两者的处置完全相反。
    _src_last = max(exp_map) if exp_map else ""
    _tail_days = int(item.get("tail_fill_days", defaults.get("tail_fill_days", 5)))
    tail_fill = []
    if _src_last:
        _lim = dt.date.fromisoformat(_src_last) + dt.timedelta(days=_tail_days)
        tail_fill = [d for d in store_only if d > _src_last and dt.date.fromisoformat(d) <= _lim]
        store_only = [d for d in store_only if d not in tail_fill]
    diffs = [abs(sto_map[d] - exp_map[d]) for d in overlap]
    rec.update({
        "overlap_n": len(overlap),
        "store_only_n": len(store_only),
        "store_only_sample": store_only[:10],
        "tail_fill_n": len(tail_fill),
        "tail_fill_sample": tail_fill[:5],
        "aged_out_n": len(aged_out),
        "aged_out_sample": aged_out[:5],
        "source_first": _src_first,
        "source_window": item.get("source_window") or "full",
        "src_only_n": len(src_only),
        "src_only_sample": src_only[:10],
        "mean_abs": round(statistics.fmean(diffs), 4) if diffs else None,
        "max_abs": round(max(diffs), 4) if diffs else None,
        "max_abs_date": (overlap[diffs.index(max(diffs))] if diffs else None),
    })
    mean_tol = float(item.get("mean_abs_tol", defaults.get("mean_abs_tol", 0.005)))
    max_tol = float(item.get("max_abs_tol", defaults.get("max_abs_tol", 0.05)))
    so_max = float(item.get("store_only_max_ratio", defaults.get("store_only_max_ratio", 0.0)))
    so_ratio = len(store_only) / max(len(store), 1)

    fails, warns, notes = [], [], []
    if rec["mean_abs"] is not None and rec["mean_abs"] > mean_tol:
        fails.append(f"平均绝对差 {rec['mean_abs']} > 阈值 {mean_tol}（{len(overlap)} 个重叠日）")
    if rec["max_abs"] is not None and rec["max_abs"] > max_tol:
        fails.append(f"最大绝对差 {rec['max_abs']} > 阈值 {max_tol}（{rec['max_abs_date']}）")
    if so_ratio > so_max:
        known = item.get("known_store_only") or {}
        _until = str(known.get("until") or "")[:10]
        if known and _until and _until >= today.isoformat() \
                and len(store_only) <= int(known.get("count") or 0):
            warns.append(f"不可复现点 {len(store_only)} 个（{store_only[0]}~{store_only[-1]}），"
                         f"已限期登记至 {_until}：{known.get('note') or ''}")
        else:
            _why = (f"不可复现点 {len(store_only)} 个（{store_only[0]}~{store_only[-1]}）"
                    f"超出登记范围或登记已到期")
            fails.append(_why)
    if aged_out:
        notes.append(f"滚动滑出 {len(aged_out)} 点（{aged_out[0]}~{aged_out[-1]}，早于源起点 {_src_first}）："
                     f"源是滚动窗口，存量是它们唯一的存档，保留")
    if tail_fill:
        notes.append(f"尾补 {len(tail_fill)} 点（{tail_fill[0]}~{tail_fill[-1]}）："
                     f"源止于 {_src_last}，由次级源补尾，属合法超出")
    if src_only:
        # 源有新点、存量没有：append 漏采。当天最后一点通常是 FRED 未落库，允许 1 点。
        if len(src_only) > 1:
            fails.append(f"漏采 {len(src_only)} 个日期（{src_only[0]}~{src_only[-1]}）")
        else:
            notes.append(f"源多 1 点（{src_only[0]}），按 FRED 落库延迟容忍")
    rec["status"] = "FAIL" if fails else ("WARN" if warns else "PASS")
    rec["why"] = "；".join(fails + warns + notes) or "全量重算与存量一致"
    return rec


def check_staleness(report: dict, items: list, today: dt.date, defaults: dict) -> list:
    """门禁自己停了也是问题：上次审计距今超 interval_days → 报。"""
    last = str((report or {}).get("last_run") or "")[:10]
    out = []
    for it in items:
        iv = int(it.get("interval_days", defaults.get("interval_days", 90)))
        if not last:
            out.append({"id": it.get("id"), "why": "无上次审计记录（首次运行，不计 FAIL）",
                        "stale": False})
            continue
        gap = (today - dt.date.fromisoformat(last)).days
        out.append({"id": it.get("id"), "last_run": last, "gap_days": gap,
                    "interval_days": iv, "stale": gap > iv})
    return out


def run(registry_path: Path = REGISTRY, root: Path = ROOT, report_path: Path = REPORT,
        today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    reg = _load(registry_path, {}) or {}
    defaults = reg.get("defaults") or {}
    items = [x for x in (reg.get("items") or []) if isinstance(x, dict)]
    prev = _load(report_path, {}) or {}
    results = [check_item(it, root, today, defaults) for it in items]
    # 滚动窗口源的滑出速度核对：正常一个交易日滑出 1 点（周末/长假 0 点）。
    # 一次滑出 5+ 点说明要么换源、要么有人往头部手工回填（回填会把真实点挤到「更早」的位置）。
    _prev_n = {x.get("id"): x.get("aged_out_n") for x in (prev.get("items") or []) if isinstance(x, dict)}
    for r in results:
        pn = _prev_n.get(r["id"])
        if r.get("aged_out_n") is None or pn is None:
            continue
        d = r["aged_out_n"] - pn
        lim = int(next((i.get("aged_out_max_jump", defaults.get("aged_out_max_jump", 3))
                        for i in items if i.get("id") == r["id"]), 3))
        r["aged_out_delta"] = d
        if d > lim:
            r["status"] = "WARN" if r["status"] == "PASS" else r["status"]
            r["why"] = (r["why"] + "；" if r["why"] else "") + \
                f"⚠ 头部一次滑出 {d} 点（上次 {pn} → 本次 {r['aged_out_n']}，上限 {lim}/次），" \
                f"疑换源或手工回填头部，需人工核" 
    stale = check_staleness(prev, items, today, defaults)
    stale_bad = [s for s in stale if s.get("stale")]
    out = {
        "schema": "derived_recompute_report/v1",
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "last_run": today.isoformat(),
        "items": results,
        "staleness": stale,
        "summary": {
            "total": len(results),
            "pass": sum(1 for r in results if r["status"] == "PASS"),
            "warn": sum(1 for r in results if r["status"] == "WARN"),
            "fail": sum(1 for r in results if r["status"] == "FAIL"),
        },
        "verdict": "FAIL" if (any(r["status"] == "FAIL" for r in results) or stale_bad) else "PASS",
    }
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[G31] 报告写入失败：{exc}", file=sys.stderr)
    return out


def _selftest() -> int:
    import tempfile
    ok = total = 0
    tmp = Path(tempfile.mkdtemp())
    (tmp / "data").mkdir()
    src = [{"date": f"2026-01-{d:02d}", "value": 100.0 + d} for d in range(1, 11)]
    (tmp / "data" / "src.json").write_text(json.dumps({"s": src}), encoding="utf-8")
    # 一致：identity 逐点相同
    same = [{"date": x["date"], "value": x["value"]} for x in src]
    (tmp / "data" / "same.json").write_text(json.dumps({"h": same}), encoding="utf-8")
    # 有偏差：一天错 1.0
    off = [dict(x) for x in same]
    off[3]["value"] = off[3]["value"] + 1.0
    (tmp / "data" / "off.json").write_text(json.dumps({"h": off}), encoding="utf-8")
    # 不可复现点：存量多一天源里没有
    extra = [dict(x) for x in same] + [{"date": "2026-01-11", "value": 1.0}]
    (tmp / "data" / "extra.json").write_text(json.dumps({"h": extra}), encoding="utf-8")

    def case(name, path, want, tail=0):
        nonlocal ok, total
        total += 1
        reg = {"items": [{"id": "t", "file": "data/" + path, "path": "h",
                          "kind": "identity", "tail_fill_days": tail,
                          "source": {"file": "data/src.json", "path": "s"},
                          "mean_abs_tol": 0.5, "max_abs_tol": 2.0}]}
        rp = tmp / "data" / "reg.json"
        rp.write_text(json.dumps(reg), encoding="utf-8")
        out = run(rp, tmp, tmp / "data" / "rep.json", dt.date(2026, 6, 1))
        got = out["items"][0]["status"]
        if got == want:
            ok += 1
            print(f"  PASS {name}: {got}")
        else:
            print(f"  FAIL {name}: 期望 {want} 得到 {got}（{out['items'][0]['why']}）")

    case("逐点一致 → PASS", "same.json", "PASS")
    case("单点偏 1.0 → PASS（阈值内）", "off.json", "PASS")
    case("存量多 1 天源里没有（不容忍尾补）→ FAIL（不可复现点）", "extra.json", "FAIL")
    case("同一条但允许尾补 5 天 → PASS（尾补是合法超出）", "extra.json", "PASS", tail=5)

    # rolling_vol 自检：常数价格 → 0 波动
    flat = [{"date": f"2026-02-{d:02d}", "value": 100.0} for d in range(1, 26)]
    (tmp / "data" / "flat.json").write_text(json.dumps({"s": flat}), encoding="utf-8")
    (tmp / "data" / "vol.json").write_text(json.dumps({"h": [
        {"date": f"2026-02-{d:02d}", "value": 0.0} for d in range(21, 26)]}), encoding="utf-8")
    total += 1
    reg = {"items": [{"id": "v", "file": "data/vol.json", "path": "h", "kind": "rolling_vol",
                      "params": {"n": 20}, "source": {"file": "data/flat.json", "path": "s"},
                      "mean_abs_tol": 0.5}]}
    rp = tmp / "data" / "reg2.json"
    rp.write_text(json.dumps(reg), encoding="utf-8")
    out = run(rp, tmp, tmp / "data" / "rep2.json", dt.date(2026, 6, 1))
    if out["items"][0]["status"] == "PASS":
        ok += 1
        print("  PASS 常数价格 → 重算 0 波动，与存量一致")
    else:
        print(f"  FAIL rolling_vol: {out['items'][0]['why']}")
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return _selftest()
    r = run()
    if a.json:
        Path(a.json).write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    if not a.quiet:
        for it in r["items"]:
            mark = {"PASS": "✅", "WARN": "⚠", "FAIL": "❌"}[it["status"]]
            print(f"{mark} {it['id']}：存量{it['stored_n']}/源{it['source_n']}，"
                  f"重叠{it.get('overlap_n')}，均差{it.get('mean_abs')}，"
                  f"最大差{it.get('max_abs')}（{it.get('max_abs_date')}），"
                  f"不可复现{it.get('store_only_n')}，漏采{it.get('src_only_n')}")
            print(f"   → {it['why']}")
        for s in r["staleness"]:
            if s.get("stale"):
                print(f"❌ 审计停摆：{s['id']} 上次 {s['last_run']}，已 {s['gap_days']} 天"
                      f"（上限 {s['interval_days']}）")
        print(f"[G31] {r['verdict']}（{r['summary']}）")
    return 0 if r["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
