#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据文件登记门禁（CI 阻断，2027-01-02）

背景：`data/*.json` 未登记进 manifest / file_tiers 已发生**两次**（第二次是 rejected_points.json）。
原实现对账只活在 monthly_audit → daily_snapshot（次日 08:30 才报），
等于「谁新增文件、第二天别人替他被拦」。本门禁把对账提前到提交前，当场阻断。

判定：`data/` 与 `macro-econ-dashboard/data/` 下每个 .json 必须属于
  Tier A（freshness_manifest）/ Tier B / Tier C / ignore（file_tiers.json）。
未登记 → exit 1 并打印补登记指引。

用法：python3 tools/healthcheck/file_registry_gate.py [--selftest]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TIERS = HERE / "file_tiers.json"
MANIFEST = ROOT / "data" / "freshness_manifest.json"


def _load(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def orphans(root: Path, tiers_path: Path, manifest_path: Path) -> tuple[list, list]:
    tiers = _load(tiers_path) if tiers_path.exists() else {}
    reg = {it["file"] for it in _load(manifest_path)["items"]} if manifest_path.exists() else set()
    known = (reg | set(tiers.get("tier_b") or []) | set(tiers.get("tier_c") or [])
             | set(tiers.get("ignore") or []))
    actual = sorted(str(p.relative_to(root)) for p in (root / "data").glob("*.json"))
    actual += sorted(str(p.relative_to(root))
                     for p in (root / "macro-econ-dashboard" / "data").glob("*.json"))
    return [f for f in actual if f not in known], actual


def _selftest() -> int:
    """G33：新门禁必须自证，且断言验具体文件名不只验状态。"""
    ok = total = 0
    tmp = Path(tempfile.mkdtemp())
    (tmp / "data").mkdir()
    (tmp / "macro-econ-dashboard" / "data").mkdir(parents=True)
    (tmp / "data" / "a.json").write_text("{}", encoding="utf-8")
    (tmp / "data" / "b.json").write_text("{}", encoding="utf-8")
    (tmp / "macro-econ-dashboard" / "data" / "c.json").write_text("{}", encoding="utf-8")
    man = tmp / "m.json"
    man.write_text(json.dumps({"items": [{"file": "data/a.json"}]}), encoding="utf-8")
    tiers = tmp / "t.json"

    # ① 两个未登记 → 两个都要报出来（含子目录那个）
    total += 1
    tiers.write_text(json.dumps({"tier_b": [], "tier_c": [], "ignore": []}), encoding="utf-8")
    o, actual = orphans(tmp, tiers, man)
    if o == ["data/b.json", "macro-econ-dashboard/data/c.json"] and len(actual) == 3:
        ok += 1
        print("  PASS ① 未登记 2 个 → 精确列出 data/b.json + macro-econ-dashboard/data/c.json")
    else:
        print(f"  FAIL ① orphans={o} actual={actual}")

    # ② 全部登记 → 0
    total += 1
    tiers.write_text(json.dumps({"tier_b": ["data/b.json"],
                                 "tier_c": [], "ignore": ["macro-econ-dashboard/data/c.json"]}),
                     encoding="utf-8")
    o2, _ = orphans(tmp, tiers, man)
    if o2 == []:
        ok += 1
        print("  PASS ② 全部登记（A/B/ignore 三种入口都算数）→ 未登记 0")
    else:
        print(f"  FAIL ② orphans={o2}")

    # ③ manifest 不存在 → 不崩，且**只剩 A 级那一个**被判未登记（证明 manifest 真的被读了，
    #    不是「读不到就当全登记」的假绿）
    total += 1
    o3, _ = orphans(tmp, tiers, tmp / "nope.json")
    if o3 == ["data/a.json"]:
        ok += 1
        print("  PASS ③ manifest 缺失 → 不崩，且仅 data/a.json 判未登记（证明 manifest 被真读，非假绿）")
    else:
        print(f"  FAIL ③ orphans={o3}")
    print(f"[file-registry] selftest {ok}/{total}")
    return 0 if ok == total else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="data/*.json 登记门禁")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    root = Path(a.root).resolve()
    o, actual = orphans(root, TIERS, MANIFEST)
    if o:
        print(f"[file-registry] FAIL：{len(actual)} 个数据文件里 {len(o)} 个未登记：{o}")
        print("[file-registry] 补登记：Tier A → data/freshness_manifest.json；"
              "中间产物 → tools/healthcheck/file_tiers.json 的 tier_b；"
              "回测/日志 → tier_c；每次扫描产物 → ignore")
        return 1
    print(f"[file-registry] PASS：{len(actual)} 个数据文件全部已登记")
    return 0


if __name__ == "__main__":
    sys.exit(main())
