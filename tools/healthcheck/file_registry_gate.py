#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据文件登记门禁（CI 阻断，2027-01-02）

背景：`data/*.json` 未登记进 manifest / file_tiers 已发生**两次**（第二次是 rejected_points.json）。
原实现对账只活在 monthly_audit → daily_snapshot（次日 08:30 才报），
等于「谁新增文件、第二天别人替他被拦」。本门禁把对账提前到提交前，当场阻断。

判定：`data/` 与 `macro-econ-dashboard/data/` 下每个 .json 必须属于
  Tier A（freshness_manifest）/ Tier B / Tier C / ignore（file_tiers.json）。
未登记 → exit 1 并打印补登记指引。

第二类（CIO 2027-01-02 F4）：**登记内容与实现一致性**。只查「文件是否登记」会漏掉
另一种假账——registry 声明 primary=「FRED DFF 近似/待接」，实现却是 Shibor 1W 代理，
文件登记齐全、内容两本账。故本门禁同时校验 source_registry 的 primary/caliber 与
数据节点里的 source/caliber 是否同一口径：
  Tier 1（FAIL）：registry 带 `caliber_version` 的条目 → 节点必须存在且版本戳一致
  Tier 2（WARN）：两侧都有拉丁 token 时要求有交集，供人核（id 跨区域重名会误报，故不阻断）

用法：python3 tools/healthcheck/file_registry_gate.py [--selftest|--self-test]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TIERS = HERE / "file_tiers.json"
MANIFEST = ROOT / "data" / "freshness_manifest.json"
SOURCE_REGISTRY = ROOT / "data" / "source_registry.json"
INDICATORS = ROOT / "macro-econ-dashboard" / "data" / "indicators.json"
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")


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


def _find_node(node, key):
    """在指标树里找 key 对应且带 history 的节点；多个同名节点（china/us 重名）返回全部。"""
    hits = []
    if isinstance(node, dict):
        v = node.get(key)
        if isinstance(v, dict) and "history" in v:
            hits.append(v)
        for v in node.values():
            hits.extend(_find_node(v, key))
    elif isinstance(node, list):
        for v in node:
            hits.extend(_find_node(v, key))
    return hits


def source_consistency(registry_path: Path, indicators_path: Path):
    """返回 (fail, warn)。fail=口径版本戳对不上（阻断），warn=拉丁 token 无交集（人工核）。"""
    if not registry_path.exists() or not indicators_path.exists():
        return [], []
    reg = (_load(registry_path).get("items") or {})
    ind = _load(indicators_path)
    fails, warns = [], []
    for key, spec in reg.items():
        if not isinstance(spec, dict):
            continue
        nodes = _find_node(ind, key)
        ver = spec.get("caliber_version")
        if ver:
            if not nodes:
                fails.append(f"{key}: registry 声明 caliber_version={ver}，但指标树里没有该节点")
                continue
            vers = {n.get("caliber_version") for n in nodes}
            if ver not in vers:
                fails.append(f"{key}: registry caliber_version={ver} ≠ 节点 {sorted(v for v in vers if v)}")
                continue
        toks = _TOKEN.findall(str(spec.get("primary") or ""))
        if not toks or not nodes:
            continue
        # 同名节点 >1（china/us 共用裸 id，如 unemployment）→ token 比对会张冠李戴，
        # 只做版本戳检查，不做 token 检查（宁可漏报一条也不造假 WARN）。
        if len(nodes) > 1:
            continue
        for n in nodes:
            src = str(n.get("source") or "")
            if src and not any(t.lower() in src.lower() for t in toks):
                warns.append(f"{key}: registry primary「{str(spec.get('primary'))[:40]}」"
                             f" 与节点 source「{src[:40]}」无共同标识")
    return fails, warns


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
    # ④ registry 版本戳与节点一致 → 无 FAIL
    total += 1
    reg = tmp / "reg.json"
    ind = tmp / "ind.json"
    reg.write_text(json.dumps({"items": {"dr007": {
        "primary": "CFETS FDR007", "caliber_version": "cfets_fdr007_v1"}}}), encoding="utf-8")
    ind.write_text(json.dumps({"china": {"dr007": {
        "source": "CFETS 中国货币网 FDR007", "caliber_version": "cfets_fdr007_v1",
        "history": [[1, 2]]}}}), encoding="utf-8")
    f, w = source_consistency(reg, ind)
    if f == [] and w == []:
        ok += 1
        print("  PASS ④ registry 与节点版本戳一致 → 0 FAIL / 0 WARN")
    else:
        print(f"  FAIL ④ fail={f} warn={w}")

    # ⑤ 版本戳不一致 → 必须 FAIL 并点名（这是 F4 那个「两本账」的形状）
    total += 1
    ind.write_text(json.dumps({"china": {"dr007": {
        "source": "akshare Shibor 1W 代理", "caliber_version": "shibor_1w_proxy_v1",
        "history": [[1, 2]]}}}), encoding="utf-8")
    f, w = source_consistency(reg, ind)
    if len(f) == 1 and "dr007" in f[0] and "cfets_fdr007_v1" in f[0]:
        ok += 1
        print("  PASS ⑤ 版本戳不一致 → FAIL 且点名 dr007 / cfets_fdr007_v1")
    else:
        print(f"  FAIL ⑤ fail={f}")

    # ⑥ registry 声明版本戳但节点不存在 → 必须 FAIL（不能「找不到就放过」）
    total += 1
    ind.write_text(json.dumps({"china": {}}), encoding="utf-8")
    f, w = source_consistency(reg, ind)
    if len(f) == 1 and "没有该节点" in f[0]:
        ok += 1
        print("  PASS ⑥ 声明了版本戳但节点缺失 → FAIL（不静默放过）")
    else:
        print(f"  FAIL ⑥ fail={f}")

    print(f"[file-registry] selftest {ok}/{total}")
    return 0 if ok == total else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="data/*.json 登记门禁")
    ap.add_argument("--root", default=str(ROOT))
    # 参数名统一：本仓 68 处用 --selftest、9 处用 --self-test，两种都收（CIO 2027-01-02 小项 3）
    ap.add_argument("--selftest", "--self-test", dest="selftest", action="store_true")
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
    sf, sw = source_consistency(SOURCE_REGISTRY, INDICATORS)
    if sf:
        print(f"[file-registry] FAIL：source_registry 与指标节点口径不一致 {len(sf)} 处（第二本假账）：")
        for x in sf:
            print(f"  ✗ {x}")
        return 1
    if sw:
        print(f"[file-registry] WARN：{len(sw)} 处 registry 与节点 source 无共同标识（请人工核）：")
        for x in sw[:8]:
            print(f"  · {x}")
    else:
        print("[file-registry] PASS：source_registry 与指标节点口径一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
