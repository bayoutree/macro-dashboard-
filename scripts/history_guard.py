#!/usr/bin/env python3
"""历史序列删史防线（pre-commit 阻断门禁）。

目的
----
把「历史序列点数只增不减」从「事后告警 / 运行时回填」升级为「事前拦截」：
比对基线 ref 与当前状态（工作区或指定 ref）中所有数据 JSON 的历史数组，
若任一历史数组 **点数减少 / 被移除 / 结构被改**，则退出码非 0，**阻断提交**。
用于防「源瞬时失败导致静默删史」类 bug 复发（曾发生：indicators.json 的
china.sectors.external.export.history 两次 120 → 0）。

与 freshness_gate.py 的分工
--------------------------
- freshness_gate：判新鲜度 / GAP，只覆盖 manifest 登记条目，入库**后**跑，**非阻断**；
- history_guard ：只判历史点数单调性，覆盖**全部**数据 JSON，入库**前**跑，**阻断**。
两者互补。本守卫不判 GAP/STALE，因此可安全前置阻断，而不影响
「真实数据缺口也应入库（先 commit 再跑 freshness）」的既定策略。

用法
----
python scripts/history_guard.py [--baseline-ref HEAD] [--current-ref <ref>]
                                [--root .] [--allowlist scripts/history_guard_allowlist.json]
                                [--strict-dates]

退出码：0 = 通过；1 = 发现删史（阻断）；2 = 用法/环境错误。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from pathlib import Path

# 受守卫的数据目录（相对仓库根）
DATA_DIRS = ("data", "macro-econ-dashboard/data", "frontend/data")


def _git(root: Path, args: list) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True
    )


def _git_show(root: Path, ref: str, path: str):
    r = _git(root, ["show", f"{ref}:{path}"])
    if r.returncode != 0:
        return None
    return r.stdout


def _load(txt):
    if txt is None:
        return None
    try:
        return json.loads(txt)
    except Exception:
        return None


def _discover_files(root: Path) -> list:
    r = _git(root, ["ls-files"])
    if r.returncode != 0:
        raise RuntimeError(f"git ls-files 失败: {r.stderr.strip()}")
    files = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.endswith(".json"):
            continue
        if any(line == d or line.startswith(d + "/") for d in DATA_DIRS):
            files.append(line)
    return sorted(set(files))


def _mini_count_dated(obj) -> int:
    """G24 分母自证用的**独立**最小遍历器：只数「非空且元素全为带 date 的 dict」的数组。

    刻意不复用 _collect_history_arrays：分子分母用同一套代码算＝同义反复，
    那是本项目踩过的第一个坑（ssot_check --fix）。这里换一种写法独立数一遍，
    两边不等就说明收集器漏了数组 → 那些序列从来没被守护过。
    """
    if isinstance(obj, dict):
        return sum(_mini_count_dated(v) for v in obj.values())
    if isinstance(obj, list):
        if len(obj) >= 1 and all(isinstance(e, dict) and "date" in e for e in obj):
            return 1
        return sum(_mini_count_dated(e) for e in obj if isinstance(e, dict))
    return 0


def _collect_history_arrays(obj, prefix: str = "", inside_confirm=False) -> dict:
    """递归收集「列表且元素为含 date 的 dict」的历史数组，键为点分路径。

    [2026-10-17 CI修复] 同时捕获 confirm_signals 节内的纯数字数组
    （dif/dea/histogram/history/historyMA），这些是 P0-4 SSOT 序列资产，
    丢失时也必须被 guard 拦截。
    """
    out = {}
    if isinstance(obj, dict):
        # detect confirm_signals section at any depth
        if "confirm_signals" in obj and isinstance(obj["confirm_signals"], dict):
            out.update(_collect_history_arrays(obj["confirm_signals"], "confirm_signals", inside_confirm=True))
        for k, v in obj.items():
            if k == "confirm_signals":
                continue  # already handled above
            sub = f"{prefix}.{k}" if prefix else str(k)
            out.update(_collect_history_arrays(v, sub, inside_confirm=inside_confirm))
    elif isinstance(obj, list):
        if obj and all(isinstance(e, dict) and "date" in e for e in obj):
            out[prefix] = obj
        elif inside_confirm and obj and all(isinstance(e, (int, float)) for e in obj):
            # confirm_signals 内的纯数字数组也纳入守护（P0-4 SSOT 序列资产）
            out[prefix] = obj
        else:
            # [D-052 附三] 数组套对象里的 history 以前根本不被遍历 ——
            # high_rate_tracker.indicators[*].history 就在这个盲区里（TFP 61→34 点被漏判 PASS）。
            # 用 name/id 作路径段，避免下标漂移造成假 REMOVED。
            for _i, _e in enumerate(obj):
                if not isinstance(_e, dict):
                    continue
                _key = _e.get("name") or _e.get("id") or _e.get("key") or _i
                # 用点号而非方括号：方括号在 fnmatch 里是字符类，白名单会匹配不上
                out.update(_collect_history_arrays(
                    _e, f"{prefix}.{_key}", inside_confirm=inside_confirm))
    return out


def _get(obj, dotted: str):
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _last_date(hist: list):
    for e in reversed(hist):
        if isinstance(e, dict) and e.get("date"):
            return str(e["date"])
    return None


def _match_allow(allow: list, file: str, path: str):
    for ent in allow:
        f = ent.get("file", "*")
        p = ent.get("path", "*")
        if fnmatch.fnmatch(file, f) and fnmatch.fnmatch(path, p):
            return ent
    return None


# ============================================================================
# P1-9 归属表（2026-11-03）：唯一计算点（home_dimension）登记。
# 规则：同一指标出现第二个写库脚本或第二个分位计算逻辑 = 拦截。
# 校验：登记指标在指定 json 的全部出现节点中，非 home 节点必须 ref_only=true
#       且 value/pct_5y 与 home 逐值一致（只读引用，禁二次加工）。
# ============================================================================
DEDUP_HOME = {
    "macro-econ-dashboard/data/indicators.json": {
        # M1 唯一计算点 = CN 货币-信用层（P1-9 归属表；双序列并行/双护栏均在此处）
        "m1": "china.economic_cycle.credit_indicators.m1",
    },
}


def _iter_key_nodes(obj, key, path, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            if k == key and isinstance(v, dict) and ("value" in v or "pct_5y" in v):
                out.append((p, v))
            _iter_key_nodes(v, key, p, out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _iter_key_nodes(v, key, f"{path}[{i}]", out)


def _check_duplicate_compute(root: Path) -> list:
    """返回违规列表（空=通过）。只读检查，不依赖 git 基线。"""
    problems = []
    for rel, keys in DEDUP_HOME.items():
        fp = root / rel
        if not fp.exists():
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as e:
            problems.append(f"DEDUP_PARSE {rel} 解析失败: {e}")
            continue
        for key, home in keys.items():
            nodes = []
            _iter_key_nodes(data, key, "", nodes)
            home_node = _get(data, home)
            for npath, node in nodes:
                if npath == home:
                    continue
                if node.get("ref_only") is not True:
                    problems.append(
                        f"DEDUP      {rel}#{npath}  指标「{key}」第二计算点"
                        f"（缺 ref_only 标记；唯一计算点={home}，P1-9 归属表）")
                    continue
                if isinstance(home_node, dict):
                    for f in ("value", "pct_5y"):
                        if node.get(f) != home_node.get(f):
                            problems.append(
                                f"DEDUP_DIFF {rel}#{npath}  引用值与 home 不一致: "
                                f"{f}={node.get(f)} vs {home_node.get(f)}")
    return problems


def _selftest() -> int:
    """一键自测（G16）：造临时 git 仓，四个场景各断言一次退出码。
    正例必须 0；删史/整段移除必须 1；新增序列不得误报。"""
    import subprocess as sp
    import tempfile
    import shutil

    tmp = Path(tempfile.mkdtemp(prefix="hg_selftest_"))
    ok = total = 0
    try:
        (tmp / "data").mkdir()
        f = tmp / "data" / "x.json"
        hist = [{"date": f"2025-{(i % 12) + 1:02d}-01", "value": i} for i in range(96)]
        f.write_text(json.dumps({"a": {"history": hist}}), encoding="utf-8")
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin"}
        for cmd in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-qm", "base"]):
            sp.run(cmd, cwd=tmp, check=True, env={**__import__("os").environ, **env},
                   capture_output=True)

        def run_guard():
            return sp.run([sys.executable, str(Path(__file__).resolve()), "--root", str(tmp),
                           "--baseline-ref", "HEAD"], capture_output=True, text=True).returncode

        cases = []
        # ① 正例：无改动 → 0
        cases.append(("未改动", run_guard(), 0))
        # ② 删史：96 → 40（超容差）→ 1
        f.write_text(json.dumps({"a": {"history": hist[:40]}}), encoding="utf-8")
        cases.append(("历史截断 96→40", run_guard(), 1))
        # ③ 整段移除 → 1
        f.write_text(json.dumps({"a": {}}), encoding="utf-8")
        cases.append(("历史整段移除", run_guard(), 1))
        # ④ 新增序列不得误报 → 0
        f.write_text(json.dumps({"a": {"history": hist}, "b": {"history": hist[:5]}}), encoding="utf-8")
        cases.append(("新增序列", run_guard(), 0))

        for name, got, want in cases:
            total += 1
            good = got == want
            ok += good
            print(f"  [{'OK' if good else 'NG'}] {name}: exit {got} 期望 {want}")
        print(f"selftest: {ok}/{total}")
        return 0 if ok == total else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    if "--selftest" in sys.argv:
        return _selftest()
    ap = argparse.ArgumentParser(description="历史序列删史防线（pre-commit 阻断门禁）")
    ap.add_argument("--baseline-ref", default="HEAD", help="基线 ref（默认 HEAD）")
    ap.add_argument("--current-ref", default=None,
                    help="当前 ref；缺省则读工作区文件")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--allowlist", default=None,
                    help="允许缩减的白名单 JSON（默认 scripts/history_guard_allowlist.json）")
    ap.add_argument("--strict-dates", action="store_true",
                    help="末点日期倒退也视为阻断（默认仅告警）")
    ap.add_argument("--abs-tol", type=int, default=2,
                    help="绝对容差：点数减少不超过该值不告警（默认 2，吸收滚动窗口噪声）")
    ap.add_argument("--pct-tol", type=float, default=0.05,
                    help="相对容差：减少比例不超过该值不告警（默认 0.05）")
    args = ap.parse_args()
    import math

    root = Path(args.root).resolve()
    allowlist_path = Path(args.allowlist) if args.allowlist else (
        Path(__file__).resolve().parent / "history_guard_allowlist.json")
    allow = []
    if allowlist_path.exists():
        try:
            allow = json.loads(allowlist_path.read_text(encoding="utf-8")).get("allowed", [])
        except Exception as e:
            print(f"[history-guard] 白名单解析失败: {e}", file=sys.stderr)
            return 2

    try:
        files = _discover_files(root)
    except Exception as e:
        print(f"[history-guard] {e}", file=sys.stderr)
        return 2

    def _tol(n_base: int) -> int:
        # 容忍额度 = max(绝对容差, 相对容差*点数)。超过才判为删史。
        return max(args.abs_tol, int(math.ceil(args.pct_tol * n_base)))

    violations = []
    warnings = []
    allowed_hits = []
    checked = 0
    # G24 分母自证：expected 由独立最小遍历器算，checked 由收集器算，两数不等即 FAIL
    checked_dated = 0
    expected_dated = 0

    for path in files:
        base_doc = _load(_git_show(root, args.baseline_ref, path))
        if base_doc is None:
            continue  # 基线无此文件 → 无法比较（新增文件）
        if args.current_ref:
            cur_doc = _load(_git_show(root, args.current_ref, path))
        else:
            fp = root / path
            cur_doc = _load(fp.read_text(encoding="utf-8")) if fp.exists() else None

        expected_dated += _mini_count_dated(base_doc)
        base_hists = _collect_history_arrays(base_doc)
        checked_dated += sum(1 for _h in base_hists.values()
                             if isinstance(_h, list) and _h
                             and all(isinstance(e, dict) and "date" in e for e in _h))
        cur_hists = _collect_history_arrays(cur_doc) if cur_doc is not None else {}
        if not base_hists:
            continue

        for hpath, bhist in base_hists.items():
            checked += 1
            n_base = len(bhist)
            chist = cur_hists.get(hpath)
            if chist is None:
                cur_raw = _get(cur_doc, hpath) if cur_doc is not None else None
                if cur_raw is None:
                    msg = f"REMOVED  {path}#{hpath}  (基线 {n_base} 点 → 已移除)"
                elif isinstance(cur_raw, list):
                    msg = f"EMPTIED  {path}#{hpath}  (基线 {n_base} 点 → 空数组)"
                else:
                    msg = f"TYPE_CHG {path}#{hpath}  (基线 {n_base} 点 → {type(cur_raw).__name__})"
                if n_base <= _tol(n_base):
                    warnings.append(msg)          # 极小序列(<=容差)的移除/清空，仅告警
                elif _match_allow(allow, path, hpath):
                    allowed_hits.append(msg)
                else:
                    violations.append(msg)
                continue

            n_cur = len(chist)
            if n_cur < n_base:
                msg = f"SHRUNK   {path}#{hpath}  ({n_base} → {n_cur} 点, -{n_base - n_cur})"
                if (n_base - n_cur) <= _tol(n_base):
                    warnings.append(msg)          # 容差内波动，仅告警
                elif _match_allow(allow, path, hpath):
                    allowed_hits.append(msg)
                else:
                    violations.append(msg)

            ld_b, ld_c = _last_date(bhist), _last_date(chist)
            if ld_b and ld_c and ld_c < ld_b:
                dmsg = f"DATE_BACK {path}#{hpath}  (末点 {ld_b} → {ld_c})"
                if args.strict_dates and not _match_allow(allow, path, hpath):
                    violations.append(dmsg)
                else:
                    warnings.append(dmsg)

    # [2026-10-17 CI修复] 顶层节存在性硬检查：confirm_signals 等关键节必须存在
    _CRITICAL_TOP_LEVEL_SECTIONS = {"confirm_signals": ["ma_arrangement", "macd_monthly", "volume_monthly"]}
    for path_v in files:
        if not path_v.endswith("timing_scores.json"):
            continue
        if args.current_ref:
            doc = _load(_git_show(root, args.current_ref, path_v))
        else:
            fp = root / path_v
            doc = _load(fp.read_text(encoding="utf-8")) if fp.exists() else None
        if doc is None:
            continue
        for section, subkeys in _CRITICAL_TOP_LEVEL_SECTIONS.items():
            if section not in doc:
                violations.append(f"SECTION_MISSING  {path_v}#{section}  (顶层节缺失)")
                continue
            for sk in subkeys:
                if sk not in doc[section]:
                    violations.append(f"SUBKEY_MISSING  {path_v}#{section}.{sk}  (子节缺失)")

    # [P1-9] 重复计算点拦截（不依赖 git 基线，直接查工作区/指定 ref）
    for _msg in _check_duplicate_compute(root):
        violations.append(_msg)

    print(f"[history-guard] 基线={args.baseline_ref} 当前={args.current_ref or '工作区'}；"
          f"扫描 {len(files)} 个数据文件 / {checked} 个历史数组")
    print(f"[history-guard] G24 自证：日期型数组 checked={checked_dated} / expected={expected_dated}"
          + ("（一致）" if checked_dated == expected_dated else " ⚠ 分母不闭合：收集器漏数组，"
             "那些序列从未被守护"))
    for w in warnings:
        print(f"  ⚠ {w}")
    for a in allowed_hits:
        print(f"  · 白名单豁免 {a}")
    if checked_dated != expected_dated:
        violations.append(f"G24 分母不闭合：独立遍历器数到 {expected_dated} 个日期型数组，"
                          f"收集器只收了 {checked_dated} 个 → 差额部分从未被守护")
    if violations:
        print(f"[history-guard] FAIL：{len(violations)} 处历史序列被缩减/移除 —— 阻断提交：")
        for v in violations:
            print(f"  🚫 {v}")
        print("[history-guard] 若确属合理缩减，请在 scripts/history_guard_allowlist.json 登记原因。")
        return 1
    print("[history-guard] PASS：无历史序列点数减少/移除")
    return 0


if __name__ == "__main__":
    sys.exit(main())
