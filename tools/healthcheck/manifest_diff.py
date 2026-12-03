#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manifest 双向差集 v2（第 2 项 + 第 3.5 项扩围返工）

输入：data/code_refs.json（第 1 项产物，已扩到全仓读 data 的 .py）+ data/freshness_manifest.json
输出：data/manifest_code_diff.json + 控制台摘要

四类判定：
  FAIL  unregistered      代码读了、manifest 没登记 —— 门禁看不见的字段
  FAIL  policy_unregistered  代码里的硬编码指标清单（FREQUENCY_POLICY 等）引用了 manifest 没有的 id
  FAIL  path_mismatch     登记路径与代码读取路径不匹配（疑似盯错文件）—— 旧版把这类洗成 NA
  WARN  registered_not_read  文件被读、但这条路径没被读
  NA    true_consumer     真·前端/采集器消费，构建链不读（保留 NA，但列明谁在读）

覆盖度：scanned_files 全量 + 每文件读到的数据文件数（scanned_detail）。

退出码：0=无 FAIL；1=有 FAIL。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REFS = os.path.join(ROOT, "data", "code_refs.json")
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")
OUT = os.path.join(ROOT, "data", "manifest_code_diff.json")

STRUCTURAL = {"name", "label", "desc", "description", "unit", "color", "weight",
              "display", "title", "note", "notes", "_meta", "meta", "board", "file", "icon"}
# 需要单独交代覆盖情况的重点真源
FOCUS = [("dr007", "dr007"), ("ust_2y", "treasury_2y"), ("gdp", "gdp"), ("cpi", "cpi")]
# 代码里的历史别名 → manifest 规范 id（build_five_layer 用 ust_2y，manifest 用 treasury_2y）
ALIAS = {"ust_2y": "treasury_2y", "ust_10y": "treasury_10y",
         "cn_10y_yield": "treasury_10y", "cn_2y_yield": "treasury_2y"}
# 这些是 manifest 自身的结构键，不是指标 id
# 治理/门禁自身的登记文件，读它们不属于「指标字段漏登记」
GOVERNANCE = {"data/freshness_manifest.json", "data/source_registry.json",
              "data/file_tiers.json", "data/render_registry.json",
              "data/cross_file_consistency.json", "data/source_used_audit.json"}
RESERVED = {"file", "date_path", "value_path", "freq", "lag_days", "critical", "severity_on_gap",
            "status", "note", "notes", "group", "id", "name", "unit", "history_path", "desc"}

# ② 元数据/内部字段：不是「业务指标节点」，不该进 manifest（CIO 2026-12-03 收敛要求）
META_LEAVES = {"name", "label", "desc", "description", "unit", "color", "weight", "display",
               "title", "note", "notes", "updated_at", "generated_at", "version", "caliber",
               "method", "formula", "tier", "freq", "frequency", "source", "sources",
               "status_note", "history_path", "restored_at", "restored_from", "built_at",
               "data_cutoff_date", "next_assessment_date", "update_time", "as_of_note"}
# ③ 门禁自身的登记表：读它不代表有指标字段依赖
GOV_EXTRA = {"data/ssot_registry.json", "scripts/ssot_registry.json",
             "data/ssot_shadow_report.json", "data/manifest_code_diff.json",
             "data/code_refs.json", "data/phantom_sweep.json", "data/selftest_all.json"}


def rel(p: str) -> str:
    return (p or "").replace("\\", "/").lstrip("./")


def related(a: str, b: str) -> bool:
    # `history[].date` 与 `history` 是同一节点（列表元素取值），去掉 [] 再逐段比，
    # 否则「读自己刚 append 的序列」会被判成未登记（2026-12-03 假欠账 4 条即此因）
    a, b = (a or "").replace("[]", "").strip("."), (b or "").replace("[]", "").strip(".")
    if not a or not b or a == "<root>" or b == "<root>":
        return True
    sa, sb = a.split("."), b.split(".")
    n = min(len(sa), len(sb))
    for i in range(n):
        if sa[i] != sb[i] and "*" not in (sa[i], sb[i]):
            return False
    return True


SUFFIX = ("_yoy", "_value", "_current", "_level", "_pct", "_mom")


def tok_match(a: str, b: str) -> bool:
    """字段名模糊匹配：去掉 _yoy/_value 之类后缀后，相等或互为前缀（≥4 字符）"""
    def strip(x):
        for suf in SUFFIX:
            if x.endswith(suf) and len(x) > len(suf) + 2:
                x = x[: -len(suf)]
        return x
    a, b = strip((a or "").lower()), strip((b or "").lower())
    if not a or not b:
        return False
    return a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)))


COUNTRY_HINT = {"us": "us", "usa": "us", "america": "us", "cn": "cn", "china": "cn"}


def country_of(path: str, file: str = "") -> set:
    """国家域从「路径段 + 文件名」一起看：us_macro.json / china.validation.* 都算线索。"""
    segs = (path or "").split(".") + [x for x in (file or "").replace("/", "_").split("_") if x]
    return {COUNTRY_HINT[x.lower()] for x in segs if x.lower() in COUNTRY_HINT}


def country_conflict(a_path: str, a_file: str, b_path: str, b_file: str) -> bool:
    """登记侧与代码侧国家域不同 → 不是同一指标，别当「盯错文件」。"""
    ca, cb = country_of(a_path, a_file), country_of(b_path, b_file)
    return bool(ca and cb and not (ca & cb))


def field_token(path: str) -> str:
    """rates.yield_2y.value -> yield_2y（取 value/date 前的字段名）"""
    segs = [x for x in (path or "").split(".") if x]
    if segs and segs[-1] in ("value", "date"):
        segs = segs[:-1]
    return segs[-1] if segs else ""


CLASS_FILE = os.path.join(ROOT, "data", "manifest_backfill_class.json")


def load_classes() -> dict:
    """读 backfill_manifest.py 的分类结果（第 5 项口径：只把带 history 的序列算数据依赖）。"""
    try:
        doc = json.load(open(CLASS_FILE, encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for row in doc.get("rows", []):
        src = rel(row.get("source") or "")
        out[(row.get("kind"), src, row.get("path") or row.get("id"))] = row.get("class")
    return out


_ID_INDEX = None


def id_index() -> dict:
    """指标 id → 出现在哪些数据文件（只收键名，深度受限）。用于判「策略引用的 id 到底有没有数据」。"""
    global _ID_INDEX
    if _ID_INDEX is not None:
        return _ID_INDEX
    idx = {}

    def walk(node, src, depth=0):
        if depth > 6:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                idx.setdefault(k, set()).add(src)
                walk(v, src, depth + 1)
        elif isinstance(node, list):
            for x in node[:60]:
                walk(x, src, depth + 1)

    roots = [os.path.join(ROOT, "data"), os.path.join(ROOT, "macro-econ-dashboard", "data")]
    for d in roots:
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(d, fn)
            try:
                if os.path.getsize(fp) > 40 * 1024 * 1024:
                    continue
                walk(json.load(open(fp, encoding="utf-8")),
                     os.path.relpath(fp, ROOT).replace("\\", "/"))
            except Exception:
                continue
    _ID_INDEX = idx
    return idx


def _selftest() -> int:
    """喂坏样自检：真序列未登记必须红，派生字段/已登记序列/死 id 台账必须不红。"""
    import tempfile
    import shutil
    global ROOT, REFS, MANIFEST, OUT
    ok = total = 0
    base = Path(tempfile.mkdtemp())
    try:
        (base / "data").mkdir()
        (base / "data" / "series.json").write_text(json.dumps({
            "ind": {"x": {"current": 1.2, "history": [
                {"date": "2026-09-01", "value": 1.1}, {"date": "2026-10-01", "value": 1.15},
                {"date": "2026-11-01", "value": 1.2}]}}}), encoding="utf-8")
        (base / "data" / "fallback.json").write_text(json.dumps({
            "ind": {"y": {"current": 0.96, "history": [
                {"date": "2026-11-27", "value": 0.97}, {"date": "2026-11-30", "value": 0.96}],
                "us": {"current": 0.85, "history": [
                    {"date": "2026-09-01", "value": 3.57}, {"date": "2026-09-02", "value": 3.5722}]}}}}),
            encoding="utf-8")
        (base / "data" / "derived.json").write_text(json.dumps(
            {"overall_score": 55, "_meta": {"updated_at": "2026-12-01"}, "state": "up"}), encoding="utf-8")
        (base / "data" / "timing_scores.json").write_text(json.dumps(
            {"dimensions": {"sentiment": {"score": 50}}}), encoding="utf-8")
        (base / "data" / "freshness_manifest.json").write_text(json.dumps({"items": [
            {"id": "sent", "file": "data/timing_scores.json", "value_path": "dimensions.sentiment.score",
             "date_path": "dimensions.sentiment.as_of", "status": "active"}]}), encoding="utf-8")
        old = (ROOT, REFS, MANIFEST, OUT, sys.argv)
        ROOT = str(base)
        # backfill_manifest.classify_item 用自己的 ROOT 判「文件是否存在」，夹具里必须一起指过去
        import backfill_manifest as _bf
        _bf_old = _bf.ROOT
        _bf.ROOT = base
        REFS = str(base / "data" / "code_refs.json")
        MANIFEST = str(base / "data" / "freshness_manifest.json")
        OUT = str(base / "data" / "manifest_code_diff.json")

        def case(name, refs, want, dead=None):
            nonlocal ok, total
            total += 1
            json.dump({"refs": refs, "scanned_files": ["scripts/x.py"], "scanned_detail": []},
                      open(REFS, "w", encoding="utf-8"))
            if dead is None:
                try:
                    os.remove(base / "data" / "policy_dead_ids.json")
                except OSError:
                    pass
            else:
                (base / "data" / "policy_dead_ids.json").write_text(json.dumps(
                    {"items": [{"id": x} for x in dead]}), encoding="utf-8")
            sys.argv = ["manifest_diff.py"]
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main()
            if rc == want:
                ok += 1
                print(f"  PASS {name}（exit={rc}）")
            else:
                print(f"  FAIL {name}：期望 exit={want} 实际 {rc}")
                print("    " + buf.getvalue().splitlines()[1] if len(buf.getvalue().splitlines()) > 1 else "")

        def rd(src, path, line=10, cat="prod"):
            return {"file": "scripts/x.py", "source": src, "path": path, "line": line,
                    "kind": "read", "category": cat}

        case("新序列节点未登记 → 阻断", [rd("data/series.json", "ind.x.current")], 1)
        case("回退/存档子分支 us.history（父节点有活 history）→ 不阻断",
             [rd("data/fallback.json", "ind.y.us.history")], 0)
        case("派生字段 overall_score → 不阻断", [rd("data/derived.json", "overall_score")], 0)
        case("元数据 _meta.updated_at → 不阻断", [rd("data/derived.json", "_meta.updated_at")], 0)
        case("读不存在的文件 → 阻断", [rd("data/none.json", "x")], 1)
        case("死 id 未登记 → 阻断", [{"file": "scripts/x.py", "source": "<policy:P>", "path": "ghost_id",
                                    "line": 3, "kind": "policy", "category": "prod"}], 1)
        case("死 id 已在台账 → 不阻断", [{"file": "scripts/x.py", "source": "<policy:P>", "path": "ghost_id",
                                      "line": 3, "kind": "policy", "category": "prod"}], 0, dead=["ghost_id"])
        case("维度名当策略 id → 不阻断", [{"file": "scripts/x.py", "source": "<policy:P>", "path": "sentiment",
                                       "line": 4, "kind": "policy", "category": "prod"}], 0)
    finally:
        try:
            ROOT, REFS, MANIFEST, OUT, sys.argv = old
        except NameError:
            pass
        try:
            _bf.ROOT = _bf_old
        except Exception:
            pass
        shutil.rmtree(base, ignore_errors=True)
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main():
    if not os.path.exists(REFS):
        print("❌ 缺少 data/code_refs.json，先跑 code_refs_scan.py")
        return 1
    refs_doc = json.load(open(REFS, encoding="utf-8"))
    man = json.load(open(MANIFEST, encoding="utf-8"))
    items = [i for i in man["items"] if i.get("status") != "deprecated"]
    man_ids = {i["id"] for i in man["items"]}

    refs = refs_doc["refs"]
    reads = [r for r in refs if r["kind"] in ("read", "load")]
    touches = [r for r in refs if r["kind"] == "file_touch"]
    policies = [r for r in refs if r["kind"] == "policy"]
    files_read = {rel(r["source"]) for r in reads} | {rel(r["source"]) for r in touches}
    prod_files_read = {rel(r["source"]) for r in reads + touches if r.get("category") == "prod"}

    paths_by_src = {}
    for r in reads:
        paths_by_src.setdefault(rel(r["source"]), set()).add(r["path"])

    def is_container(r):
        for p in paths_by_src[rel(r["source"])]:
            if p != r["path"] and p.startswith(r["path"] + "."):
                return True
        return False

    # 1) 代码读了但没登记（prod=门禁漏检，必须修；tool=运维脚本读自己的产物，仅列 info）
    uncovered, tool_uncovered = [], []
    for r in reads:
        if is_container(r) or (r["path"].split(".")[-1] in STRUCTURAL):
            continue
        src = rel(r["source"])
        if src in GOVERNANCE | GOV_EXTRA:
            continue
        hit = any(rel(i["file"]) == src and (related(r["path"], i.get("value_path")) or related(r["path"], i.get("date_path")))
                  for i in items)
        if not hit:
            (uncovered if r.get("category") == "prod" else tool_uncovered).append(r)

    # 2) 硬编码指标清单引用了未登记 id
    policy_unreg, policy_naming = [], []

    def norm_id(x):
        return (x or "").lower().replace("_", "")

    man_tokens = {}
    for i in items:
        man_tokens.setdefault(norm_id(field_token(i.get("value_path"))), i["id"])
        man_tokens.setdefault(norm_id(i["id"]), i["id"])
    for r in policies:
        if r["path"] in man_ids or r["path"] in RESERVED:
            continue
        mapped = ALIAS.get(r["path"]) or man_tokens.get(norm_id(r["path"]))
        row = {"id": r["path"], "where": f"{r['file']}:{r['line']}",
               "policy": r["source"].strip("<>")}
        if mapped:
            policy_naming.append({**row, "manifest_id": mapped,
                                  "note": "命名不一致（同一字段在代码清单里用了别名）"})
        else:
            policy_unreg.append(row)

    # 3) 登记了但代码没读：区分「文件被读但路径没读」「文件没被读」
    unread, not_read_at_all, mismatch = [], [], []
    for i in items:
        src = rel(i["file"])
        if src not in prod_files_read:
            not_read_at_all.append(i)
            continue
        hit = any(rel(r["source"]) == src and (related(r["path"], i.get("value_path")) or related(r["path"], i.get("date_path")))
                  for r in reads)
        if not hit:
            tok = field_token(i.get("value_path"))
            alt = []
            if tok:
                for r in reads:
                    segs = (r["path"] or "").split(".")
                    if any(tok_match(tok, sg) for sg in segs) and rel(r["source"]) != src \
                            and not country_conflict(i.get("value_path") or "", i.get("file") or "",
                                                      r["path"] or "", rel(r["source"])):
                        alt.append({"file": rel(r["source"]), "path": r["path"],
                                    "where": f"{r['file']}:{r['line']}"})
            if alt:
                mismatch.append({"id": i["id"], "registered_file": src,
                                 "registered_path": i.get("value_path"),
                                 "verdict": "疑似盯错文件",
                                 "code_file": alt[0]["file"], "code_path": alt[0]["path"],
                                 "code_where": alt[0]["where"], "n_candidates": len(alt)})
            else:
                unread.append({"id": i["id"], "file": src, "value_path": i.get("value_path"),
                               "date_path": i.get("date_path")})

    # 4) NA 拆分：真消费 vs 盯错文件
    na_true = []
    for i in not_read_at_all:
        tok = field_token(i.get("value_path"))
        cands = []
        if tok:
            for r in reads:
                segs = (r["path"] or "").split(".")
                if tok in segs and rel(r["source"]) != rel(i["file"]) \
                        and not country_conflict(i.get("value_path") or "", i.get("file") or "",
                                                  r["path"] or "", rel(r["source"])):
                    cands.append({"file": rel(r["source"]), "path": r["path"],
                                  "where": f"{r['file']}:{r['line']}"})
        base = {"id": i["id"], "registered_file": rel(i["file"]),
                "registered_path": i.get("value_path")}
        if cands:
            # 去重，优先取字段名完全相等的
            exact = [c for c in cands if c["path"].split(".")[-2:-1] == [tok]]
            pick = (exact or cands)[0]
            mismatch.append({**base, "verdict": "疑似盯错文件",
                             "code_file": pick["file"], "code_path": pick["path"],
                             "code_where": pick["where"], "n_candidates": len(cands)})
        else:
            na_true.append({**base,
                            "readers": sorted({r["file"] for r in touches + reads
                                               if rel(r["source"]) == rel(i["file"])})[:5]})

    # 5) 重点真源覆盖
    focus = {}
    for label, mid in FOCUS:
        f = label
        hit_read = [{"file": r["file"], "source": rel(r["source"]), "path": r["path"]}
                    for r in reads if f in (r["path"] or "").split(".")]
        hit_policy = [{"file": r["file"], "line": r["line"], "policy": r["source"]}
                      for r in policies if r["path"] == f]
        focus[label] = {
            "manifest_id": mid,
            "registered": mid in man_ids,
            "read_by_code": bool(hit_read),
            "in_policy_list": bool(hit_policy),
            "reads": hit_read[:5],
            "policy": hit_policy[:5],
            "covered": (mid in man_ids) and (bool(hit_read) or bool(hit_policy)),
        }

    # 6) 三类收敛（CIO 2026-12-03 裁决）：只有「真指标漏登记」进 CI 阻断
    #    ① 真指标漏登记（业务读的指标节点）→ FAIL，阻断
    #    ② 元数据/内部字段（_meta.* / name/unit/desc…）→ info，不阻断
    #    ③ 门禁自身登记表（ssot_registry 等）→ info，不阻断
    def classify_read(r):
        segs = [x for x in (r.get("path") or "").split(".") if x]
        if any(x.startswith("_") or x == "meta" for x in segs):
            return "meta"
        if segs and segs[-1] in META_LEAVES:
            return "meta"
        return "true"

    try:
        dims = set(json.load(open(os.path.join(ROOT, "data", "timing_scores.json"),
                                  encoding="utf-8"))["dimensions"].keys())
    except Exception:
        dims = {"valuation", "liquidity", "equity_bond", "capital_flow", "sentiment",
                "micro_structure", "_style_rotation"}

    cls = load_classes()
    covered_files = {rel(i["file"]) for i in items}

    # 分类结果里没有的新读取路径 → 现场按同一口径分类（backfill_manifest.classify_item），
    # 避免「补登记完一次，明天代码动一行又冒出一批 FAIL」
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from backfill_manifest import classify_item as _classify_item
    except Exception:
        _classify_item = None

    true_reads, meta_reads, derived_reads, broken_reads = [], [], [], []
    for r in uncovered:
        c = cls.get(("read", rel(r["source"]), r["path"]))
        entry = None
        if c is None and _classify_item is not None:
            try:
                cd = _classify_item({"kind": "read", "source": rel(r["source"]), "path": r["path"]})
                c, entry = cd.get("class"), cd.get("manifest_entry")
            except Exception:
                c = None
        if c == "series":
            # 带 history 的序列：只有「节点已在 manifest 里」才算覆盖；否则就是真漏登记（阻断）
            node = (entry or {}).get("history_path", "").replace(".history", "") or r["path"]
            src = rel(r["source"])
            covered = any(rel(i["file"]) == src and (
                related(node, i.get("value_path")) or related(node, i.get("date_path"))
                or related(node, i.get("history_path")) or related(i.get("history_path") or "", node))
                for i in items)
            if covered:
                derived_reads.append({**r, "class": "series", "note": f"序列节点已登记：{node}"})
            else:
                true_reads.append({**r, "class": "series", "note": f"序列节点未登记：{node}"})
        elif c == "derived":
            # 脚本读自己刚算出来的分数/状态：没有「上游发布延迟」概念，登记进 freshness 只会造幻影
            derived_reads.append({**r, "class": c})
        elif c == "fallback":
            # 回退/存档子分支（cn/us/legacy/archive）：父节点自带活 history，子分支只是历史存档或
            # 「顶层缺失才迁移」的回退源 → 不是上游数据依赖，不阻断也不登记（登记了会永久假断更）
            derived_reads.append({**r, "class": c,
                                  "note": "回退/存档子分支，父节点活序列已登记"})
        elif c == "missing":
            broken_reads.append({**r, "class": c, "note": "读的文件不存在（静默错误读取）"})
        elif classify_read(r) == "meta":
            meta_reads.append(r)
        else:
            true_reads.append(r)

    try:
        # 台账 status=retired（CIO 2026-12-03 裁决）：id 保留、不参与门禁、不计 active；
        # 未在台账里的新死 id 仍阻断（清单只减不增）
        dead_reg = {x["id"] for x in json.load(open(os.path.join(ROOT, "data", "policy_dead_ids.json"),
                                                   encoding="utf-8")).get("items", [])}
    except Exception:
        dead_reg = set()

    policy_true, policy_struct, policy_sub, policy_dead = [], [], [], []
    idx = id_index()
    for r in policy_unreg:
        rid = r["id"]
        if rid in dims:
            # 策略清单里混着维度名（capital_flow/liquidity/sentiment…），那是结构键不是指标
            policy_struct.append(r)
        elif rid not in idx:
            if rid in dead_reg:   # 已登记的死 id（台账 data/policy_dead_ids.json）→ info，待接源或删除
                policy_sub.append({**r, "note": "已登记死 id（台账 policy_dead_ids.json，status=retired 保留位），待接源/改名"})
            else:
                policy_dead.append({**r, "note": "代码引用的指标 id 在 data/ 里不存在（死 id）"})
        elif idx.get(rid, set()) & covered_files:
            policy_sub.append({**r, "files": sorted(idx.get(rid, set()))[:3],
                               "note": "该 id 所在文件已有 manifest 条目，属子项级引用"})
        else:
            policy_true.append(r)

    gov_reads = [r for r in reads if rel(r["source"]) in GOVERNANCE | GOV_EXTRA]

    # 基线棘轮：清单里已有的算「已知欠账」（info），只有新增的才阻断。
    # 否则 94 条天天红 = 又变成没人看（CIO 2026-12-03 明确否掉这种做法）。
    baseline_keys = set()
    baseline_path = os.path.join(ROOT, "data", "manifest_backfill_list.json")
    if os.path.exists(baseline_path) and "--reset-baseline" not in sys.argv:
        try:
            for it in json.load(open(baseline_path, encoding="utf-8")).get("items", []):
                baseline_keys.add((it.get("kind"), it.get("source"), it.get("path") or it.get("id")))
        except Exception:
            baseline_keys = set()
    if "--reset-baseline" in sys.argv:
        baseline_keys = set()

    def _key_read(r):
        return ("read", rel(r["source"]), r["path"])

    def _key_policy(r):
        return ("policy", None, r["id"])

    new_reads = [r for r in true_reads if _key_read(r) not in baseline_keys]
    new_policy = [r for r in policy_true if _key_policy(r) not in baseline_keys]
    known = len(true_reads) - len(new_reads) + len(policy_true) - len(new_policy)
    # 分类后仍必须修的两类（不受棘轮豁免）：读不存在的文件、策略引用死 id
    fail_broken = len(broken_reads) + len(policy_dead)
    fail_true = len(new_reads) + len(new_policy) + len(mismatch) + fail_broken
    fail_total = fail_true

    # ① 超过 20 条说明 manifest 覆盖度本身有问题 → 单列补登记清单
    backfill = {"generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                "total": len(true_reads) + len(policy_true),
                "by_source": {}, "items": []}
    for r in true_reads:
        src = rel(r["source"])
        backfill["by_source"].setdefault(src, []).append(
            {"path": r["path"], "where": f"{r['file']}:{r['line']}"})
        backfill["items"].append({"kind": "read", "source": src, "path": r["path"],
                                  "where": f"{r['file']}:{r['line']}"})
    for r in policy_true:
        backfill["items"].append({"kind": "policy", "id": r["id"], "where": r["where"]})
    _bl = os.path.join(ROOT, "data", "manifest_backfill_list.json")
    if not os.path.exists(_bl) or "--reset-baseline" in sys.argv:
        # 只在首次或显式 --reset-baseline 时写基线：每次自动覆盖 = 棘轮失效
        json.dump(backfill, open(_bl, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "scanned_files": refs_doc["scanned_files"],
        "scanned_detail": refs_doc.get("scanned_detail", []),
        "summary": {
            "active_items": len(items),
            "scanned_files": len(refs_doc["scanned_files"]),
            "code_reads": len(reads),
            "file_touches": len(touches),
            "policy_refs": len(policies),
            "files_read": len(files_read),
            "fail_unregistered": len(uncovered),
            "info_tool_unregistered": len(tool_uncovered),
            "warn_policy_naming": len(policy_naming),
            "fail_policy_unregistered": len(policy_unreg),
            "fail_path_mismatch": len(mismatch),
            "fail_true_unregistered": len(true_reads),
            "fail_true_policy": len(policy_true),
            "known_debt": known,
            "new_true_unregistered": len(new_reads),
            "new_true_policy": len(new_policy),
            "fail_true_total": fail_true,
            "info_derived_reads": len(derived_reads),
            "info_policy_sub": len(policy_sub),
            "fail_broken_reads": len(broken_reads),
            "fail_policy_dead": len(policy_dead),
            "info_meta_fields": len(meta_reads),
            "info_gov_registry": len(gov_reads),
            "info_policy_structure_keys": len(policy_struct),
            "backfill_list_total": backfill["total"],
            "fail_total": fail_total,
            "warn_registered_not_read": len(unread),
            "na_true_consumer": len(na_true),
        },
        "fail_unregistered": uncovered,
        "fail_true_unregistered": true_reads,
        "fail_true_policy": policy_true,
        "fail_broken_reads": broken_reads,
        "fail_policy_dead": policy_dead,
        "info_derived_reads": derived_reads,
        "info_policy_sub": policy_sub,
        "info_meta_fields": meta_reads,
        "info_policy_structure_keys": policy_struct,
        "info_tool_unregistered": tool_uncovered,
        "warn_policy_naming": policy_naming,
        "fail_policy_unregistered": policy_unreg,
        "fail_path_mismatch": mismatch,
        "warn_registered_not_read": unread,
        "na_true_consumer": na_true,
        "focus_indicators": focus,
    }
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    s = payload["summary"]
    print(f"扫描 {s['scanned_files']} 个 .py；读取引用 {s['code_reads']} 条 / 文件触碰 {s['file_touches']} 条 / 策略清单 {s['policy_refs']} 条")
    print(f"  FAIL（阻断）合计 {s['fail_true_total']}：新增真指标漏登记 {s['new_true_unregistered']} + 新增策略真指标 {s['new_true_policy']} + 盯错文件 {s['fail_path_mismatch']}")
    print(f"  真指标漏登记总量 {s['fail_true_unregistered'] + s['fail_true_policy']}（其中已知欠账 {s['known_debt']} 条走补登记清单，不阻断；--strict 可强制全阻断）")
    print(f"  已收敛为 info（不阻断）：元数据/内部字段 {s['info_meta_fields']} + 门禁自身登记表 {s['info_gov_registry']}"
          f" + 策略清单里的维度名 {s['info_policy_structure_keys']}"
          f" + 派生字段/已登记序列 {s.get('info_derived_reads', 0)}"
          f" + 策略子项引用（所在文件已监控）{s.get('info_policy_sub', 0)}")
    if s["backfill_list_total"] > 20:
        print(f"  ⚠ 真指标漏登记 {s['backfill_list_total']} 条 > 20：manifest 覆盖度本身有问题，补登记清单见 data/manifest_backfill_list.json")
    print(f"  附：工具脚本读自身产物未登记 {s['info_tool_unregistered']} 条（不计 FAIL）；策略别名 {s['warn_policy_naming']} 条（建议统一命名）")
    for r in true_reads[:20]:
        print(f"    - [未登记] {r['source']} :: {r['path']}  ({r['file']}:{r['line']})")
    for r in policy_true[:20]:
        print(f"    - [策略未登记] {r['id']}  ({r['where']})")
    for r in mismatch[:20]:
        print(f"    - [盯错文件] {r['id']}: 登记 {r['registered_file']} :: {r['registered_path']}"
              f" → 代码实际读 {r['code_file']} :: {r['code_path']} ({r['code_where']})")
    print(f"  WARN 登记路径没被读 {s['warn_registered_not_read']}；NA 真消费 {s['na_true_consumer']}")
    for f, v in focus.items():
        print(f"  重点真源 {f}(→{v['manifest_id']}): 登记={v['registered']} 代码读={v['read_by_code']} 策略清单={v['in_policy_list']} → 覆盖={v['covered']}")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    if "--strict" in sys.argv:
        fail_total = len(true_reads) + len(policy_true) + len(mismatch)
    return 1 if fail_total else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    sys.exit(main())
