#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日 08:30 全量健康快照（队列第 8 项）

五层：
  L1 采集新鲜度  复用 monthly_audit.layer_data（含 value/history 一致性、文件登记）
  L2 发布一致性  线上 ←→ 仓库（复用 layer_publish）
  L3 呈现断言    真实浏览器（复用 layer_render，可用 --no-render 跳）
  L4 资源指纹    index.html + data/*.json sha256，与上一份快照比差异，指纹缺失/无法解析即 FAIL
  L5 心跳        写 heartbeat.json（execution_id + assertion_version + 各层结论），并回读校验

产物：
  data/health_snapshot/history/<date>.json   当日快照（含五层明细）
  data/health_snapshot/latest.json           最新快照指针（供外部回读）
  data/health_snapshot/heartbeat.json        心跳（独立 job 回读用）
  tools/healthcheck/output/daily_snapshot_<ts>.md  人读摘要

退出码：0 全绿/仅 WARN；1 有 FAIL；2 执行异常。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parents[1]
DEFAULT_LIVE = "https://bayoutree.github.io/macro-dashboard-/"
ASSERTION_VERSION = "DHS-2026.12.03.1"   # 断言口径版本：改断言规则必须升版本
SNAP_DIR = Path("data") / "health_snapshot"


def _log(msg: str) -> None:
    print(msg, flush=True)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _dump(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def layer_fingerprint(root: Path, prev: dict | None) -> dict:
    """L4：发布物指纹（本地仓库侧）。返回 {ok, files, changed, missing}"""
    targets = [root / "index.html"] + sorted((root / "data").glob("*.json"))
    cur, missing = {}, []
    for p in targets:
        rel = str(p.relative_to(root))
        if not p.exists():
            missing.append(rel)
            continue
        cur[rel] = _sha256(p)
    prev_files = (prev or {}).get("layers", {}).get("L4", {}).get("files", {}) or {}
    changed = sorted(k for k, v in cur.items() if k in prev_files and prev_files[k] != v)
    new = sorted(k for k in cur if k not in prev_files)
    return {"ok": not missing, "files": cur, "changed": changed,
            "new": new, "missing": missing,
            "file_count": len(cur), "changed_count": len(changed)}


def main() -> int:
    ap = argparse.ArgumentParser(description="每日全量健康快照（五层 + 心跳）")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--live-base", default=DEFAULT_LIVE)
    ap.add_argument("--offline", action="store_true", help="跳过 L2/L3（仅本地五层中的 L1/L4/L5）")
    ap.add_argument("--no-render", action="store_true", help="跳过 L3")
    ap.add_argument("--serve-local", action="store_true")
    ap.add_argument("--port", type=int, default=8932)
    ap.add_argument("--eval-date", default=None)
    ap.add_argument("--registry", default=str(HERE / "render_registry.json"))
    ap.add_argument("--out", default=str(HERE / "output"))
    args = ap.parse_args()

    root = Path(args.root).resolve()
    if not (root / "data" / "freshness_manifest.json").exists():
        _log(f"[FAIL] 不是看板仓库：{root}")
        return 2

    t0 = time.time()
    now = dt.datetime.now()
    eval_date = args.eval_date or now.date().isoformat()
    exec_id = f"{now.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    layers: dict = {}

    sys.path.insert(0, str(HERE))
    import monthly_audit as M  # noqa: E402
    sys.path.insert(0, str(root / "scripts"))
    import freshness_gate as F  # noqa: E402

    results: list = []
    coverage: dict = {}
    eval_key = F.date_key(eval_date)

    # ---- L1 采集 + 计算一致性 ----
    ts = time.time()
    try:
        M.layer_data(root, eval_key, dt.date.fromisoformat(eval_date), results, coverage, strict=True)
        l1_ok = True
        l1_err = ""
    except Exception as exc:
        l1_ok, l1_err = False, f"{type(exc).__name__}: {exc}"
        results.append(M.Result("HC-S-L1", "L1", "采集层", M.R["FAIL"], f"L1 执行中断：{l1_err}"))
    layers["L1"] = {"ok": l1_ok, "error": l1_err, "secs": round(time.time() - ts, 1)}

    # ---- L1b 静默回填守卫（CIO 2027-01-02：七种幻影门禁里最毒的一种）----
    # 采集失败 → grab() 重试 3 次全抛错 → add() 只记 fail 不阻断 → 序列整键消失
    # → _restore_lost_series() 用旧值顶上 → workflow **success**。dr007 失明 7 周没人发现。
    # 上游已把回填记录落盘到 macro-econ-dashboard/data/indicators.json 的 _meta.restored，
    # 这里读它进 fail/warn items → alert.py 自动开 issue（health_alert.yml 每日 00:50 UTC）。
    ts = time.time()
    try:
        _ind = _load(root / "macro-econ-dashboard" / "data" / "indicators.json") or {}
        _meta = _ind.get("_meta")
        _recs = []
        if not isinstance(_meta, dict):
            results.append(M.Result("HC-S-RESTORE", "indicators._meta", "静默回填守卫", M.R["FAIL"],
                                    "_meta 缺失：回填记录未落盘，无法判断采集是否被静默顶上（守卫失明）"))
        else:
            _recs = [r for r in (_meta.get("restored") or []) if isinstance(r, dict)]
            _esc = [r for r in _recs
                    if int(r.get("streak") or 1) >= 2 and not r.get("local_run")]
            _ck = _meta.get("checked_at")
            # 守卫自己失明必须报 FAIL（CIO 2027-01-02 F2）：update.py 读既有文件失败时会写
            # guard_error 且 restored=[]，若这里只看 restored/checked_at 会判「跑过、没回填」→ PASS，
            # 而实际整层守卫被跳过、序列可能正被静默顶上。第七种幻影：守卫失明却报告没回填。
            _gerr = _meta.get("guard_error")
            if _gerr:
                results.append(M.Result(
                    "HC-S-RESTORE", "indicators._meta.guard_error", "静默回填守卫", M.R["FAIL"],
                    f"守卫本轮被跳过（读取既有 indicators.json 失败），回填状况未知：{_gerr}"))
            if _esc:
                results.append(M.Result(
                    "HC-S-RESTORE", "indicators._meta.restored", "静默回填守卫", M.R["FAIL"],
                    f"{len(_esc)} 个序列连续 ≥2 天被 last-known-good 顶上（采集持续失败）："
                    + "；".join(f"{r.get('path')}（尾点 {r.get('tail_date')}，连续 {r.get('streak')} 天）"
                                for r in _esc[:5])))
            elif _recs:
                _local = [r for r in _recs if r.get("local_run")]
                _tag = (f"其中 {len(_local)} 条为本地手跑（local_run，网络受限环境），"
                        f"不代表生产" if _local else "")
                results.append(M.Result(
                    "HC-D-RESTORE", "indicators._meta.restored", "静默回填守卫", M.R["WARN"],
                    f"{len(_recs)} 个序列本轮被回填（瞬时失败，已顶旧值，未连续）{_tag}："
                    + "；".join(f"{r.get('path')}（尾点 {r.get('tail_date')}）" for r in _recs[:5])))
            if not _ck:
                results.append(M.Result("HC-D-RESTORE0", "indicators._meta", "静默回填守卫", M.R["WARN"],
                                        "守卫已部署但尚未运行过（checked_at 为空）：下一次 macro-econ 更新后生效"))
            else:
                try:
                    _lag = (dt.date.fromisoformat(eval_date)
                            - dt.date.fromisoformat(str(_ck)[:10])).days
                except Exception:
                    _lag = 0
                if _lag > 2:
                    results.append(M.Result(
                        "HC-D-RESTORE1", "indicators._meta", "静默回填守卫", M.R["WARN"],
                        f"守卫 {_lag} 天没跑（checked_at={_ck}）：macro-econ 更新可能停摆，回填状况未知"))
        layers["L1b"] = {"ok": not any(r.code.startswith("HC-S-RESTORE") for r in results),
                         "guard_error": (_meta or {}).get("guard_error") if isinstance(_meta, dict) else None,
                         "restored": len(_recs),
                         "escalated": sum(1 for r in _recs if int(r.get("streak") or 1) >= 2),
                         "checked_at": (_meta or {}).get("checked_at") if isinstance(_meta, dict) else None,
                         "secs": round(time.time() - ts, 1)}
    except Exception as exc:
        results.append(M.Result("HC-S-RESTORE", "indicators._meta", "静默回填守卫", M.R["FAIL"],
                                f"检查中断：{type(exc).__name__}: {exc}"))
        layers["L1b"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ---- L2 发布一致性 ----
    ts = time.time()
    if args.offline:
        layers["L2"] = {"ok": None, "skipped": "offline"}
    else:
        try:
            M.layer_publish(root, args.live_base, results, coverage)
            layers["L2"] = {"ok": True, "secs": round(time.time() - ts, 1)}
        except Exception as exc:
            layers["L2"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                            "secs": round(time.time() - ts, 1)}
            results.append(M.Result("HC-S-L2", "L2", "发布层", M.R["FAIL"],
                                    f"L2 执行中断：{exc}"))

    # ---- L3 呈现断言 ----
    ts = time.time()
    if args.offline or args.no_render:
        layers["L3"] = {"ok": None, "skipped": "offline/no-render"}
    else:
        base, httpd = args.live_base, None
        try:
            if args.serve_local:
                httpd = M._serve(root, args.port)
                base = f"http://127.0.0.1:{args.port}"
            registry = M.load_json(Path(args.registry))
            M.layer_render(root, base, registry, results, coverage,
                           Path(args.out) / "screenshots")
            layers["L3"] = {"ok": True, "secs": round(time.time() - ts, 1)}
        except Exception as exc:
            layers["L3"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                            "secs": round(time.time() - ts, 1)}
            results.append(M.Result("HC-S-L3", "L3", "呈现层", M.R["FAIL"],
                                    f"L3 执行中断：{exc}"))
        finally:
            if httpd:
                httpd.shutdown()

    # ---- L4 资源指纹 ----
    ts = time.time()
    prev = _load(root / SNAP_DIR / "latest.json")
    fp = layer_fingerprint(root, prev)
    layers["L4"] = {**fp, "ok": fp["ok"], "secs": round(time.time() - ts, 1)}
    if fp["missing"]:
        results.append(M.Result("HC-S-L4", "L4", "资源指纹", M.R["FAIL"],
                                f"发布物缺失：{', '.join(fp['missing'])}"))
    if prev is not None and fp["changed_count"] == 0 and fp["new"] == []:
        results.append(M.Result("HC-S-L4s", "L4", "资源指纹", M.R["WARN"],
                                "与上一份快照完全一致：当日可能未产出新数据（连续 3 日出现需查调度）"))

    counts = {k: sum(1 for r in results if r.status == k) for k in M.R}
    verdict = "FAIL" if counts["FAIL"] else ("WARN" if counts["WARN"] else "PASS")

    # ---- L5 心跳 ----
    heartbeat = {
        "execution_id": exec_id,
        "assertion_version": ASSERTION_VERSION,
        "date": eval_date,
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "counts": counts,
        "layers": {k: {kk: vv for kk, vv in v.items() if kk not in ("files",)}
                   for k, v in layers.items()},
        "git_sha": M.git_sha(root),
        "elapsed_secs": round(time.time() - t0, 1),
    }
    hb_path = root / SNAP_DIR / "heartbeat.json"
    _dump(hb_path, heartbeat)
    readback = _load(hb_path)
    hb_ok = bool(readback) and readback.get("execution_id") == exec_id \
        and readback.get("assertion_version") == ASSERTION_VERSION
    layers["L5"] = {"ok": hb_ok, "secs": 0.0,
                    "readback_execution_id": (readback or {}).get("execution_id")}
    heartbeat["layers"] = {k: {kk: vv for kk, vv in v.items() if kk not in ("files",)}
                           for k, v in layers.items()}
    if not hb_ok:
        results.append(M.Result("HC-S-L5", "L5", "心跳", M.R["FAIL"],
                                "心跳回读失败：文件缺失/execution_id 或断言版本不一致"))
        counts = {k: sum(1 for r in results if r.status == k) for k in M.R}
        verdict = "FAIL" if counts["FAIL"] else verdict
        heartbeat.update({"verdict": verdict, "counts": counts})
        _dump(hb_path, heartbeat)

    snap = {
        "execution_id": exec_id,
        "assertion_version": ASSERTION_VERSION,
        "date": eval_date,
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "counts": counts,
        "layers": layers,
        "coverage": coverage,
        "fail_items": [{"code": r.code, "target": r.target, "detail": r.detail}
                       for r in results if r.status == "FAIL"],
        "warn_items": [{"code": r.code, "target": r.target, "detail": r.detail}
                       for r in results if r.status == "WARN"],
    }
    _dump(root / SNAP_DIR / "history" / f"{eval_date}.json", snap)
    _dump(root / SNAP_DIR / "latest.json", snap)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    md = out / f"daily_snapshot_{now.strftime('%Y%m%d_%H%M')}.md"
    lines = [f"# 每日健康快照 {eval_date}", "",
             f"- execution_id：`{exec_id}`",
             f"- 断言版本：`{ASSERTION_VERSION}`",
             f"- 判定：**{verdict}**（PASS {counts['PASS']} / WARN {counts['WARN']} / FAIL {counts['FAIL']} / SKIP {counts['SKIP']}）",
             f"- 耗时：{heartbeat['elapsed_secs']}s｜git {heartbeat['git_sha']}", "",
             "## 五层", "", "| 层 | 结论 | 说明 |", "|---|---|---|"]
    for k in ("L1", "L2", "L3", "L4", "L5"):
        v = layers.get(k, {})
        st = "SKIP" if v.get("ok") is None else ("PASS" if v.get("ok") else "FAIL")
        note = v.get("skipped") or v.get("error") or ""
        if k == "L4":
            note = f"{v.get('file_count', 0)} 个文件，变化 {v.get('changed_count', 0)}，新增 {len(v.get('new', []))}"
        if k == "L5":
            note = f"回读 {v.get('readback_execution_id', '-')}"
        lines.append(f"| {k} | {st} | {note} |")
    if snap["fail_items"]:
        lines += ["", "## FAIL 明细", ""]
        lines += [f"- `{i['code']}` {i['target']}：{i['detail']}" for i in snap["fail_items"]]
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    _log(f"[{verdict}] PASS {counts['PASS']} / WARN {counts['WARN']} / FAIL {counts['FAIL']} / SKIP {counts['SKIP']}")
    _log(f"execution_id={exec_id} assertion_version={ASSERTION_VERSION} elapsed={heartbeat['elapsed_secs']}s")
    for r in results:
        if r.status == "FAIL":
            _log(f"  ✗ {r.code} {r.target}：{r.detail}")
    _log(f"快照：{root / SNAP_DIR / 'latest.json'}")
    _log(f"心跳：{hb_path}")
    _log(f"摘要：{md}")
    return 0 if verdict in ("PASS", "WARN") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[daily-snapshot] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
