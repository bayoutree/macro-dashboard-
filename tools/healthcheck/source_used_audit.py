#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""source_used 契约全仓校验器（队列第 10 项）

三查：
  A 登记完整性  每个 active 非 mirror 指标，必须在 data/source_registry.json 有 primary/backup/degrade 三元组
  B 字段存在性  指标数据节点必须有合法 source_used（空/unknown/auto 均非法）
  C 回退留痕    标了 source_fallback 必须带 source_primary_failed；source_used 必须属于登记集合

--backfill：把缺 source_used 的节点按 registry 的 primary 补写（source_used_origin=backfill-<date>），
用于契约上线首日；之后由采集脚本自行 stamp，backfill 不再生效（脚本不覆盖已有值）。

退出码：0 全通过；1 有 FAIL；2 执行异常。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REG = ROOT / "data" / "source_registry.json"
MAN = ROOT / "data" / "freshness_manifest.json"
OUT = ROOT / "data" / "source_used_audit.json"


def load(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def dump(p: Path, o) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(o, ensure_ascii=False, indent=2), encoding="utf-8")


def walk_get(doc, path: str):
    cur = doc
    for seg in path.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def node_of(doc, value_path: str):
    """value_path 的父节点（即要 stamp 的 dict）；标量根节点返回 None"""
    if not value_path or "*" in value_path:
        return None
    segs = value_path.split(".")
    parent = walk_get(doc, ".".join(segs[:-1])) if len(segs) > 1 else doc
    return parent if isinstance(parent, dict) else None


def classify_provider(primary: str) -> str:
    p = primary or ""
    if "自算" in p or p.upper().startswith("DERIVE"):
        return "自算"
    if any(k in p for k in ("FRED", "Treasury", "FiscalData", "官网", "统计局", "交易所", "中证", "BLS", "BEA", "SSE", "SZSE")):
        return "官方"
    if "akshare" in p:
        return "akshare封装"
    if any(k in p for k in ("东财", "同花顺", "乐咕", "legulegu", "optbbs", "新浪", "腾讯", "choice", "wind")):
        return "第三方"
    return "其他"


def _selftest() -> int:
    """来源分级自检：官方/自算/akshare封装/第三方/其他 五档 + 空值兜底。"""
    ok = total = 0
    cases = [
        ("FRED DFF", "官方"), ("美国财政部 Treasury", "官方"), ("BLS 官网", "官方"),
        ("自算：QVIX 分位", "自算"), ("DERIVE from VIX", "自算"),
        ("akshare 宏观接口", "akshare封装"),
        ("乐咕乐股 legulegu", "第三方"), ("东财 choice", "第三方"),
        ("未知来源", "其他"), ("", "其他"),
    ]
    for raw, want in cases:
        total += 1
        got = classify_provider(raw)
        good = got == want
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {raw or '<空>'} → {got}（期望 {want}）")
    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="source_used 契约校验")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    man = load(MAN) or {}
    reg = load(REG, {}) or {}
    regs = reg.get("items", reg)
    items = [i for i in man.get("items", [])
             if i.get("status", "active") == "active" and i.get("role") != "mirror"]

    fails, warns, oks = [], [], []
    docs: dict[str, dict] = {}
    today = dt.date.today().isoformat()

    for it in items:
        mid = it["id"]
        r = regs.get(mid)
        if not r or not r.get("primary"):
            fails.append({"id": mid, "check": "A", "detail": "registry 缺三元组（primary/backup/degrade）"})
            continue
        f = it.get("file")
        if f not in docs:
            docs[f] = load(ROOT / f, {}) or {}
        node = node_of(docs[f], it.get("value_path", ""))
        if node is None:
            warns.append({"id": mid, "check": "B", "detail": "通配/标量路径，节点级 source_used 不适用"})
            continue
        if not node.get("source_used") and args.backfill:
            node["source_used"] = r["primary"]
            node["source_used_origin"] = f"backfill-{today}"
        v = node.get("source_used")
        allowed = {r.get("primary"), r.get("backup"), r.get("degrade")} - {None}
        if not v:
            fails.append({"id": mid, "check": "B", "detail": "节点缺 source_used"})
        elif str(v).strip().lower() in ("", "unknown", "auto", "none", "null"):
            fails.append({"id": mid, "check": "B", "detail": f"source_used 非法：{v!r}"})
        elif v not in allowed:
            fails.append({"id": mid, "check": "C", "detail": f"source_used={v!r} 不在登记集合 {sorted(allowed)}"})
        elif node.get("source_fallback") and not node.get("source_primary_failed"):
            fails.append({"id": mid, "check": "C", "detail": "source_fallback 未写 source_primary_failed（静默兜底）"})
        else:
            oks.append(mid)

    if args.backfill:
        for f, d in docs.items():
            dump(ROOT / f, d)

    report = {"generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "registry_items": len(regs), "active_checked": len(items),
              "pass": len(oks), "fail": len(fails), "warn": len(warns),
              "fails": fails, "warns": warns}
    dump(Path(args.out), report)
    print(f"[{'FAIL' if fails else 'PASS'}] registry {len(regs)} / 受检 {len(items)} / "
          f"PASS {len(oks)} / FAIL {len(fails)} / WARN {len(warns)}")
    for x in fails:
        print(f"  ✗ [{x['check']}] {x['id']}：{x['detail']}")
    for x in warns:
        print(f"  ~ {x['id']}：{x['detail']}")
    print(f"报告：{args.out}")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[source-used-audit] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
