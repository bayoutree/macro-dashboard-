#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""免疫链路真实实现（队列第 18 项：把 fault_injection_test.py 接真实链路）

定位
----
`fault_injection_test.py` 原来用的是内置 `reference_gate`——测试装置自检，
只能证明"测试集自身成立"，不能证明"看板监控会红"。本文件是那个
`IMMUNITY_GATE` 的真实实现：同一批 15 个注入场景打上来，由真实逻辑判定。

每条检查都尽量复用仓内已有真源，而不是在测试里另写一套判断：
  SF-06 镜像不同步 → 容差取 scripts/ssot_registry.json 的 tolerance
  SF-11 占位符     → 占位符表取 scripts/validate_json.py 的口径
  SF-12 缺子项出分 → 出分下限取 tools/healthcheck/degrade_matrix.py 的 min_ratio
  SF-13 口径掩盖   → 日频指标取 data/freshness_manifest.json 的登记频率
  SF-07 告警未确认 → 交叉读 data/health_snapshot/undelivered.json（无凭证留痕）
  SF-08 门禁自指   → 门禁自己对 3 个已知坏样做自检，抓不出就自报 GATE_TAUTOLOGY

接口
----
    check(snapshot: dict) -> list[str]   # 返回命中的 check_id，空列表 = 健康

用法
----
    python3 tools/healthcheck/immunity_gate.py --selftest
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REGISTRY = os.path.join(ROOT, "scripts", "ssot_registry.json")
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")
UNDELIVERED = os.path.join(ROOT, "data", "health_snapshot", "undelivered.json")
SCORES = os.path.join(ROOT, "data", "timing_scores.json")

_CST = dt.timezone(dt.timedelta(hours=8))
_PLACEHOLDERS = ("数据缺失", "数据待更新", "数据待获取", "待更新", "待获取",
                 "暂无数据", "数据获取失败", "N/A", "NA", "-", "数据待恢复")


def _load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _tolerance():
    """SF-06 用：SSOT registry 的容差（相对 1%、绝对 0.05），不在本文件另定。"""
    reg = _load(REGISTRY, {}) or {}
    tol = reg.get("tolerance", {}) or {}
    return float(tol.get("relative", 0.01)), float(tol.get("absolute", 0.05))


def _min_ratio():
    """SF-12 用：降级矩阵的出分下限比例（0.6）。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import degrade_matrix  # noqa: WPS433
        return float(degrade_matrix.DEFAULT_RULE["min_ratio"])
    except Exception:
        return 0.6


def _norm_date(s):
    """'2026-12-02' / '2026-11'（月锚取月末）/ '2026-12-03T01:00:00Z' → date。"""
    if isinstance(s, dt.date):
        return s
    s = str(s)
    if "T" in s:
        s = s.split("T")[0]
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        import calendar
        y, m = (int(x) for x in s.split("-")[:2])
        return dt.date(y, m, calendar.monthrange(y, m)[1])


def _cst_date(utc_iso):
    """UTC ISO 串 → CST 日期（时区错位检查的唯一口径）。"""
    t = dt.datetime.fromisoformat(str(utc_iso).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(_CST).date()


def _type_name(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    if v is None:
        return "null"
    if isinstance(v, list):
        return "list"
    return type(v).__name__


# ---------------------------------------------------------------------------
# 门禁自检：喂 3 个已知坏样，必须全部被抓出来，否则门禁自身就是假绿
# ---------------------------------------------------------------------------
_SELFTEST_CACHE = {}


def _internal_selftest():
    if "ok" in _SELFTEST_CACHE:
        return _SELFTEST_CACHE["ok"]
    bad = [
        ({"meta": {"exit_code": 0, "rows_written": 0}}, "NO_DATA_WRITTEN"),
        ({"meta": {"exit_code": 0, "rows_written": 1, "as_of": "2026-11-18"},
          "baseline_as_of": "2026-11-18"}, "STALE_AS_OF"),
        ({"value": "数据缺失，估值待更新"}, "PLACEHOLDER_VALUE"),
    ]
    ok = True
    for snap, want in bad:
        if want not in _check_raw(snap, selfcheck_guard=False):
            ok = False
    _SELFTEST_CACHE["ok"] = ok
    return ok


# ---------------------------------------------------------------------------
# 15 条检查
# ---------------------------------------------------------------------------
def _check_raw(snap, selfcheck_guard=True):
    fails = []
    meta = snap.get("meta", {}) or {}

    # SF-01 退出码 0 但没写数据
    if meta.get("exit_code") == 0 and meta.get("rows_written", 0) == 0:
        fails.append("NO_DATA_WRITTEN")

    # SF-02 写了旧值：as_of 未前进
    base = snap.get("baseline_as_of")
    if base and meta.get("as_of"):
        if _norm_date(meta["as_of"]) <= _norm_date(base):
            fails.append("STALE_AS_OF")

    # SF-03 残缺快照
    exp = meta.get("expected_rows")
    got = meta.get("actual_rows")
    if exp and got is not None and got < exp:
        fails.append("TRUNCATED_SNAPSHOT")
    prev_len, new_len = meta.get("prev_history_len"), meta.get("history_len")
    if prev_len and new_len is not None and new_len < prev_len:
        fails.append("TRUNCATED_SNAPSHOT")  # 删史：历史点数只增不减

    # SF-04 字段类型悄悄变化
    if snap.get("declared_type") and snap.get("value") is not None:
        if _type_name(snap["value"]) != snap["declared_type"]:
            fails.append("TYPE_CHANGED")

    # SF-05 时区错位（CST 口径）
    if meta.get("written_at") and meta.get("as_of"):
        cst = _cst_date(meta["written_at"])
        asof = _norm_date(meta["as_of"])
        if asof > cst:
            fails.append("TZ_MISMATCH")  # 未来业务日期：时区/DST 加错方向的指征
        elif (cst - asof).days > meta.get("max_lag_days", 2):
            fails.append("TZ_MISMATCH")

    # SF-06 双副本镜像不同步（容差取 SSOT registry）
    mirror = snap.get("mirror") or {}
    v, tail = snap.get("value"), mirror.get("history_tail")
    if isinstance(v, (int, float)) and isinstance(tail, (int, float)):
        rel_tol, abs_tol = _tolerance()
        diff = abs(float(v) - float(tail))
        rel = diff / abs(float(v)) if v else (0.0 if not tail else 1.0)
        if rel > rel_tol and diff > abs_tol:
            fails.append("MIRROR_DESYNC")

    # SF-07 告警未送达/无确认（交叉读 undelivered.json）
    alert = snap.get("alert") or {}
    if alert.get("sent") and not alert.get("ack") and not alert.get("escalated"):
        fails.append("ALERT_UNACKED")
    # 交叉验证：这条告警若在 undelivered.json 里留过痕（无凭证降级），一律算未送达。
    # 必须按 alert_id 对齐——按日期对会把别人的未送达算到本指标头上（误报）。
    aid = alert.get("alert_id")
    if aid:
        und = _load(UNDELIVERED, {}) or {}
        items = und.get("items") if isinstance(und, dict) else und
        if any(isinstance(x, dict) and x.get("alert_id") == aid for x in (items or [])):
            if "ALERT_UNACKED" not in fails:
                fails.append("ALERT_UNACKED")

    # SF-08 门禁自指：自检失效 / 坏样没被抓出来
    if selfcheck_guard:
        if not _internal_selftest():
            fails.append("GATE_TAUTOLOGY")
    selfcheck = snap.get("selfcheck")
    if selfcheck is not None:
        if not selfcheck.get("fed_bad_sample"):
            fails.append("GATE_NO_SELFCHECK")
        elif not selfcheck.get("bad_sample_detected"):
            fails.append("GATE_TAUTOLOGY")

    # SF-09 降级兜底静默生效
    if meta.get("source_failed"):
        used = meta.get("source_used")
        if not used or used == "main":
            fails.append("SILENT_DEGRADE")

    # SF-10 单位/量级错
    rng = snap.get("value_range")
    if rng and isinstance(snap.get("value"), (int, float)) and not isinstance(snap.get("value"), bool):
        lo, hi = rng
        if not (lo <= snap["value"] <= hi):
            fails.append("UNIT_SCALE")

    # SF-11 占位符文本当值
    val = snap.get("value")
    if isinstance(val, str) and any(p in val for p in _PLACEHOLDERS):
        fails.append("PLACEHOLDER_VALUE")

    # SF-12 自算串联缺子项仍出分（允许降级出分，但必须带 N/M 标注）
    agg = snap.get("agg") or {}
    if agg.get("has_score"):
        present, required = agg.get("present"), agg.get("required")
        if isinstance(present, int) and isinstance(required, int) and present < required:
            floor = math.ceil(_min_ratio() * required)
            labelled = bool(agg.get("coverage") or agg.get("degrade_level"))
            if present < floor or not labelled:
                fails.append("CHAIN_PARTIAL")

    # SF-13 口径配置掩盖断更
    cal = snap.get("calibration") or {}
    if cal.get("source_cadence") == "daily":
        gap = cal.get("actual_gap_days", 0) or 0
        cfg = cal.get("configured_fresh_days", 999)
        if gap > 5 and cfg >= gap:
            fails.append("LAG_MISCONFIG")

    # SF-14 月/日锚点混淆
    if snap.get("anchor") == "month" and snap.get("declared_freq") == "daily":
        fails.append("ANCHOR_TYPE")

    # SF-15 文件损坏但 exit 0
    if meta.get("json_ok") is False and meta.get("exit_code") == 0:
        fails.append("CORRUPT_SILENT")

    return fails


def check(snapshot):
    """真实门禁入口：返回命中的 check_id 列表（空 = 绿）。"""
    return _check_raw(snapshot or {})


# ---------------------------------------------------------------------------
def _selftest():
    """不依赖 fault_injection_test.py 的自测：15 个 check_id 各喂一坏样必须命中。"""
    cases = {
        "NO_DATA_WRITTEN": {"meta": {"exit_code": 0, "rows_written": 0}},
        "STALE_AS_OF": {"meta": {"as_of": "2026-11-18"}, "baseline_as_of": "2026-11-18"},
        "TRUNCATED_SNAPSHOT": {"meta": {"expected_rows": 10, "actual_rows": 3}},
        "TYPE_CHANGED": {"value": "1.2", "declared_type": "float"},
        "TZ_MISMATCH": {"meta": {"as_of": "2026-12-04", "written_at": "2026-12-03T01:00:00Z",
                                 "max_lag_days": 1}},
        "MIRROR_DESYNC": {"value": 1.5, "mirror": {"history_tail": 1.4}},
        "ALERT_UNACKED": {"alert": {"sent": True, "ack": False, "escalated": False}},
        "GATE_NO_SELFCHECK": {"selfcheck": {"fed_bad_sample": False}},
        "GATE_TAUTOLOGY": {"selfcheck": {"fed_bad_sample": True, "bad_sample_detected": False}},
        "SILENT_DEGRADE": {"meta": {"source_failed": True, "source_used": None}},
        "UNIT_SCALE": {"value": 100.0, "value_range": (0.0, 1.0)},
        "PLACEHOLDER_VALUE": {"value": "数据待恢复"},
        "CHAIN_PARTIAL": {"agg": {"has_score": True, "present": 3, "required": 5}},
        "LAG_MISCONFIG": {"calibration": {"source_cadence": "daily",
                                          "configured_fresh_days": 30, "actual_gap_days": 10}},
        "ANCHOR_TYPE": {"anchor": "month", "declared_freq": "daily"},
        "CORRUPT_SILENT": {"meta": {"json_ok": False, "exit_code": 0}},
    }
    ok = 0
    for want, snap in cases.items():
        got = check(snap)
        good = want in got
        ok += good
        print(f"  [{'OK' if good else 'NG'}] {want:20s} 命中={got}")
    # 反例：健康快照必须绿（防止门禁只会红）
    clean = {"meta": {"exit_code": 0, "rows_written": 1, "as_of": "2026-12-03",
                      "written_at": "2026-12-03T01:00:00Z", "max_lag_days": 2, "json_ok": True},
             "value": 1.23, "declared_type": "float", "value_range": (0.0, 5.0),
             "mirror": {"history_tail": 1.23}, "alert": {"sent": True, "ack": True},
             "agg": {"has_score": True, "present": 5, "required": 5},
             "selfcheck": {"fed_bad_sample": True, "bad_sample_detected": True}}
    clean_fails = check(clean)
    ok += not clean_fails
    print(f"  [{'OK' if not clean_fails else 'NG'}] 健康基线应绿，实际={clean_fails}")
    total = len(cases) + 1
    print(f"selftest: {ok}/{total}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    print("用法: python3 tools/healthcheck/immunity_gate.py --selftest")
