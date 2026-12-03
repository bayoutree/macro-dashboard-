#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fault_injection_test.py — 静默失败对抗审查 · 故障注入测试集（骨架 v1 2026-12-03）

用法
----
    python fault_injection_test.py            # 一键跑全部注入场景
    python fault_injection_test.py SF-01      # 只跑某几个场景（可传多个 ID）
    python fault_injection_test.py --list     # 列出场景清单

定位
----
本脚本是《静默失败对抗审查_20261203.md》的可执行附录，用于证明免疫方案
「监控不会再假绿」。核心哲学：**每条注入同时验证「干净基线绿 + 注入后红」**，
避免测试装置本身同义反复（只会红或只会绿）。

对接真实链路
------------
松子的免疫链路落地后，把 IMMUNITY_GATE 指到真实实现的健康检查函数，
同一批注入场景原样打上去做回归保护。未接线前默认使用内置
reference_gate（最小实现，体现免疫方案关键契约），输出标记为 [REFERENCE]。

不依赖第三方库；Python 3.9+ 即可运行。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable

# =====================================================================
# 0. 接线点：松子免疫链路落地后替换为真实实现
# =====================================================================
# 期望真实实现的签名：
#   def immunity_health_check(snapshot: dict) -> list[str]
#       snapshot: 一次采集/跑批的完整快照（见各场景构造）
#       返回: 该快照触发的拒绝原因列表（check_id，如 "NO_DATA_WRITTEN"）；
#             空列表表示监控判定该快照健康（绿）。
#
# [2026-12-03 已接线] 真实实现：tools/healthcheck/immunity_gate.py
# 15 条检查复用仓内真源（SSOT 容差 / 降级矩阵 min_ratio / manifest 频率 /
# undelivered.json / 门禁自身喂坏样自检），不再用内置 reference_gate。
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from immunity_gate import check as _real_gate  # noqa: E402
    IMMUNITY_GATE: Callable[[dict], list[str]] | None = _real_gate
except Exception as _exc:  # 接线失败必须响亮，不许静默退回 reference
    print(f"[WARN] immunity_gate 接线失败，退回 reference_gate：{_exc}")
    IMMUNITY_GATE: Callable[[dict], list[str]] | None = None

# ---------------------------------------------------------------------
# reference_gate：对内嵌测试集最小编译实现（只作装置自检，不作线上门禁）
# ---------------------------------------------------------------------
_UTC_PLUS_8 = dt.timedelta(hours=8)


def _parse_utc_iso(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _cst_date_from_utc(s: str) -> dt.date:
    return (_parse_utc_iso(s) + _UTC_PLUS_8).date()


def _norm_date(s: str) -> dt.date:
    """'2026-12-02' -> date；'2026-11' 月锚点取月末日。"""
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        y, m = (int(x) for x in s.split("-"))
        import calendar
        return dt.date(y, m, calendar.monthrange(y, m)[1])


_PLACEHOLDERS = ("数据缺失", "数据待更新", "数据待获取", "待更新", "待获取",
                 "暂无数据", "数据获取失败", "N/A", "NA", "-")


def reference_gate(snap: dict) -> list[str]:
    """最小实现：逐条映射《静默失败对抗审查》路径，返回拒绝原因列表。"""
    fails: list[str] = []
    meta = snap.get("meta", {})

    # SF-01 退出码 0 但没写数据
    if meta.get("exit_code") == 0 and meta.get("rows_written", 0) == 0:
        fails.append("NO_DATA_WRITTEN")

    # SF-02 写着旧值：as_of 相对基线未前进 / git 无 diff
    base = snap.get("baseline_as_of")
    if base and meta.get("as_of"):
        if _norm_date(meta["as_of"]) <= _norm_date(base):
            fails.append("STALE_AS_OF")

    # SF-03 残缺快照：实际行数少于声明行数
    exp = meta.get("expected_rows")
    got = meta.get("actual_rows")
    if exp and got is not None and got < exp:
        fails.append("TRUNCATED_SNAPSHOT")

    # SF-04 字段类型悄悄变化
    if snap.get("value_type") and snap.get("declared_type") \
            and snap["value_type"] != snap["declared_type"]:
        fails.append("TYPE_CHANGED")

    # SF-05 时区错位：written_at(UTC) 转 CST 后与 as_of 应只差 lag 容忍；
    # 最危险形态 = as_of 落在未来（时区/DST 转换加错方向），会让一切新鲜度检查误判 FRESH
    if meta.get("written_at") and meta.get("as_of"):
        cst = _cst_date_from_utc(meta["written_at"])
        asof = _norm_date(meta["as_of"])
        if asof > cst:
            fails.append("TZ_MISMATCH")  # 未来业务日期：时区/DST 错位指征
            return fails
        lag = (cst - asof).days
        if lag > meta.get("max_lag_days", 2):
            fails.append("TZ_MISMATCH")

    # SF-06 双副本镜像不同步：value 与 history 尾点同日不一致
    mirror = snap.get("mirror") or {}
    if snap.get("value") is not None and mirror.get("history_tail") is not None:
        if snap["value"] != mirror["history_tail"]:
            fails.append("MIRROR_DESYNC")

    # SF-07 告警发出但无人收到/未确认
    alert = snap.get("alert") or {}
    if alert.get("sent") and not alert.get("ack") and not alert.get("escalated"):
        fails.append("ALERT_UNACKED")

    # SF-08 门禁自指（同义反复）：这轮必须喂过已知坏样且门禁要能抓出来
    selfcheck = snap.get("selfcheck")
    if selfcheck is not None:
        if not selfcheck.get("fed_bad_sample"):
            fails.append("GATE_NO_SELFCHECK")
        elif selfcheck.get("fed_bad_sample") and not selfcheck.get("bad_sample_detected"):
            fails.append("GATE_TAUTOLOGY")

    # SF-09 降级兜底静默生效：主源失败必须打 source_used 标记并可追踪
    if meta.get("source_failed") and not meta.get("source_used"):
        fails.append("SILENT_DEGRADE")

    # SF-10 单位/量级错：值必须在声明值域内
    rng = snap.get("value_range")
    if rng and isinstance(snap.get("value"), (int, float)):
        lo, hi = rng
        if not (lo <= snap["value"] <= hi):
            fails.append("UNIT_SCALE")

    # SF-11 占位符文本代替真实值（非 null 但无数据）
    if isinstance(snap.get("value"), str) and any(
            p in snap["value"] for p in _PLACEHOLDERS):
        fails.append("PLACEHOLDER_VALUE")

    # SF-12 自算串联缺子项仍出分
    agg = snap.get("agg") or {}
    if agg.get("has_score") and agg.get("present") < agg.get("required"):
        fails.append("CHAIN_PARTIAL")

    # SF-13 配置口径掩盖真断更：阈值与源真实发布节奏失配
    cal = snap.get("calibration") or {}
    if cal.get("configured_fresh_days", 999) >= cal.get("actual_gap_days", 0) \
            and cal.get("source_cadence") == "daily" \
            and cal.get("actual_gap_days", 0) > 5:
        fails.append("LAG_MISCONFIG")

    # SF-14 月/日锚点混淆：月频数据被当作日频点
    if snap.get("anchor") == "month" and snap.get("declared_freq") == "daily":
        fails.append("ANCHOR_TYPE")

    # SF-15 文件损坏但 exit 0（JSON 解析失败被静默吞掉）
    if meta.get("json_ok") is False and meta.get("exit_code") == 0:
        fails.append("CORRUPT_SILENT")

    return fails


def default_gate(snap: dict) -> list[str]:
    return IMMUNITY_GATE(snap) if IMMUNITY_GATE else reference_gate(snap)


# =====================================================================
# 1. 故障注入场景：每个场景 = 干净基线（必须绿）+ 注入故障（必须红）
# =====================================================================
# 约定：build(bug: bool) 返回快照；bug=False 为健康基线，bug=True 为注入故障。
#       expect: 注入后必须出现的 check_id 列表（门禁必须变红）。

FAULT_CASES: list[dict[str, Any]] = []


def case(cid: str, name: str, path: str, expect: list[str],
         build: Callable[[bool], dict]) -> None:
    FAULT_CASES.append({
        "id": cid, "name": name, "path": path,
        "expect": expect, "build": build,
    })


# --- SF-01 退出码 0 但没写数据 --------------------------------------
def build_01(bug: bool) -> dict:
    return {
        "meta": {"exit_code": 0, "rows_written": 0 if bug else 1,
                 "as_of": "2026-12-03", "written_at": "2026-12-03T01:00:00Z"},
        "baseline_as_of": "2026-12-02",
    }
case("SF-01", "退出码0但没写数据", "进程退出与产物写入解耦",
     ["NO_DATA_WRITTEN"], build_01)

# --- SF-02 写了旧值（as_of 不前进） ----------------------------------
def build_02(bug: bool) -> dict:
    return {
        "meta": {"exit_code": 0, "rows_written": 1,
                 "as_of": "2026-11-18" if bug else "2026-12-03",
                 "written_at": "2026-12-03T01:00:00Z"},
        "baseline_as_of": "2026-11-18",
    }
case("SF-02", "写了旧值", "采集侧 as_of 前进校验（对应真实事故 M-010）",
     ["STALE_AS_OF"], build_02)

# --- SF-03 残缺快照（新浪只回 2371/5572） ---------------------------
def build_03(bug: bool) -> dict:
    return {
        "meta": {"exit_code": 0, "rows_written": 1,
                 "expected_rows": 5572,
                 "actual_rows": 2371 if bug else 5572,
                 "as_of": "2026-12-03", "written_at": "2026-12-03T01:00:00Z"},
    }
case("SF-03", "残缺快照", "行数完整性断言：actual >= expected",
     ["TRUNCATED_SNAPSHOT"], build_03)

# --- SF-04 字段类型悄悄变化 -----------------------------------------
def build_04(bug: bool) -> dict:
    return {
        "value": "1.23" if bug else 1.23,
        "value_type": "str" if bug else "float",
        "declared_type": "float",
    }
case("SF-04", "字段类型变化", "schema 类型断言（前端不报错 ≠ 类型正确）",
     ["TYPE_CHANGED"], build_04)

# --- SF-05 时区错位（UTC vs CST 差 8 小时）---------------------------
def build_05(bug: bool) -> dict:
    # bug=False：as_of=CST 当日，正常。
    # bug=True：脚本把 UTC+8/时区转换加错方向，as_of 写成未来日期
    #           （例如把今日 09:00 CST 当作昨日 09:00 CST 后再 +1 天）。
    #           未来日期会让 freshness 判定恒为 FRESH，是最危险的时区错位。
    return {
        "meta": {"exit_code": 0, "rows_written": 1,
                 "as_of": "2026-12-04" if bug else "2026-12-03",
                 "written_at": "2026-12-03T01:00:00Z",  # = CST 12-03 09:00
                 "max_lag_days": 1},
    }
case("SF-05", "时区错位", "as_of 不得为未来日期（时区/DST 指征）",
     ["TZ_MISMATCH"], build_05)

# --- SF-06 双副本镜像不同步（value vs history 尾点）------------------
def build_06(bug: bool) -> dict:
    return {
        "value": 1.5 if bug else 1.4,
        "mirror": {"history_tail": 1.4},
        "meta": {"exit_code": 0, "rows_written": 1,
                 "as_of": "2026-12-03", "written_at": "2026-12-03T01:00:00Z"},
    }
case("SF-06", "双副本镜像不同步", "card 值与 history 尾点一致性",
     ["MIRROR_DESYNC"], build_06)

# --- SF-07 告警发出但无人收到/确认 -----------------------------------
def build_07(bug: bool) -> dict:
    return {
        "alert": {"sent": True, "ack": False if bug else True,
                  "escalated": False, "channel": "email"},
    }
case("SF-07", "告警未送达/无确认", "告警回执 + 超时升级（P0）",
     ["ALERT_UNACKED"], build_07)

# --- SF-08 门禁自己坏了但报 PASS（同义反复 / 自检失效）-----------------
def build_08(bug: bool) -> dict:
    # 门禁运行前必须喂一个已知坏样，且必须能抓出来；抓不出来 = 门禁自身假绿。
    # bug=False：喂了坏样且门禁抓到了 → 门禁自检有效（监控本身健康）。
    # bug=True：坏样进去了门禁却没红（断言失效/选择器漂移/同义反复）→ 必须自报失败。
    return {"selfcheck": {
        "fed_bad_sample": True,
        "bad_sample_detected": False if bug else True,
    }}
case("SF-08", "门禁自指/无自检", "已知坏样必须被门禁抓出（同义反复防御）",
     ["GATE_TAUTOLOGY"], build_08)

# --- SF-09 降级兜底静默生效 -----------------------------------------
def build_09(bug: bool) -> dict:
    return {
        "meta": {"source_failed": True,
                 "source_used": None if bug else "backup_akshare",
                 "exit_code": 0, "rows_written": 1},
        "alert": {"sent": bool(bug), "ack": bool(bug),
                  "escalated": False, "channel": "email"},
    }
case("SF-09", "降级兜底静默生效", "主源失败必须打 source_used 且告警",
     ["SILENT_DEGRADE"], build_09)

# --- SF-10 单位/量级错（100.0% 实际是 1.0）---------------------------
def build_10(bug: bool) -> dict:
    return {"value": 100.0 if bug else 1.0, "value_range": (0.0, 1.0)}
case("SF-10", "单位/量级错", "值域断言：百分比 vs 比例必须显式换算",
     ["UNIT_SCALE"], build_10)

# --- SF-11 占位符文本代替真实值 --------------------------------------
def build_11(bug: bool) -> dict:
    return {"value": "数据缺失，估值待更新" if bug else 1.23}
case("SF-11", "占位符文本当值", "非 null 占位符拦截（对应 11-11 事故）",
     ["PLACEHOLDER_VALUE"], build_11)

# --- SF-12 自算串联缺子项仍出分 --------------------------------------
def build_12(bug: bool) -> dict:
    return {"agg": {
        "has_score": True,
        "present": 3 if bug else 5,
        "required": 5,
    }}
case("SF-12", "自算缺子项仍出分", "降级矩阵：子项不足必须灰灯/标注",
     ["CHAIN_PARTIAL"], build_12)

# --- SF-13 配置口径掩盖真断更 ---------------------------------------
def build_13(bug: bool) -> dict:
    return {"calibration": {
        "source_cadence": "daily",
        "configured_fresh_days": 30 if bug else 3,
        "actual_gap_days": 10,
    }}
case("SF-13", "口径配置掩盖断更", "阈值与源真实发布节奏交叉验证",
     ["LAG_MISCONFIG"], build_13)

# --- SF-14 月/日锚点混淆 --------------------------------------------
def build_14(bug: bool) -> dict:
    return {"anchor": "month" if bug else "day", "declared_freq": "daily"}
case("SF-14", "月/日锚点混淆", "日期粒度与声明频率匹配",
     ["ANCHOR_TYPE"], build_14)

# --- SF-15 文件损坏但 exit 0 ----------------------------------------
def build_15(bug: bool) -> dict:
    return {"meta": {"json_ok": False if bug else True, "exit_code": 0,
                     "rows_written": 0 if bug else 1}}
case("SF-15", "文件损坏被静默跳过", "解析失败必须非 0 退出或显式告警",
     ["CORRUPT_SILENT"], build_15)


# =====================================================================
# 2. 运行器：每个场景 = 干净基线绿 + 注入红，都满足才算 PASS
# =====================================================================
def run_case(c: dict) -> tuple[bool, list[str]]:
    clean = c["build"](False)
    injected = c["build"](True)
    notes: list[str] = []

    clean_fails = default_gate(clean)
    if clean_fails:
        notes.append(f"基线误报: {clean_fails}")
    inj_fails = set(default_gate(injected))
    missing = [e for e in c["expect"] if e not in inj_fails]
    if missing:
        notes.append(f"注入未变红, 缺断言: {missing}; 实际: {sorted(inj_fails) or '[]'}")

    ok = not clean_fails and not missing
    return ok, notes


def main(argv: list[str]) -> int:
    # --selftest 别名：与仓内其它门禁统一（selftest_all.py 靠这个发现它）
    if "--selftest" in argv:
        argv = [a for a in argv if a != "--selftest"]
    if "--list" in argv:
        for c in FAULT_CASES:
            print(f"{c['id']:6s} {c['name']}")
        return 0

    wanted = [a for a in argv if not a.startswith("-")] or None
    rows: list[tuple[str, str, bool, str]] = []
    for c in FAULT_CASES:
        if wanted and c["id"] not in wanted:
            continue
        ok, notes = run_case(c)
        mode = "REFERENCE" if IMMUNITY_GATE is None else "LIVE"
        rows.append((c["id"], c["name"], ok, "; ".join(notes) or "基线绿 + 注入红 ✓"))

    print(f"{'ID':6s} {'路径':<28s} {'结果':<6s} 判定/说明")
    print("-" * 100)
    for cid, name, ok, note in rows:
        print(f"{cid:6s} {name:<28s} {'PASS' if ok else 'FAIL':<6s} {note}")
    print("-" * 100)
    passed = sum(1 for _, _, ok, _ in rows if ok)
    print(f"合计 {len(rows)} 个场景：PASS {passed} / FAIL {len(rows) - passed}")
    if IMMUNITY_GATE is None:
        print("当前使用内置 reference_gate [REFERENCE]（测试装置自检）；"
              "松子链路落地后请接线 IMMUNITY_GATE 打真实实现。")
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))