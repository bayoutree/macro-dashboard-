#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""history 内部突变门禁（G20 扩展 / D-051）

背景（2026-12-03 CIO 裁决）：
`credit_spread_ig` 在 2025-12-02 从 0.82 直接跳到 3.5873、2026-09-03 又跳回 0.81——
两次断崖都在**序列内部**，而 G20 只看跨日末点环比，`freshness_gate` 只看末点新旧，
`history_guard` 只看点数增减，三道门禁没有一道会看一眼「中间那段是不是疯了」。
于是 358bp（危机水平）在 layer_3 信用环境里挂了 8 个月，真值 81bp（宽松）。

判据：
  相邻两点（日频 gap ≤ 7 自然日、周频 ≤14、月频 ≤50、季频 ≤120）之间
  |Δ| / |前值| > 50% → FAIL。
  gap 超阈值的不判（年度锚点 2020-01-01→2021-01-01 这类稀疏点是另一类问题，
  用 gap 阈值区分，避免把「一年一跳」当成数据错）。

豁免：`data/history_jump_exempt.json`，每条 {file, id|path, date, reason, expires_at}
  · 到期（expires_at < 今天）自动失效 → 重新 FAIL（G19：台账必须有期限，不得继承）
  · 只有「真市场事件」才配豁免，且 reason 必须给出可核对的证据（如 SP500 当日跌幅）

用法：
  python3 tools/healthcheck/history_jump_gate.py            # 全量扫 manifest
  python3 tools/healthcheck/history_jump_gate.py --json out.json
  python3 tools/healthcheck/history_jump_gate.py --selftest
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MANIFEST = ROOT / "data" / "freshness_manifest.json"
EXEMPT = ROOT / "data" / "history_jump_exempt.json"
SECOND_ORDER = ROOT / "data" / "second_order_checks.json"   # G32 二阶量专用判据
BASELINE = ROOT / "data" / "history_jump_baseline.json"   # 首见日台账（区分「新出现」与「存量」）

THRESHOLD = 0.50
MAX_GAP_DAYS = {"daily": 7, "weekly": 14, "monthly": 50, "quarterly": 120, "annual": 400}
DEFAULT_GAP = 7


def _load(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


_MISSING = object()


_NAME_SEL = __import__("re").compile(r"^(\w+)\[name=(.+)\]$")


def deep_get(doc, path: str):
    cur = doc
    for seg in (path or "").split("."):
        if not seg:
            continue
        if seg.endswith("[]"):
            seg = seg[:-2]
        _m = _NAME_SEL.match(seg)
        if _m and isinstance(cur, dict):
            # [D-052 附四] 按 name 定位数组元素：indicators[name=TFP 5年均值]
            _lst = cur.get(_m.group(1))
            if not isinstance(_lst, list):
                return _MISSING
            for _el in _lst:
                if isinstance(_el, dict) and _el.get("name") == _m.group(2):
                    cur = _el
                    break
            else:
                return _MISSING
            continue
        if isinstance(cur, dict):
            if seg not in cur:
                return _MISSING
            cur = cur[seg]
        elif isinstance(cur, list):
            if not cur or not isinstance(cur[0], dict) or seg not in cur[0]:
                return _MISSING
            cur = cur[0][seg]
        else:
            return _MISSING
    return cur


def _expand_star(doc, path: str) -> list:
    """把含 `*` 的路径展开为具体路径列表（`*` 对应 dict 的每个 key）。

    此前 jump_gate 不支持 `*`，而 freshness_manifest 里 timing_* 六个分组条目用的就是
    `dimensions.xxx.indicators.*.history` → deep_get 不可达 → 这六组（几十条子序列）
    一处断崖都没查过，却仍在 scanned 里占名额（D-052 附四 G24 分母自证抓出）。
    """
    if "*" not in (path or ""):
        return [path]
    paths = [""]
    for part in (path or "").split("."):
        new = []
        for pre in paths:
            node = _mini_get(doc, pre) if pre else doc
            if part == "*":
                if isinstance(node, dict):
                    for k in node:
                        new.append(f"{pre}.{k}" if pre else str(k))
            else:
                new.append(f"{pre}.{part}" if pre else part)
        paths = new
    return paths


def points_of(node, value_keys=()) -> list:
    """从节点取 [{date,value}]：支持「列表本身」与「带 history 的 dict」。

    value_keys：manifest 条目声明的 value_path 尾段（如 iv_index）。旧实现只认
    value/close/score/ratio 白名单 —— 白名单外的序列「登记了但 0 个点可解析」，
    在 G24 分母自证里表现为「登记未查」，与「未登记=没监测」是同一类幻影。
    判据必须跟对象同源：登记里写了 value_path，就用它取数。
    """
    if isinstance(node, dict):
        node = node.get("history")
    if not isinstance(node, list):
        return []
    out = []
    for x in node:
        if not isinstance(x, dict):
            continue
        d = x.get("date") or x.get("period")
        # [D-052 附四] 值字段不止 value/close：feargreed 用 score、市场宽度用 ratio，
        # 旧实现只认 value/close → 这类序列「登记了但 0 个点可解析」，等于没查
        v = None
        for _k in ("value", "close", "score", "ratio") + tuple(k for k in value_keys if k):
            if isinstance(x.get(_k), (int, float)):
                v = x.get(_k)
                break
        if d is None or not isinstance(v, (int, float)):
            continue
        out.append({"date": str(d)[:10], "value": float(v)})
    out.sort(key=lambda x: x["date"])
    return out


_RE_YEAR = __import__("re").compile(r"^(\d{4})$")
_RE_QTR = __import__("re").compile(r"^(\d{4})Q([1-4])$")


def _d(s: str):
    # [D-052 附四] 年频/季频锚点必须能解析，否则整条序列被静默跳过
    # （旧实现只认 %Y-%m-%d/%Y-%m，"2024"/"2026Q3" 解析失败 → 该序列 0 处断崖被检查，
    #  与「未登记 = 没监测」是同一类幻影：登记了、看着在 scanned 里，其实一处没查）
    _m = _RE_YEAR.match(s)
    if _m:
        return dt.date(int(_m.group(1)), 12, 31)
    _m = _RE_QTR.match(s)
    if _m:
        _q = int(_m.group(2))
        return dt.date(int(_m.group(1)), _q * 3, 30 if _q in (2, 3) else 31)
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y-%m-%dT%H:%M:%S"):
        try:
            return dt.datetime.strptime(s[:len(fmt.replace("%Y", "0000"))], fmt).date()
        except Exception:
            continue
    return None


SPIKE_MULT = 12.0


def find_jumps(points: list, max_gap: int, threshold: float = THRESHOLD,
               spike_mult: float = SPIKE_MULT) -> list:
    """相邻点（gap ≤ max_gap 天）相对变化超阈值 **且** 是序列自身噪声的极端离群 → 列出。

    只看相对变化会把「本来就在 0-100 之间乱跳的分位/评分序列」全部误报
    （fear_greed 单日 1.19→21.83 是 +1734%，但那是分位口径的正常抖动）。
    所以加第二道判据：本次跳变幅度必须是该序列自身相邻变动的 12 倍中位数以上
    ——即「相对于它自己的日常噪声是离群的」。IG 利差中位日变动 0.01%，
    断崖 2.76% = 276 倍 → 命中；分位序列中位日变动 3.57 点，跳 20 点 = 5.6 倍 → 放过。
    """
    deltas = [abs(b["value"] - a["value"]) for a, b in zip(points, points[1:])]
    base = statistics.median(deltas) if deltas else 0.0
    # 序列自身量级：|prev| 小于量级的 10% 时，相对变化率没有意义（跨零附近 0.03→0.35 就是 +1000%）
    scale = statistics.median([abs(x["value"]) for x in points]) if points else 0.0
    out = []
    for prev, cur in zip(points, points[1:]):
        d0, d1 = _d(prev["date"]), _d(cur["date"])
        if d0 is None or d1 is None:
            continue
        gap = (d1 - d0).days
        if gap <= 0 or gap > max_gap:
            continue
        p = prev["value"]
        if p == 0:
            continue
        if p * cur["value"] < 0:      # 跨零跳变：分红率−国债这类序列本就会穿零，相对变化率无意义
            continue
        if scale > 0 and abs(p) < 0.1 * scale:
            continue
        ratio = abs(cur["value"] - p) / abs(p)
        if ratio <= threshold:
            continue
        delta = abs(cur["value"] - p)
        # 相对自身噪声的离群判定（base=0 的极平稳序列：任何跳变都算离群）
        if base > 0 and delta <= spike_mult * base:
            continue
        out.append({"from": prev["date"], "from_value": p, "to": cur["date"],
                    "to_value": cur["value"], "gap_days": gap,
                    "change_pct": round(ratio * 100, 1),
                    "x_median": round(delta / base, 1) if base > 0 else None})
    return out


def load_exempt() -> list:
    doc = _load(EXEMPT, {}) or {}
    rows = doc.get("items") if isinstance(doc, dict) else doc
    return rows if isinstance(rows, list) else []


def series_verdict(item: dict, rows: list, sub: str = "") -> str:
    """系列级定性（口径不适合相对判据）→ 返回原因；无则空串。

    只接受 `kind="series"` + `verdict="ignore_derived"`，且必须写 reason。
    这类序列（0-100 滚动分位、同比增速）的相对变化率本身没有意义，
    硬套 50% 阈值只会把正常抖动报成断崖——放行的是**判据不适配**，不是数据正确。
    真正的数值正确性由值域校验（unit_check）与末点核对负责。
    """
    for r in rows:
        if not isinstance(r, dict) or r.get("kind") != "series":
            continue
        if r.get("verdict") != "ignore_derived" or not r.get("reason"):
            continue
        key = r.get("id") or ""
        if key and key != (item.get("id") or ""):
            continue
        # [D-052 附四] 支持按子序列放行：分组条目里只有个别子序列判据不适配，
        # 不能因为一条就把整个维度放行（那会把该维其余子序列一并变成盲区）
        want_sub = r.get("sub") or ""
        if want_sub and want_sub not in (sub or ""):
            continue
        if r.get("file") and r["file"] != item.get("file"):
            continue
        return f"系列级放行（{r.get('verdict')}）：{r.get('reason')}"
    return ""


# ------------------------------------------------------------------ G32 二阶量专用判据
# CIO 2026-12-04：'判据不适配我认，但免检我不接受'。
# 波动率/增速这类二阶量套 ±50% 相对阈值只会误报，但整条系列放行等于免检——
# 而 realized_volatility 旧序列错了几年没被发现，正是免检的后果（31 vs 14，差一倍多，
# 落在 0-150% 合法区间里，值域校验、断更检查、jump 相对阈值三道全拦不住）。
# 换检法而不是免检：跳变必须有**当日实际行情**支撑，回查驱动序列的真实涨跌。

def load_second_order(path: Path | None = None) -> list:
    doc = _load(path or SECOND_ORDER, {}) or {}
    rows = doc.get("items") if isinstance(doc, dict) else doc
    return [r for r in (rows or []) if isinstance(r, dict)]


def second_order_rule(item: dict, rules: list, sub: str = "") -> dict | None:
    """按 id/file/sub 匹配二阶量判据；无则 None。"""
    for r in rules:
        if r.get("id") and r["id"] != (item.get("id") or ""):
            continue
        if r.get("file") and r["file"] != item.get("file"):
            continue
        want = r.get("sub") or ""
        if want and want not in (sub or ""):
            continue
        if not (r.get("driver") or {}).get("path"):
            continue
        return r
    return None


def driver_returns(root: Path, rule: dict) -> dict:
    """驱动序列的逐日涨跌（%）：{date: pct}。"""
    spec = rule.get("driver") or {}
    doc = _load(root / (spec.get("file") or ""), {}) or {}
    pts = points_of(deep_get(doc, spec.get("path") or ""))
    out = {}
    for a, b in zip(pts, pts[1:]):
        if a["value"]:
            out[b["date"]] = round((b["value"] / a["value"] - 1) * 100, 2)
    return out


def verify_second_order(jump: dict, rule: dict, returns: dict) -> tuple:
    """跳变是否有当日实际行情支撑。返回 (ok, 说明)。

    下界来自方差代数（纯必要条件，不是拟合值）：20 日样本方差 s² = SS/(n-1)，
    新增一个观测进入窗口使 SS 变化约 r²，于是 |r| ≳ sqrt((n-1)*Δ(s²))。
    用 safety 系数留余量（默认 0.35 ≈ 3 倍），因为均值中心化会把幅度放大，
    精确下界不可闭式求解，这里只要「对不上就报」这一条性质。
    """
    v0, v1 = float(jump["from_value"]), float(jump["to_value"])
    n = int(rule.get("n") or 20)
    safety = float(rule.get("safety") or 0.35)
    # [CIO 2026-12-04 12:28] 软上限：只验下界是单向的，防不住「市场只跌 2%、波动率却跳 40 点」
    # 这种情形（2% > 下界 → 照样通过），而它不是数据污染就是窗口计算出了问题。
    # 取 3 倍而非硬阈值：均值中心化本身会放大幅度，硬上限会误伤。只报 WARN 供人看，不 FAIL。
    ceil_k = float(rule.get("ceiling_k") or 3.0)
    need = safety * ((n - 1) * abs(v1 * v1 - v0 * v0) / 252) ** 0.5
    r = returns.get(jump["to"])
    if r is None:
        return False, (f"二阶量判据无法回查：驱动序列在 {jump['to']} 无观测"
                       f"（跳变 Δ={round(v1 - v0, 2)}pp）")
    _lbl = rule.get("driver", {}).get("label") or "驱动序列"
    # [CIO 2026-12-04 12:40] 离窗分支：20 日滚动窗口的方差也会因为**极端日滑出窗口**而突变
    # （那天在 20 个交易日前），与当日涨跌毫无关系。只认当日收益会把这类合法跳变判成 FAIL。
    # 窗口 to 含 r[i-n+1..i]，窗口 from 含 r[i-n..i-1]，滑出的正是 r[i-n]。
    _dates = list(returns)
    _leave = None
    try:
        _i = _dates.index(jump["to"])
        if _i - n >= 0:
            _leave = returns.get(_dates[_i - n])
    except ValueError:
        pass
    _drv = abs(r)
    _src = f"当日实际 {r}%"
    if abs(r) < need and _leave is not None and abs(_leave) >= need:
        _drv = abs(_leave)
        _src = f"当日仅 {r}%，但 20 个交易日前（{_dates[_i - n]}）的 {_leave}% 滑出窗口"
    elif abs(r) < need:
        return False, (f"二阶量判据 FAIL：Δ={round(v1 - v0, 2)}pp 需当日 |涨跌|≥{round(need, 2)}%，"
                       f"实际仅 {r}%"
                       + (f"、滑出日 {_leave}%" if _leave is not None else "")
                       + " → 跳变无行情支撑，疑数据问题（非市场事件）")
    # 软上限：方向与「乱跳」相反——|r| 远超下界意味着**波动率没跟上行情**（反应不足），
    # 或方差变化并非由单个收益驱动（多点累积）。只报 WARN 供人看，不 FAIL。
    _ratio = _drv / need if need else 0.0
    if _leave is not None and abs(_leave) >= need and abs(r) < need:
        # 离窗驱动：今日几乎没动，|r|/下界 天然偏大，软上限在这里无意义 → 不判
        return True, (f"二阶量判据通过（离窗）：Δ={round(v1 - v0, 2)}pp 下界 {round(need, 2)}%，"
                      f"当日仅 {r}%，但 20 个交易日前（{_dates[_i - n]}）的 {_leave}% 滑出窗口（{_lbl}）")
    if _ratio > ceil_k:
        return True, (f"⚠ 二阶量软上限 WARN：Δ={round(v1 - v0, 2)}pp 下界 {round(need, 2)}%，"
                      f"支撑幅度 {round(_drv, 2)}% = {round(_ratio, 2)}× 下界（>{ceil_k}×）→ "
                      f"波动率对行情反应不足或方差变化非单日驱动，需人看一眼（{_lbl}）")
    return True, (f"二阶量判据通过：Δ={round(v1 - v0, 2)}pp 下界 {round(need, 2)}%，"
                  f"{_src}（{_lbl}）")


def is_exempt(jump: dict, item: dict, rows: list, today: dt.date) -> tuple:
    """返回 (命中?, 说明)。到期的豁免不生效（G19）。"""
    for r in rows:
        if not isinstance(r, dict):
            continue
        if str(r.get("date") or "")[:10] != jump["to"]:
            continue
        if r.get("file") and r["file"] != item.get("file"):
            continue
        key = r.get("id") or r.get("path") or ""
        _sub = jump.get("sub") or ""
        if key and key not in (item.get("id") or "") and key not in (item.get("history_path") or "") \
                and key != _sub:
            continue
        exp = str(r.get("expires_at") or "")[:10]
        if not exp:
            return False, f"豁免缺 expires_at（视为无效标记，G19）"
        if exp < today.isoformat():
            return False, f"豁免已到期（{exp}），需复验后重新登记"
        return True, f"已豁免至 {exp}：{r.get('reason', '')}"
    return False, ""


def _jump_key(j: dict, item: dict) -> str:
    return f"{item.get('file')}|{j['to']}|{j['from']}"


def load_baseline(path: Path) -> dict:
    doc = _load(path, {}) or {}
    rows = doc.get("jumps") if isinstance(doc, dict) else doc
    return rows if isinstance(rows, dict) else {}


# ------------------------------------------------------------------ G24 分母自证
# 这两个函数刻意**不复用**上面的 deep_get / points_of / scan 循环：
# 分母（expected）与覆盖检查必须由独立实现算出，否则「分子分母同一套代码」＝同义反复
# （本项目第一个坑 ssot_check --fix 就是这么来的，CIO 2026-12-03 明令写进制度）。

def _mini_get(doc, dotted):
    """最小取值器：只认 dict key 与数字下标，故意不支持 [name=...] 等语法糖。"""
    cur = doc
    for seg in (dotted or "").split("."):
        if not seg:
            continue
        if isinstance(cur, dict):
            cur = cur.get(seg, _MISSING)
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return _MISSING
        if cur is _MISSING:
            return _MISSING
    return cur


def _expected_registrations(manifest_path: Path, root: Path) -> tuple:
    """独立遍历 manifest，数「声称被监测」的条目：history_path 非空、未下线、文件存在。"""
    try:
        raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception:
        return 0, set()
    items = raw.get("items") if isinstance(raw, dict) else raw
    ids = set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        if (it.get("status") or "active") in ("retired", "offline"):
            continue
        if not (it.get("history_path") or ""):
            continue
        if not (root / (it.get("file") or "")).exists():
            continue
        ids.add(it.get("id"))
    return len(ids), ids


def _check_coverage(man: dict, root: Path, items: list) -> list:
    """覆盖声明核对：coverage_targets 里点名的序列，必须在 manifest 里有活条目、且在数据里真实存在。

    这是「未登记 = 没监测」的机器化落地——hrt 8 条漏登记就是这么漏的：
    没人声明「这 9 条必须被监测」，于是漏了也不会有人报警。
    """
    out = []
    targets = (man or {}).get("coverage_targets") or []
    by_id = {it.get("id"): it for it in items if isinstance(it, dict)}
    for t in targets:
        if not isinstance(t, dict):
            continue
        doc = _load(root / (t.get("file") or ""), {}) or {}
        arr = _mini_get(doc, t.get("array_path") or "")
        data_names = [x.get("name") for x in arr if isinstance(x, dict)] if isinstance(arr, list) else []
        miss_reg, miss_data = [], []
        for e in t.get("items") or []:
            if not isinstance(e, dict):
                continue
            nm, mid = e.get("name"), e.get("manifest_id")
            if nm and data_names and nm not in data_names:
                miss_data.append(nm)
            reg = by_id.get(mid)
            if not reg or (reg.get("status") or "active") in ("retired", "offline") \
                    or not (reg.get("history_path") or ""):
                miss_reg.append(nm or mid)
        expect = t.get("expect") or len(t.get("items") or [])
        out.append({"id": t.get("id"), "expect": expect,
                    "data_names": len(data_names),
                    "registered": expect - len(miss_reg),
                    "missing_registration": miss_reg,
                    "missing_in_data": miss_data,
                    "ok": not miss_reg and not miss_data and len(data_names) == expect})
    return out


def scan(manifest_path: Path = MANIFEST, exempt_path: Path = EXEMPT,
         root: Path = ROOT, today: dt.date | None = None,
         baseline_path: Path | None = None) -> dict:
    today = today or dt.date.today()
    man = _load(manifest_path, {}) or {}
    items = man.get("items") if isinstance(man, dict) else man
    items = items or []
    global EXEMPT
    old_exempt = EXEMPT
    EXEMPT = exempt_path
    try:
        rows = load_exempt()
    finally:
        EXEMPT = old_exempt
    baseline_path = baseline_path or (root / "data" / "history_jump_baseline.json")
    base = load_baseline(baseline_path)
    fails, exempted, skipped = [], [], []
    # G32 二阶量判据：规则 + 驱动序列涨跌缓存（同一条规则只算一次）
    so_rules = load_second_order(root / "data" / "second_order_checks.json")
    so_cache: dict = {}
    second_order_ok = []
    second_order_warn = []
    # ---- G24 分母自证（CIO 2026-12-03 裁决）----
    # checked = 真正做了相邻点比对的条目；expected = 由独立最小遍历器算出的「声称被监测」的条目数。
    # 两数不等 → 有登记但没查的条目（本例：日期格式解析失败 → 0 处比对却仍在 scanned 里）。
    expected, expected_ids = _expected_registrations(manifest_path, root)
    checked, checked_ids, pairs = 0, set(), 0
    excluded_ids = set()   # 显式声明不扫 / 整条序列级放行：不是「查了没事」，是「声明不查」
    dead = []          # 登记了但 0 处可比对：等于没监测
    declared = []      # 显式声明不扫（jump_scan=false）：不是静默跳过，必须写 why
    expired_declared = []  # 声明期限已过仍未扫：豁免失效，按 violation 处理
    for it in items:
        if not isinstance(it, dict):
            continue
        if (it.get("status") or "active") in ("retired", "offline"):
            skipped.append({"id": it.get("id"), "why": it.get("status")})
            continue
        hp = it.get("history_path") or ""
        if not hp:
            continue
        if it.get("jump_scan") is False:
            # 声明不扫必须带期限（G19 同款）：无限期的"声明排除"就是免死金牌，
            # 到期仍不扫 → 记 violation，不再当合法豁免。
            _until = it.get("jump_scan_until") or ""
            _expired = bool(_until) and _until < today.isoformat()
            _rec = {"id": it.get("id"), "why": it.get("jump_scan_note") or "显式声明不扫（无 reason）",
                    "until": _until or None, "expired": _expired}
            declared.append(_rec)
            excluded_ids.add(it.get("id"))
            if _expired:
                expired_declared.append(_rec)
            continue
        f = root / (it.get("file") or "")
        if not f.exists():
            continue
        doc = _load(f)
        if doc is None:
            continue
        gap = MAX_GAP_DAYS.get((it.get("freq") or "daily").lower(), DEFAULT_GAP)
        subs = 0
        _pairs = 0
        _series_skipped = 0
        # 逐点值字段：point_value_key 显式声明优先（value_path 指的是「当前值」位置，
        # 不一定等于历史点里的字段名，如 qvix_rebuilt 顶层 value / 点内 iv_index）
        _vkeys = [str(it.get("point_value_key")
                      or (it.get("value_path") or "").split(".")[-1])]
        for _p in _expand_star(doc, hp):
            pts = points_of(deep_get(doc, _p), _vkeys)
            if len(pts) < 2:
                continue
            _n = sum(1 for a, b in zip(pts, pts[1:])
                     if _d(a["date"]) is not None and _d(b["date"]) is not None)
            if _n == 0:
                continue
            # G32：二阶量先看有没有专用判据。有判据 → 不走系列级放行（放行=免检，CIO 不接受），
            # 而是照常找跳变，再逐条回查驱动序列的真实涨跌。
            _so = second_order_rule(it, so_rules, _p)
            _sv = "" if _so else series_verdict(it, rows, _p)
            if _sv:
                skipped.append({"id": it.get("id"), "why": f"{_p}：{_sv}"})
                _series_skipped += 1
                continue
            subs += 1
            _pairs += _n
            _rets = None
            for j in find_jumps(pts, gap):
                j = {**j, "sub": _p}
                key = f"{it.get('file')}|{_p}|{j['to']}|{j['from']}"
                seen = base.get(key)
                if _so:
                    if _rets is None:
                        _k = _so.get("id") or _p
                        if _k not in so_cache:
                            so_cache[_k] = driver_returns(root, _so)
                        _rets = so_cache[_k]
                    _ok, _why = verify_second_order(j, _so, _rets)
                    row = {**j, "id": it.get("id"), "file": it.get("file"), "why": _why,
                           "key": key, "second_order": _ok, "rule": _so.get("rule"),
                           "first_seen": (seen or {}).get("first_seen") or today.isoformat(),
                           "is_new": seen is None}
                    if "⚠" in _why:
                        second_order_warn.append(row)   # 软上限只报 WARN，不 FAIL（CIO 2026-12-04）
                    (second_order_ok if _ok else fails).append(row)
                    base[key] = {"first_seen": row["first_seen"], "last_seen": today.isoformat(),
                                 "item": it.get("id"), "triaged": _ok,
                                 "change_pct": j["change_pct"]}
                    continue
                hit, why = is_exempt(j, it, rows, today)
                row = {**j, "id": it.get("id"), "file": it.get("file"), "why": why,
                       "key": key,
                       "first_seen": (seen or {}).get("first_seen") or today.isoformat(),
                       "is_new": seen is None}
                (exempted if hit else fails).append(row)
                base[key] = {"first_seen": row["first_seen"], "last_seen": today.isoformat(),
                             "item": it.get("id"), "triaged": bool(hit),
                             "change_pct": j["change_pct"]}
        if subs == 0:
            if _series_skipped:
                excluded_ids.add(it.get("id"))   # 整条被序列级放行，不是死登记
            else:
                dead.append({"id": it.get("id"), "why": f"history_path 不可达或点数<2（{hp}）"})
            continue
        if _pairs == 0:
            dead.append({"id": it.get("id"),
                         "why": f"{subs} 条子序列无一可解析日期 → 0 处比对（等于没查）"})
            continue
        checked += 1
        checked_ids.add(it.get("id"))
        pairs += _pairs
    new_fails = [x for x in fails if x["is_new"]]
    # 分母自证：expected 与 checked 必须相等；不等即有「登记未查」
    _covered = checked_ids | excluded_ids
    unregistered = sorted(set(expected_ids) - _covered)
    vacuous = bool(dead) or bool(unregistered) or len(_covered) != expected
    coverage = _check_coverage(man, root, items)
    try:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(
            {"schema": "history_jump_baseline/v1", "updated_at": today.isoformat(),
             "note": "序列内部突变首见日台账：is_new=True（首次出现）的未定性断崖立即阻断；"
                     "存量未定性项列入观察清单，一周后按误报率裁决是否升级阻断。",
             "jumps": base}, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[jump-gate] baseline 写入失败：{exc}", file=sys.stderr)
    return {"generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "scanned": len(items), "threshold": THRESHOLD,
            "checked": checked, "expected": expected, "checked_pairs": pairs,
            "declared_excluded": sorted(excluded_ids),
            "second_order_verified": second_order_ok,
            "second_order_warn": second_order_warn,
            "dead_registrations": dead, "declared_not_scanned": declared,
            "expected_not_checked": unregistered,
            "checked_ids": sorted(checked_ids),
            "vacuous": vacuous, "coverage": coverage,
            "fail": fails, "exempted": exempted, "skipped": len(skipped),
            "new_fail": new_fails, "persisted_fail": [x for x in fails if not x["is_new"]]}


def _selftest() -> int:
    import tempfile
    ok = total = 0
    tmp = Path(tempfile.mkdtemp())
    (tmp / "data").mkdir()
    pts = [{"date": f"2026-01-{d:02d}", "value": 1.0} for d in range(1, 6)]
    pts.append({"date": "2026-01-06", "value": 3.6})          # +260% 断崖
    pts.append({"date": "2026-01-07", "value": 0.9})          # -75% 断崖
    (tmp / "data" / "d.json").write_text(json.dumps({"ind": {"x": {"history": pts}}}), encoding="utf-8")
    # 稀疏年度锚点：一年一跳不判
    sparse = [{"date": "2020-01-01", "value": 2.5}, {"date": "2021-01-01", "value": 0.9}]
    (tmp / "data" / "sparse.json").write_text(
        json.dumps({"ind": {"y": {"history": sparse}}}), encoding="utf-8")
    man = {"items": [
        {"id": "dense", "file": "data/d.json", "history_path": "ind.x.history", "freq": "daily", "status": "active"},
        {"id": "sparse", "file": "data/sparse.json", "history_path": "ind.y.history", "freq": "daily", "status": "active"},
    ]}
    (tmp / "data" / "m.json").write_text(json.dumps(man), encoding="utf-8")

    def case(name, want_fail, exempt_items=None, today=None):
        nonlocal ok, total
        total += 1
        ep = tmp / "data" / "exempt.json"
        ep.write_text(json.dumps({"items": exempt_items or []}), encoding="utf-8")
        r = scan(tmp / "data" / "m.json", ep, tmp, today or dt.date(2026, 6, 1))
        got = len(r["fail"])
        if got == want_fail:
            ok += 1
            print(f"  PASS {name}: fail={got}")
        else:
            print(f"  FAIL {name}: 期望 fail={want_fail} 得到 {got}")

    case("无豁免 → 2 处断崖全报", 2)
    case("年度锚点（gap=365d）不判", 2)
    case("豁免有效 → 只报 1 处", 1, [{"id": "dense", "date": "2026-01-06", "reason": "测试",
                                  "expires_at": "2026-12-31"}])
    case("豁免到期 → 失效重报", 2, [{"id": "dense", "date": "2026-01-06", "reason": "测试",
                                 "expires_at": "2026-05-31"}])
    case("豁免缺 expires_at → 无效", 2, [{"id": "dense", "date": "2026-01-06", "reason": "测试"}])
    case("两条豁免 → 0", 0, [{"id": "dense", "date": "2026-01-06", "reason": "a", "expires_at": "2026-12-31"},
                            {"id": "dense", "date": "2026-01-07", "reason": "b", "expires_at": "2026-12-31"}])
    # 新出现 vs 存量：同一份数据连跑两次，第二次两处断崖都应判为「存量」（观察期，不阻断）
    total += 1
    ep = tmp / "data" / "exempt.json"
    ep.write_text(json.dumps({"items": []}), encoding="utf-8")
    bp = tmp / "data" / "base_fresh.json"
    if bp.exists():
        bp.unlink()
    r1 = scan(tmp / "data" / "m.json", ep, tmp, dt.date(2026, 6, 1), baseline_path=bp)
    r2 = scan(tmp / "data" / "m.json", ep, tmp, dt.date(2026, 6, 2), baseline_path=bp)
    if len(r1.get("new_fail") or []) == 2 and len(r2.get("new_fail") or []) == 0 \
            and len(r2.get("persisted_fail") or []) == 2:
        ok += 1
        print("  PASS 首见分级：首跑 2 条新出现（立即阻断）→ 二跑 0 新 / 2 存量（观察期）")
    else:
        print(f"  FAIL 首见分级: r1.new={len(r1.get('new_fail') or [])} "
              f"r2.new={len(r2.get('new_fail') or [])} r2.persist={len(r2.get('persisted_fail') or [])}")
    # 阈值边界：正好 50% 不报，50.1% 报
    total += 1
    flat = [{"date": f"2026-02-{d:02d}", "value": 2.0 + (0.01 if d % 2 else 0)} for d in range(1, 21)]
    edge = find_jumps(flat + [{"date": "2026-02-21", "value": 3.0}], 7)      # 正好 +50%
    edge2 = find_jumps(flat + [{"date": "2026-02-21", "value": 3.02}], 7)     # +51%
    # 分位/评分序列的剧烈但正常的抖动 → 不应报（自身噪声大）
    ranky = [{"date": f"2026-03-{d:02d}", "value": v} for d, v in
             enumerate([10, 15, 8, 22, 12, 30, 9, 18, 25, 11, 14, 20, 7, 28, 16, 1.19], start=1)]
    edge3 = find_jumps(ranky + [{"date": "2026-03-17", "value": 21.83}], 7)
    if not edge and edge2 and not edge3:
        ok += 1
        print("  PASS 阈值边界：+50.0% 不报 / +51% 报 / 分位序列 +1734% 不报（噪声内）")
    else:
        print(f"  FAIL 阈值边界: edge={edge} edge2={edge2} edge3={edge3}")
    # ---------------- G32 二阶量判据（CIO 2026-12-04 12:40 要求：新判据挂进老门禁，自检必须跟着加）----------------
    # 没有这四条，下次谁改了 verify_second_order()，8/8 照样全绿，而 G32 已经坏了——
    # 这是「门禁报告成功 ≠ 真的检查过」最隐蔽的一种。
    _rule = {"n": 20, "safety": 0.35, "ceiling_k": 3.0, "driver": {"label": "selftest"}}

    def _mk(rows, v0, v1):
        return {"from_value": v0, "to_value": v1, "to": rows[-1][0]}

    def _series(n=26, last=0.1, hit=None, hit_idx=None):
        # 构造 n 个交易日；hit 打在 hit_idx（负数索引），其余为 last
        ds = [f"2026-04-{d:02d}" for d in range(1, 27)][:n]
        out = [(d, last) for d in ds]
        if hit is not None and hit_idx is not None:
            i = hit_idx if hit_idx >= 0 else n + hit_idx
            out[i] = (out[i][0], hit)
        return out

    # ① 下界拦：vol 20→60（Δ=40pp，下界 5.44%），当日仅 -2% → FAIL
    total += 1
    _rows = _series(hit=-2.0, hit_idx=-1)
    _ok, _why = verify_second_order(_mk(_rows, 20, 60), _rule, dict(_rows))
    if _ok is False and "5.44" in _why:
        ok += 1
        print("  PASS G32 下界拦：Δ=40pp 下界 5.44%，当日 -2% → FAIL（上限不参与）")
    else:
        print(f"  FAIL G32 下界拦: ok={_ok} why={_why}")

    # ② 下限放行：vol 20→30（下界 2.15%），当日 -5.89% → PASS
    total += 1
    _rows = _series(hit=-5.89, hit_idx=-1)
    _ok, _why = verify_second_order(_mk(_rows, 20, 30), _rule, dict(_rows))
    if _ok is True and "⚠" not in _why:
        ok += 1
        print("  PASS G32 下限放行：Δ=10pp 下界 2.15%，当日 -5.89%（2.74×）→ PASS 无 WARN")
    else:
        print(f"  FAIL G32 下限放行: ok={_ok} why={_why}")

    # ③ 软上限 WARN（不是 FAIL）：vol 20→30（下界 2.15%，3×=6.45%），当日 -20%（9.3×）→ PASS+⚠
    total += 1
    _rows = _series(hit=-20.0, hit_idx=-1)
    _ok, _why = verify_second_order(_mk(_rows, 20, 30), _rule, dict(_rows))
    if _ok is True and "⚠" in _why and "软上限" in _why:
        ok += 1
        print("  PASS G32 软上限 WARN：Δ=10pp 当日 -20%（9.3× 下界）→ WARN 不是 FAIL")
    else:
        print(f"  FAIL G32 软上限 WARN: ok={_ok} why={_why}")

    # ④ 离窗放行：vol 30→20，当日 0%，20 个交易日前 -8% 滑出窗口 → PASS（且不因比值大而 WARN）
    total += 1
    _rows = _series(n=26, last=0.0, hit=-8.0, hit_idx=-21)   # 倒数第 21 个 = 窗口外那天
    _ok, _why = verify_second_order(_mk(_rows, 30, 20), _rule, dict(_rows))
    if _ok is True and "离窗" in _why:
        ok += 1
        print("  PASS G32 离窗放行：当日 0%，20 个交易日前 -8% 滑出 → PASS（比值不判上限）")
    else:
        print(f"  FAIL G32 离窗放行: ok={_ok} why={_why}")

    # ---------------- value_path 取数（2027-01-02）----------------
    # qvix_rebuilt 的值字段叫 iv_index，旧白名单（value/close/score/ratio）取不到 →
    # 整条序列 0 个点可解析，在 G24 分母自证里表现为「登记未查」。判据必须跟对象同源：
    # manifest 写了 value_path，就用它取数。这两条是它的自证。
    total += 1
    _ivp = [{"date": f"2026-05-{d:02d}", "iv_index": 1.0} for d in range(1, 6)]
    _ivp.append({"date": "2026-05-06", "iv_index": 3.6})      # +260% 断崖
    (tmp / "data" / "iv.json").write_text(json.dumps({"points": _ivp}), encoding="utf-8")
    _man = {"items": [
        {"id": "iv_series", "file": "data/iv.json", "history_path": "points",
         "value_path": "iv_index", "freq": "daily", "status": "active"},
    ]}
    (tmp / "data" / "m2.json").write_text(json.dumps(_man), encoding="utf-8")
    _r = scan(tmp / "data" / "m2.json", tmp / "data" / "exempt.json", tmp, dt.date(2026, 6, 1),
              baseline_path=tmp / "data" / "base_iv.json")
    if _r["checked"] == 1 and len(_r["fail"]) == 1 and not _r["vacuous"]:
        ok += 1
        print("  PASS value_path=iv_index：非白名单值字段也能取数 → checked=1 且断崖报出（非「登记未查」）")
    else:
        print(f"  FAIL value_path: checked={_r['checked']} fail={len(_r['fail'])} vacuous={_r['vacuous']}")

    # 反向：同样的数据、value_path 指向不存在的字段 → 必须 vacuous（0 点可解析不能算查过）
    total += 1
    _man["items"][0]["value_path"] = "nonexistent_field"
    (tmp / "data" / "m2.json").write_text(json.dumps(_man), encoding="utf-8")
    _r = scan(tmp / "data" / "m2.json", tmp / "data" / "exempt.json", tmp, dt.date(2026, 6, 1),
              baseline_path=tmp / "data" / "base_iv2.json")
    if _r["vacuous"] and _r["checked"] == 0:
        ok += 1
        print("  PASS value_path 指错字段 → vacuous（0 点可解析不许算「查过」）")
    else:
        print(f"  FAIL value_path 指错: checked={_r['checked']} vacuous={_r['vacuous']}")

    print(f"selftest {ok}/{total}")
    return 0 if ok == total else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="history 内部突变门禁（>50% 相邻点跳变）")
    ap.add_argument("--manifest", default=str(MANIFEST))
    ap.add_argument("--exempt", default=str(EXEMPT))
    ap.add_argument("--json", default=str(ROOT / "data" / "history_jump_report.json"))
    ap.add_argument("--selftest", "--self-test", action="store_true", dest="selftest")
    # G32 日跑用：每天在 CI 里跑一遍但**不阻断**（新断崖立即阻断留给月度审计，
    # 否则一次真实市场事件会把当天数据提交卡死）。报告照写，人要能看见。
    ap.add_argument("--report-only", action="store_true",
                    help="只出报告不阻断（日跑观察用；阻断判定仍由 monthly_audit 承担）")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    r = scan(Path(a.manifest), Path(a.exempt))
    try:
        Path(a.json).write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[jump-gate] 报告写入失败：{exc}", file=sys.stderr)
    print(f"[jump-gate] G24 自证：checked={r['checked']} / expected={r['expected']}"
          f" · 实际比对 {r['checked_pairs']} 对相邻点"
          + ("" if not r['vacuous'] else " · ⚠ 分母不闭合：有登记未查"))
    for d in r["dead_registrations"]:
        print(f"  ⚠ 登记未查 {d['id']}：{d['why']}")
    for c in r.get("coverage") or []:
        print(f"  {'✓' if c['ok'] else '✗'} 覆盖 {c['id']}：{c['registered']}/{c['expect']}"
              f"（数据内 {c['data_names']} 条）"
              + (f" 未登记={c['missing_registration']}" if c['missing_registration'] else "")
              + (f" 数据缺失={c['missing_in_data']}" if c['missing_in_data'] else ""))
    print(f"[jump-gate] 扫描 {r['scanned']} 条 · 阈值 ±{int(THRESHOLD*100)}% · "
          f"FAIL {len(r['fail'])}（新出现 {len(r.get('new_fail') or [])} / 存量 {len(r.get('persisted_fail') or [])}）"
          f" · 已豁免 {len(r['exempted'])} · 跳过下线/退休 {r['skipped']}")
    for x in r["fail"]:
        print(f"  ✗ {x['id']:38s} {x['from']}({x['from_value']}) → {x['to']}({x['to_value']}) "
              f"{x['change_pct']}%  gap={x['gap_days']}d {x['why']}")
    for x in r["exempted"]:
        print(f"  · {x['id']:38s} {x['to']} {x['change_pct']}%  {x['why']}")
    def _fail(msg: str, detail: str = "") -> int:
        print(msg + detail)
        if a.report_only:
            print("[jump-gate] --report-only：不阻断（本报告已落盘，阻断判定在月度审计）")
            return 0
        return 1

    if r.get("vacuous") or any(not c["ok"] for c in (r.get("coverage") or [])):
        return _fail("[jump-gate] FAIL（G24 自证）：分母与分子不闭合，或覆盖声明里有未登记/数据缺失的序列"
                     "——先补登记/修路径，再谈断崖结论")
    if r.get("declared_expired"):
        _d = "".join(f"\n  ✗ {x['id']:38s} until={x['until']}  {x['why']}" for x in r["declared_expired"])
        return _fail(f"[jump-gate] FAIL：{len(r['declared_expired'])} 条「声明不扫」已过期限仍未纳入扫描"
                     "（jump_scan_until 到期 = 豁免失效，不再算合法声明）", _d)
    if r.get("new_fail"):
        return _fail("[jump-gate] FAIL（立即阻断）：出现**新**的未定性断崖——未知风险必须红，"
                     "先定性再放行（豁免登记 data/history_jump_exempt.json）")
    if r["fail"]:
        print(f"[jump-gate] WARN（观察期）：{len(r['fail'])} 处存量未定性断崖已在基线，"
              "按 CIO 裁决观察 1 周后按误报率决定是否升级阻断")
        return 0
    if r.get("second_order_warn"):
        print(f"[jump-gate] WARN（二阶量软上限）：{len(r['second_order_warn'])} 处跳变幅度远超当日行情，需人看一眼")
        for x in r["second_order_warn"]:
            print(f"  ⚠ {x['id']:38s} {x['to']}  {x['why']}")
    print("[jump-gate] PASS：无未定性的序列内部断崖")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[jump-gate] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
