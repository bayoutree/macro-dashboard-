#!/usr/bin/env python3
"""
build_cycle_position_v4.py — 全球周期看板 v4 JSON 上游生成器（防复发关键环节）

背景
----
2026-09-23 事故：v4 数据文件由人工/会话直接编辑提交（仓库内历史上不存在任何
自动生成 v4 的脚本），在 v3→v4 手工合并时，cycle_consensus 被换成上游新
schema（dimension_scores 数组，删除 united_states/china 分键及其下
p1/p2/p3_score、p1/p2/p3_label、signal、raw_score、consensus_score、formula），
而前端 js/cycle_v4_patch.js、js/cycle_v3.js 仍按旧契约取值，导致证伪清单
6 处 undefined、排序副标题 "?" 值、两套评分并存。

09-24 二次修正：朱格拉维度新旧刻度不一致（见 P1 映射注释），直接采用新分值
会让 transmission_table 查表/矛盾组合检测把「扩张早期」误判为「扩张晚期」；
并新增 asset_ranking 重算逻辑，保证排序表与 transmission_table、
asset_allocation 配置卡口径一致。

本脚本职责
----------
输入: data/cycle_position_v3.json   —— 每日流水线唯一权威产物（新 schema）
输出: data/cycle_position_v4.json   —— 前端契约文件（新 schema + 旧契约兼容层）

1. 以 v3 为底座，保留 v4-only 增强板块（transmission_table、
   constraint_degradation、data_quality、contradiction_status；
   asset_ranking 不再原样保留，改为本脚本重算）；
2. 重建 cycle_consensus：保留新 schema 全部字段，并补回 united_states /
   china 分键（p1/p2/p3 兼容字段），映射规则见下方常量区注释；
3. 强制口径一致：synthesis 文本中的「共识度评分 NN/100」与
   cycle_consensus.overall_score 口径不一致时，以 overall_score 为准改写；
4. 重算 asset_ranking：按 transmission_table entries（US/CN 各自现态）取基线
   方向与置信度，叠加 constraint_degradation 的 C1/C2 降级，确定性排序。

注意：输出文件本身由本脚本整体重写，任何手工编辑都会在下次流水线运行时
被覆盖——请把变更需求落到本脚本或上游，不要直接改 data/cycle_position_v4.json。
"""

import json
import calendar as _calendar
import re as _re
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # 保证任意 cwd 下可 import
from freshness_score import compute_freshness, is_assessment_overdue  # P0-1 单一真值
from collect_structural_indicators import percentile_bands  # [CIO 2026-11-12] 分位带单一真值（#14 裁决）

DATA_DIR = Path(__file__).parent.parent / "data"
V3_FILE = DATA_DIR / "cycle_position_v3.json"
V4_FILE = DATA_DIR / "cycle_position_v4.json"
STUB_FLAGS_FILE = DATA_DIR / "v4_stub_flags.json"  # [CIO 2026-11-12] 全站桩值扫描清单

# ------------------------------------------------------------------
# 维度名 → dimension_scores 中的 dimension 字段值
# ------------------------------------------------------------------
DIM_JUGLAR = "朱格拉设备周期"
DIM_KITCHIN = "基钦库存周期"

# v4-only 增强板块：v3 中不存在、需要从上一版 v4 保留的顶层 key。
# 注意 asset_ranking 不在其中——09-16 旧版基于 (P1=2,P2=1) 手工编码且与
# asset_allocation_summary 矛盾，必须每次重算。
V4_PRESERVE_KEYS = [
    "transmission_table",
    "constraint_degradation",
    "data_quality",
    "contradiction_status",
]

# ------------------------------------------------------------------
# 旧契约公式（前端 cycle_v4_patch.js / cycle_v3.js 的既定口径，不可改）
#   raw_score       = P1*0.3 + P2*0.4 + P3*0.3
#   consensus_score = (raw_score + 2) / 4 * 100
# P1=朱格拉设备周期, P2=基钦库存周期, P3=美林时钟；旧刻度域 -2..2
# ------------------------------------------------------------------
FORMULA_TEXT = (
    "raw_score = P1×0.3 + P2×0.4 + P3×0.3, "
    "consensus_score = (raw_score + 2) / 4 × 100"
)

# ------------------------------------------------------------------
# 【层名映射 v3 → v4】v3 沿用 09-03 的 layer_* 命名，前端 v4 契约用新命名。
# 生成器必须在输出中用新命名，否则：① 二次运行时美林 signal_weight 从
# cycle_merrill_3d 取不到（P3 静默归零，非幂等）；② 前端渲染不到层。
# 规则：以 v3 层内容为权威底座（流水线更新的历史/current 都在其中），
# 仅做改名；v4 侧新增的子结构（如 rate regime 的 regime_state）从上一版
# v4 同层深合并补回，v3 同名字段不被覆盖。
# ------------------------------------------------------------------
LAYER_V3_TO_V4 = {
    "layer_0_debt_cycle": "constraint_debt_cycle",
    "layer_1_kondratieff": "narrative_kondratieff",
    "layer_2_perez": "narrative_perez",
    "layer_3_rate_regime": "constraint_rate_regime",
    "layer_4_juglar": "cycle_juglar",
    "layer_5_kitchner": "cycle_kitchin",
    "layer_6_merrill": "cycle_merrill_3d",
}


def _deep_merge(base, extra):
    """extra 的键补充进 base；dict 递归；base 已有值（含非空）一律不覆盖。"""
    if not isinstance(extra, dict):
        return base
    for k, v in extra.items():
        if k not in base:
            base[k] = v
        elif isinstance(base[k], dict) and isinstance(v, dict):
            _deep_merge(base[k], v)
    return base


def build_cycle_layers(v3_layers, prev_v4_layers):
    """改名 + v4-only 子结构补回。输出只含 v4 新命名。"""
    out = {}
    for old_key, new_key in LAYER_V3_TO_V4.items():
        layer = v3_layers.get(old_key)
        if layer is None:
            # v3 缺该层时退回上一版 v4 同层，保证前端结构完整
            if new_key in prev_v4_layers:
                out[new_key] = prev_v4_layers[new_key]
            continue
        merged = json.loads(json.dumps(layer))  # 深拷贝
        if new_key in prev_v4_layers:
            _deep_merge(merged, prev_v4_layers[new_key])
        out[new_key] = merged
    return out

# ------------------------------------------------------------------
# 【P1 朱格拉：新旧刻度差异 +1】
#
# 旧契约刻度（从 transmission_table 全部 16 个 entries 的 scenario 编码还原）：
#   P1= 2 扩张早期；P1= 1 扩张晚期；
#   P1=-1 收缩早期；P1=-2 收缩晚期。
# 新数据包 dimension_scores 的朱格拉刻度是围绕 0 对称的 -2..2 强度分，
# 与周期阶段位置错位一格。证据（同一现实状态）：
#   旧 v4 (09-16, 722f616) US p1=2 label「扩张早期」；
#   新 dimension_scores 朱格拉 us_score=1 assessment「中美均处于扩张早期」。
# 故映射规则：旧 P1 = 新 us_score/cn_score + 1，超出 [-2,2] 则截断。
# （新 -2→旧 -1, 新 -1→旧 0, 新 0→旧 1, 新 1→旧 2, 新 2→旧 2 截断）
# 分国分值缺失时先按 0（中性）代入，映射后为旧刻度 1，不凭空编造。
# ------------------------------------------------------------------
JUGLAR_OLD_PHASE = {2: "扩张早期", 1: "扩张晚期", 0: "中性", -1: "收缩早期", -2: "收缩晚期"}

# ------------------------------------------------------------------
# 【P2 基钦：两刻度一致，不平移】
#
# 证据：旧 US p2=1 label「被动补库」，新 us_score=2 assessment「主动补库存」
# ——数值随库存阶段进展而增大（-2 主动去库/-1 被动去库/1 被动补库/2 主动补库），
# 新旧同名同值。旧刻度中没有 0，新分值缺失/为 0 时记 0 中性。
# ------------------------------------------------------------------
KITCHIN_OLD_PHASE = {2: "主动补库", 1: "被动补库", 0: "中性", -1: "被动去库", -2: "主动去库"}

# ------------------------------------------------------------------
# 【P3 美林时钟】dimension_scores 中美林只有 us_assessment/cn_assessment
# 定性文字、无数值。规则定死：取 v4 美林三维层
# cycle_layers.cycle_merrill_3d.{us,cn}.signal_weight（-2..2，三维矩阵象限
# 位置直接产出），label 取同层 current_phase；缺失记 0 中性，不人工判断。
# ------------------------------------------------------------------

# ------------------------------------------------------------------
# asset_ranking 重算规则
#
# 区域归属（entries 是美国视角编码，同表对称适用于中国）：
#   US entry 决定: us_equity, us_bond, usd, gold, commodities
#                   （黄金/商品为全球资产，以美元体系/美国周期为基准）
#   CN entry 决定: china_equity, china_bond, china_realestate
#
# 约束降级（从 constraint_degradation 读取，按其 currently_triggered 执行）：
#   C1: 8 资产同名键直接给 adjustment（us_equity/commodities -1，gold +1…）；
#   C2: 键名为语义别名，映射如下：
#       us_equity_valuation_sensitive → us_equity
#       us_bond_long_duration         → us_bond
#       gold/commodities 同名；others/短久期 → 无操作。
#   C1→C2 顺序叠加。语义：方向档位修正（非数值惩罚），neutral 是地板/天花板，
#   不允许穿透：adj<0 时 neutral 封底不穿到 down，adj>0 时 neutral 封顶不穿到 up；
#   仅基线已是 down/up 的资产保持原位。total_adj = 实际净改变 = final - base。
#
# 排序键（完全确定性）：
#   最终方向数值 desc → entry 置信度 desc → ASSET_TIE_PRIORITY 固定顺序。
# 信号文本：up=超配 / neutral=标配 / down=低配。
# ------------------------------------------------------------------
RANK_REGION_OF_ASSET = {
    "us_equity": "us", "us_bond": "us", "usd": "us",
    "gold": "us", "commodities": "us",
    "china_equity": "cn", "china_bond": "cn", "china_realestate": "cn",
}
# 仅作稳定排序的常量（非观点）：同方向同置信度时按此先后，不随行情变化。
ASSET_TIE_PRIORITY = [
    "china_equity", "usd", "us_equity", "commodities", "gold",
    "china_bond", "china_realestate", "us_bond",
]
C2_ALIAS = {
    "us_equity_valuation_sensitive": "us_equity",
    "us_bond_long_duration": "us_bond",
}
DIR_NUM = {"up": 1, "neutral": 0, "down": -1}
NUM_DIR = {1: "up", 0: "neutral", -1: "down"}
DIR_CN = {"up": "超配", "neutral": "标配", "down": "低配"}


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _dim_index(dimensions, name):
    for i, d in enumerate(dimensions):
        if d.get("dimension") == name:
            return i
    return -1


def _raw_country_score(entry, country_key):
    """新刻度分国分值；共享维度（康波/佩雷斯）只有 score 时回落 score；缺失 0。"""
    if entry is None:
        return 0
    v = entry.get(f"{country_key}_score")
    if v is None:
        v = entry.get("score", 0)
    return v if v is not None else 0


def map_p1_juglar(new_score):
    """旧 P1 = 新刻度 + 1，截断到 [-2,2]。"""
    return max(-2, min(2, new_score + 1))


def _merrill_p3(prev_v4, country_key):
    """取美林三维 signal_weight / current_phase。
    回落链：v4 命名 cycle_merrill_3d → v3 命名 layer_6_merrill（首次运行
    prev_v4 可能还保留 v3 层名，不做回落则 P3 静默归零→非幂等）。
    """
    layers = prev_v4.get("cycle_layers", {})
    merrill_layer = layers.get("cycle_merrill_3d") or layers.get("layer_6_merrill") or {}
    merrill = merrill_layer.get(country_key, {})
    return merrill.get("signal_weight", 0), merrill.get("current_phase")


def _signal(raw_score):
    """旧契约 signal 文本，按 consensus_score 分档（对齐前端既有展示）。"""
    consensus = (raw_score + 2) / 4 * 100
    if consensus >= 80:
        return "强烈看多"
    if consensus >= 60:
        return "看多"
    if consensus >= 40:
        return "中性"
    if consensus >= 20:
        return "看空"
    return "强烈看空"


def build_region_contract(country_key, dimensions, jug_idx, kit_idx, prev_v4):
    """构建单个区域（united_states/china）的旧契约分键。"""
    jug_entry = dimensions[jug_idx] if jug_idx >= 0 else None
    kit_entry = dimensions[kit_idx] if kit_idx >= 0 else None

    p1 = map_p1_juglar(_raw_country_score(jug_entry, country_key))
    p2 = _raw_country_score(kit_entry, country_key)   # 基钦两刻度一致，不平移
    p3, merrill_phase = _merrill_p3(prev_v4, country_key)

    raw = round(p1 * 0.3 + p2 * 0.4 + p3 * 0.3, 2)
    consensus = round((raw + 2) / 4 * 100, 1)

    return {
        "p1_score": p1,
        "p2_score": p2,
        "p3_score": p3,
        "p1_label": f"朱格拉设备周期-{JUGLAR_OLD_PHASE.get(p1, p1)}",
        "p2_label": f"基钦库存周期-{KITCHIN_OLD_PHASE.get(p2, p2)}",
        "p3_label": f"美林时钟-{merrill_phase}" if merrill_phase else "美林时钟-未获取（中性计分）",
        "raw_score": raw,
        "consensus_score": consensus,
        "signal": _signal(raw),
    }


def align_synthesis_score(v3_data, overall_score):
    """synthesis 文本「共识度评分 NN/100」强制对齐 overall_score。"""
    synthesis = v3_data.get("synthesis")
    if not isinstance(synthesis, dict):
        return v3_data, False, None
    text = synthesis.get("overall_assessment", "")
    m = re.search(r"共识度评分\s*(\d+)\s*/\s*100", text)
    if not m:
        return v3_data, False, None
    old = int(m.group(1))
    if old == overall_score:
        return v3_data, False, old
    synthesis["overall_assessment"] = re.sub(
        r"共识度评分\s*\d+\s*/\s*100",
        f"共识度评分{overall_score}/100",
        text,
    )
    return v3_data, True, old


def _entry_lookup(entries, p1, p2):
    """
    精确查 (p1,p2)；旧条目网格为 p1∈{2,1,-1,-2} × p2∈{2,1,-1,-2}。
    出现 0（中性）无精确条目时：同 p1（p1 同理就近，同向优先取更大值），
    取网格上最近的组合。该规则仅影响定性排序，确定性、可追溯。
    返回 (entry, 实际使用的(p1,p2))。
    """
    grid_p1 = [2, 1, -1, -2]
    grid_p2 = [2, 1, -1, -2]
    for e in entries:
        if e["p1_score"] == p1 and e["p2_score"] == p2:
            return e, (p1, p2)
    # 最近网格点：距离相同优先更高（更扩张）值
    eff_p1 = min(grid_p1, key=lambda x: (abs(x - p1), -x))
    eff_p2 = min(grid_p2, key=lambda x: (abs(x - p2), -x))
    for e in entries:
        if e["p1_score"] == eff_p1 and e["p2_score"] == eff_p2:
            return e, (eff_p1, eff_p2)
    return None, (eff_p1, eff_p2)


def _clamp_direction(cur, adj):
    """方向档位修正：每次 adj 修正一档，neutral 是地板/天花板，不穿透。
    adj<0: 已是 down(-1) 保持 down；否则 neutral(0) 封底不穿透到 down。
    adj>0: 已是 up(+1) 保持 up；否则 neutral(0) 封顶不穿透到 up。
    adj=0: 不变。
    """
    if adj < 0:
        return -1 if cur == -1 else max(0, cur + adj)
    elif adj > 0:
        return 1 if cur == 1 else min(1, cur + adj)
    return cur


def _apply_degradations(base_dir, asset, constraint):
    """返回 (最终方向, 实际净 adjustment)。
    语义：方向档位修正，不是数值惩罚。
    - C1/C2 的 -1 作用于基线方向，neutral 被封底不允许穿透到 down；
    - 仅基线已是 down 的资产保持 down；升级同理 neutral 封顶不穿透到 up。
    - total_adj = cur_final - cur_base（实际净改变），不叠加名义值。
    """
    base_num = DIR_NUM[base_dir]
    cur = base_num
    c1 = constraint.get("C1_debt_cycle", {})
    c2 = constraint.get("C2_rate_regime", {})

    if c1.get("currently_triggered"):
        adj = c1.get("degradation_rules", {}).get(asset, {}).get("adjustment", 0)
        cur = _clamp_direction(cur, adj)

    if c2.get("currently_triggered"):
        rules = c2.get("degradation_rules", {})
        key = asset
        if key not in rules:
            key = next((k for k, v in C2_ALIAS.items() if v == asset), None)
        adj = rules.get(key, {}).get("adjustment", 0) if key else 0
        cur = _clamp_direction(cur, adj)

    return NUM_DIR[cur], cur - base_num


def sync_c1_current_values(out, v3):
    """#14：把 constraint_degradation.C1_debt_cycle.current_values 对齐 v3 L0 主源。

    主源 = v3.cycle_layers.layer_0_debt_cycle.us.indicators.interest_to_revenue.current
           + 同层 debt_to_gdp（顶层简写，仅当为数值时采用）。
    返回 True 表示有改动。
    """
    l0_us = (v3.get("cycle_layers", {}).get("layer_0_debt_cycle", {}) or {}).get("us", {}) or {}
    ind = (l0_us.get("indicators", {}) or {}).get("interest_to_revenue", {}) or {}
    i2r = ind.get("current")
    d2g = l0_us.get("debt_to_gdp")
    cd = out.get("constraint_degradation")
    if not isinstance(cd, dict):
        return False
    c1 = cd.get("C1_debt_cycle")
    if not isinstance(c1, dict):
        return False
    cv = c1.setdefault("current_values", {})
    changed = False
    if isinstance(i2r, (int, float)) and cv.get("interest_to_revenue") != i2r:
        print(f"⚠ C1.current_values.interest_to_revenue {cv.get('interest_to_revenue')} → {i2r}（对齐 v3 L0 主源）")
        cv["interest_to_revenue"] = i2r
        changed = True
    if isinstance(d2g, (int, float)) and cv.get("debt_to_gdp") != d2g:
        print(f"⚠ C1.current_values.debt_to_gdp {cv.get('debt_to_gdp')} → {d2g}")
        cv["debt_to_gdp"] = d2g
        changed = True
    if changed:
        c1["current_values_source"] = ("cycle_position_v3.json#cycle_layers.layer_0_debt_cycle.us"
                                       ".indicators.interest_to_revenue（FRED A091RC1Q027SBEA/W006RC1Q027SBEA）")
    return changed


def recompute_asset_ranking(prev_v4, us, cn):
    """
    us/cn: 已构建的旧契约分键（含 p1/p2）。
    依据 transmission_table entries + constraint_degradation 重算 8 资产排序。
    """
    tt = prev_v4.get("transmission_table")
    if not isinstance(tt, dict) or "entries" not in tt:
        print("✗ 上一版 v4 缺少 transmission_table.entries，无法重算 ranking", file=sys.stderr)
        sys.exit(1)
    entries = tt["entries"]
    constraint = prev_v4.get("constraint_degradation", {})

    us_entry, us_eff = _entry_lookup(entries, us["p1_score"], us["p2_score"])
    cn_entry, cn_eff = _entry_lookup(entries, cn["p1_score"], cn["p2_score"])
    if us_entry is None or cn_entry is None:
        print("✗ transmission_table 中查不到 US/CN 现态条目", file=sys.stderr)
        sys.exit(1)

    region_entry = {"us": us_entry, "cn": cn_entry}
    rows = []
    for asset, region in RANK_REGION_OF_ASSET.items():
        a = region_entry[region]["assets"][asset]
        base_dir, confidence = a["direction"], a["confidence"]
        final_dir, adjustment = _apply_degradations(base_dir, asset, constraint)
        rows.append({
            "asset": asset,
            "signal": DIR_CN[final_dir],
            "adjusted_direction": final_dir,
            "base_direction": base_dir,
            "adjustment": adjustment,
            "_confidence": confidence,
        })

    priority = {a: i for i, a in enumerate(ASSET_TIE_PRIORITY)}
    rows.sort(key=lambda r: (-DIR_NUM[r["adjusted_direction"]], -r["_confidence"], priority[r["asset"]]))
    ranking = []
    for i, r in enumerate(rows, start=1):
        r.pop("_confidence")
        r = {"rank": i, **r}
        ranking.append(r)

    c1_on = constraint.get("C1_debt_cycle", {}).get("currently_triggered", False)
    c2_on = constraint.get("C2_rate_regime", {}).get("currently_triggered", False)
    active = [c for c, on in (("C1", c1_on), ("C2", c2_on)) if on]

    note_parts = []
    downgraded = [r["asset"] for r in ranking if r["adjustment"] < 0]
    upgraded = [r["asset"] for r in ranking if r["adjustment"] > 0]
    if downgraded:
        note_parts.append(f"降级资产: {', '.join(downgraded)}")
    if upgraded:
        note_parts.append(f"升级资产: {', '.join(upgraded)}")
    if not note_parts:
        note_parts.append("约束层未改变任何资产方向")
    note_parts.append("排序由 build_cycle_position_v4.py 按 US/CN 现态确定性重算，勿手工编辑")

    return {
        "version": "3.1",
        "last_updated": datetime.now().strftime("%Y-%m-%d"),
        "description": "8资产相对强弱排序（生成器按 US/CN 分区域现态重算）",
        "calculation_method": (
            f"transmission_table(US P1={us['p1_score']},P2={us['p2_score']} / "
            f"CN P1={cn['p1_score']},P2={cn['p2_score']}) + "
            f"constraint_degradation({'+'.join(active) if active else 'none'})"
        ),
        "base_scenario": (
            f"US:{us_entry['scenario']}(P1={us_eff[0]},P2={us_eff[1]}); "
            f"CN:{cn_entry['scenario'].replace('（当前美国）','')}(P1={cn_eff[0]},P2={cn_eff[1]})"
        ),
        "constraint_active": bool(active),
        "ranking": ranking,
        "note": "；".join(note_parts),
    }



# ------------------------------------------------------------------
# 数据修复：v3 静态数据中已知的质量问题，在 v4 生成时修正
# ------------------------------------------------------------------

def _fix_tfp_history(layers):
    """修复 US TFP history 混入指数值的 bug。
    
    根因：v3 narrative_kondratieff.indicators.tfp_growth.us.history 交替混入了
    FRED TFP 指数（82~108, base 100@2017）和增速值（0.3~1.5%），导致图表 US 线
    在 0.3~108 之间剧烈震荡。
    
    修复：从顶层 tfp.history（完整年度指数 1996-2025）计算 YoY 增速，
    替换 us.history 和顶层 history。CN 不受影响（已是增速值）。
    """
    nk = layers.get("narrative_kondratieff", {})
    tfp = nk.get("indicators", {}).get("tfp_growth", {})
    if not tfp:
        return layers, False
    
    us_hist = tfp.get("us", {}).get("history", [])
    top_hist = tfp.get("history", [])
    
    # 检测是否存在混合：US history 中同时有 >10 和 <10 的值
    has_index = any(item.get("value", 0) > 10 for item in us_hist)
    has_growth = any(0 < item.get("value", 0) < 10 for item in us_hist)
    
    if not (has_index and has_growth):
        return layers, False  # 没有混合问题，不修复
    
    # 从顶层 index 构建增速序列
    if not top_hist:
        return layers, False  # 无顶层 index，无法修复
    
    index_by_year = {}
    for item in top_hist:
        try:
            index_by_year[str(item["date"])] = float(item["value"])
        except (ValueError, TypeError):
            continue
    
    if len(index_by_year) < 2:
        return layers, False
    
    years = sorted(index_by_year.keys(), key=lambda y: int(y))
    
    # 获取 us.history 中已有的增速值年份（非指数值）
    existing_growth = {}
    for item in us_hist:
        v = item.get("value", 0)
        if 0 < v < 10:
            existing_growth[str(item["date"])] = v
    
    # 构建新的 US TFP 增速序列
    new_us_history = []
    
    # 保留 index 范围之前的已有增速值（如 1995）
    min_idx_year = int(years[0])
    for yr_str, val in sorted(existing_growth.items(), key=lambda x: int(x[0])):
        if int(yr_str) < min_idx_year:
            new_us_history.append({"date": yr_str, "value": val})
    
    # 从 index 计算 YoY 增速
    for i in range(len(years)):
        yr = years[i]
        if i == 0:
            # 第一年：用最早的已有增速值反推前一年 index
            first_growth = existing_growth.get(str(int(yr) - 1), 1.0)
            prev_idx = index_by_year[yr] / (1 + first_growth / 100)
            growth = round((index_by_year[yr] - prev_idx) / prev_idx * 100, 2)
        else:
            prev_yr = years[i - 1]
            growth = round((index_by_year[yr] - index_by_year[prev_yr]) / index_by_year[prev_yr] * 100, 2)
        new_us_history.append({"date": yr, "value": growth})
    
    # 保留 index 范围之后的已有增速值（如 2026）
    max_idx_year = int(years[-1])
    for yr_str, val in sorted(existing_growth.items(), key=lambda x: int(x[0])):
        if int(yr_str) > max_idx_year:
            new_us_history.append({"date": yr_str, "value": val})
    
    # 按年份排序
    new_us_history.sort(key=lambda x: int(x["date"]))
    
    # 应用修复
    tfp["us"]["history"] = new_us_history
    
    # 顶层 history 也转为增速（保持一致性）
    new_top_history = []
    for i in range(1, len(years)):
        prev_yr = years[i - 1]
        curr_yr = years[i]
        growth = round((index_by_year[curr_yr] - index_by_year[prev_yr]) / index_by_year[prev_yr] * 100, 2)
        new_top_history.append({"date": curr_yr, "value": growth})
    tfp["history"] = new_top_history
    
    return layers, True


def _fix_productivity_descriptions(layers):
    """为 productivity_growth 添加 per-region description。
    
    根因：v3 constraint_rate_regime.structural.indicators.productivity_growth
    只有顶层 description="TFP+资本深化的综合效率指标"，us/cn 没有各自的
    description，导致渲染时两国显示完全相同的文字。
    """
    crr = layers.get("constraint_rate_regime", {})
    structural = crr.get("structural", {})
    indicators = structural.get("indicators", {})
    pg = indicators.get("productivity_growth", {})
    
    if not pg:
        return layers, False
    
    changed = False
    
    us = pg.get("us", {})
    if us and "description" not in us:
        us["description"] = "US nonfarm business sector labor productivity growth (BLS)"
        changed = True
    
    cn = pg.get("cn", {})
    if cn and "description" not in cn:
        cn["description"] = "China labor productivity growth (GDP/employment, NBS)"
        changed = True
    
    return layers, changed


def _fix_productivity_growth(layers, fred_raw):
    """劳动生产率增速(us) —— 用 FRED OPHNFB 真源重建（2026-11-13 修）。

    ⚠ 历史事故（假数据事故 4）：constraint_rate_regime.structural.indicators
    .productivity_growth.us 的 history 只有 4 个点
    （2010Q1=3.0 / 2015Q1=1.8 / 2020Q1=1.0 / 2026Q1=1.2），间隔 5 年、全为 Q1。
    这是从 data/cycle_position.json（v1 原始文件）一路继承下来的手编示意序列，
    全仓无任何脚本采集过该指标，source 却写着「BLS / 国家统计局」。
    真值：OPHNFB 2026Q3 同比 = 2.06%、Q2 = 2.29%、Q1 = 2.81%，
    与写死的 1.2% 差 0.86 个百分点，且 1.2% 恰好落在「低生产率」叙事上，
    会实质性影响自然利率/利率范式层的判断。

    修复：OPHNFB（Nonfarm Business Sector: Real Output Per Hour, 2017=100）
    季频指数 → 同季同比增速，全量替换 history 与 current。
    cn 侧仍为手工汇编（无官方季度序列），保留原值但如实标注。
    """
    crr = layers.get("constraint_rate_regime", {})
    ind = (crr.get("structural", {}) or {}).get("indicators", {}).get("productivity_growth")
    if not isinstance(ind, dict):
        return layers, False
    us = ind.get("us")
    if not isinstance(us, dict):
        return layers, False

    series = ((fred_raw or {}).get("series") or {}).get("ophnfb") or []
    pts = [x for x in series
           if isinstance(x, dict) and x.get("date") and x.get("value") is not None]
    if len(pts) < 5:
        return layers, False

    by_date = {str(x["date"])[:10]: float(x["value"]) for x in pts}
    hist = []
    for d in sorted(by_date):
        m = _re.match(r"^(\d{4})-(\d{2})", d)
        if not m:
            continue
        y, mo = int(m.group(1)), int(m.group(2))
        if mo not in (1, 4, 7, 10):
            continue
        py = "%d-%02d-01" % (y - 1, mo)
        if py not in by_date or not by_date[py]:
            continue
        yoy = round((by_date[d] / by_date[py] - 1) * 100, 2)
        hist.append({"date": "%dQ%d" % (y, (mo - 1) // 3 + 1), "value": yoy})
    if len(hist) < 4:
        return layers, False

    us["history"] = hist
    us["current"] = hist[-1]["value"]
    us["last_updated"] = _period_end(hist[-1]["date"], "quarterly")
    us["unit"] = "%"
    us["frequency"] = "quarterly"
    us["source"] = ("FRED OPHNFB（Nonfarm Business Sector: Real Output Per Hour, "
                    "2017=100）季度指数同比增速，BLS 原始发布")
    us["source_url"] = "https://fred.stlouisfed.org/series/OPHNFB"
    us["caliber_corrected"] = True
    us["caliber_note"] = (
        "原 history 为 4 点手编示意序列（2010Q1/2015Q1/2020Q1/2026Q1，间隔 5 年），"
        "全仓无采集脚本，source 却标 BLS。2026-11-13 起改用 OPHNFB 季度同比真值，"
        "尾点 %s = %.2f%%。" % (hist[-1]["date"], hist[-1]["value"]))
    ind["last_updated"] = us["last_updated"]
    ind["current"] = us["current"]
    ind["history"] = hist
    ind["frequency"] = "quarterly"
    ind["source"] = us["source"]
    ind["source_url"] = us["source_url"]
    ind["caliber_corrected"] = True
    ind["caliber_note"] = us["caliber_note"]

    cn = ind.get("cn")
    if isinstance(cn, dict):
        cn["source"] = ("手工汇编估算：GDP/就业人数，国家统计局。"
                        "中国无官方季度劳动生产率序列，不可自动采集。")
        cn["data_quality"] = dict(cn.get("data_quality") or {}, status="manual_compiled")

    return layers, True


def _fix_new_orders_units(layers):
    """修复 Kitchin us.new_orders 单位混入（D-051 改造：不静默、带值域断言）。

    根因：us.history 交替混入 十亿美元（220-285）与 百万美元（280,000-347,000）。
    FRED DGORDER 原始单位就是百万美元，÷1000 是**固定口径换算**，不是猜单位；
    但历史段已有换算过的点，只能靠量级区分「哪些点还是百万」。

    D-051 改造（对齐 G21）：
      1. 每次换算逐点 WARN（date + 原值 + 换算后值），不静默改数；
      2. 换算结果写进 new_orders["unit_fix"] 台账（rule/converted/samples）；
      3. 换算后做值域断言：DGORDER 十亿美元口径应落在 (50, 800)，
         越界 → data_quality=unit_suspect + 显式 WARN，提示人工核源。
    """
    kitchin = layers.get("cycle_kitchin", {})
    us_data = kitchin.get("us", {})
    new_orders = us_data.get("indicators", {}).get("new_orders", {})
    if not new_orders:
        return layers, False

    hist = new_orders.get("history", [])
    if not hist:
        return layers, False

    has_small = any(item.get("value", 0) < 1000 for item in hist)
    has_large = any(item.get("value", 0) >= 1000 for item in hist)

    if not (has_small and has_large):
        return layers, False

    converted = []
    for item in hist:
        if item.get("value", 0) >= 1000:
            old = item["value"]
            item["value"] = round(old / 1000, 1)
            converted.append({"date": item.get("date"), "from": old, "to": item["value"]})
            print(f"  ⚠ new_orders 单位换算 {item.get('date')}: {old} 百万美元 → {item['value']} 十亿美元")
    if not converted:
        return layers, False

    vals = [x.get("value") for x in hist if isinstance(x.get("value"), (int, float))]
    lo, hi = (min(vals), max(vals)) if vals else (None, None)
    in_range = lo is not None and lo > 50 and hi < 800
    new_orders["unit_fix"] = {
        "rule": "FRED DGORDER 百万美元 ÷1000 = 十亿美元（固定口径换算，非按量级猜单位）",
        "converted": len(converted), "samples": converted[:5],
        "value_range_after": [lo, hi],
        "range_assert": "(50, 800) 十亿美元",
        "status": "pass" if in_range else "suspect",
    }
    if not in_range:
        print(f"  ⚠⚠ new_orders 换算后值域 {lo}~{hi} 越出 (50, 800) 十亿美元 → 标 unit_suspect，需人工核源（不改数）")
        new_orders["data_quality"] = dict(new_orders.get("data_quality") or {}, status="unit_suspect")
    return layers, True


def _check_credit_spread_units(layers):
    """校验 Rate Regime credit_spread_ig 值域（**不再自动改数**）。

    [D-051 2026-12-03] 原实现是「同时存在 <100 与 ≥100 → 大值 ÷1000 当 0.1bp 归一」，
    这是按量级猜单位（G21 静默兜底变体）：2025-12-02~2026-09-02 共 198 点存的是 ~3587
    的错值（既不是 IG 的 0.81 也不是 HY 的 2.83），被 ÷1000 洗成 3.587% 看起来"合理"，
    于是 layer_3 信用环境 8 个月看 358bp（危机水平）而真值 81bp（宽松），全程不报警。
    现在只做值域断言：IG OAS 合理区间 (0, 20]%；越界 → 显式 WARN + unit_check=suspect，
    数据一律不动，交人工核源。
    """
    crr = layers.get("constraint_rate_regime", {})
    mb = crr.get("market_based", {})
    csi = (mb.get("indicators", {}) or {}).get("credit_spread_ig", {})
    if not csi:
        return layers, True
    bad = []
    for label, hlist in (("history", csi.get("history") or []),
                         ("us.history", (csi.get("us") or {}).get("history") or [])):
        for it in hlist:
            if not isinstance(it, dict):
                continue
            v = it.get("value")
            if isinstance(v, (int, float)) and not (0 < v <= 20):
                bad.append((label, it.get("date"), v))
    if bad:
        csi["unit_check"] = {"rule": "0<x<=20 (%)", "status": "suspect",
                             "outliers": len(bad), "sample": bad[:5]}
        print(f"⚠⚠ credit_spread_ig 值域越界 {len(bad)} 点（应 0<x<=20%），样例 {bad[:3]}"
              f" → unit_check=suspect，**不自动改数**，需人工核源")
        return layers, False
    csi["unit_check"] = {"rule": "0<x<=20 (%)", "status": "pass"}
    return layers, True


# ------------------------------------------------------------------
# 【指标回灌】CIO P1-1 复验打回（2026-11-11）：层内 indicators 是静态快照，
# 上游（indicators.json/fred_raw）已到 9-10 月发布期而层内仍停 8 月。
# 每次构建从上游现值回灌：上游 history 尾业务期 > 层内尾业务期时，
# 追加缺失业务期点 + current/last_updated=上游尾业务期（不虚标为今天）。
# 上游缺失/停更的指标（ISM/产能利用率/库存销售比等）不伪造，由数据补采工单处理。
# ------------------------------------------------------------------
INDICATORS_JSON = DATA_DIR.parent / "macro-econ-dashboard" / "data" / "indicators.json"
FRED_RAW_JSON = DATA_DIR / "fred_raw.json"
NBS_RAW_JSON = DATA_DIR / "nbs_high_tech_raw.json"
NBS_INV_JSON = DATA_DIR / "nbs_inventory_raw.json"

# [CIO 2026-11-12] replace_monthly 的逐指标文案表：key 为 ind_key。
# 有 gap_note 的指标自动写 data_gap_note + score_policy（断档禁斜率）。
MONTHLY_META = {
    "high_tech_manufacturing_investment": {
        "source": ("国家统计局 固定资产投资统计司 投资数据解读稿"
                   "（www.stats.gov.cn/sj/sjjd/，月度/季度累计同比）"),
        "caliber": ("1—N 月累计同比（%），全国固定资产投资（不含农户）口径下的"
                    "高技术制造业投资。注意：与「高技术产业投资」不同口径"
                    "（后者 = 高技术制造业 + 高技术服务业），2026 年 1—9 月两者差 0.9pp。"),
        "gap_note": ("2024-12 ~ 2026-01 共 14 个月官方未发布该口径总量增速（仅发布高技术服务业"
                     "投资与分行业分项），属国家统计局发布口径变更，非采集缺失；2026-02 起恢复。"
                     "断档期不做插值。"),
        "gap_reason": "2024-12~2026-01 官方停发，跨该区间算斜率会把断档当跳变",
    },
    "cn_pmi_finished_goods": {
        "source": ("国家统计局 服务业调查中心、中国物流与采购联合会"
                   "《中国采购经理指数运行情况》（www.stats.gov.cn/sj/zxfb/，月度）"),
        "caliber": ("制造业 PMI 分类指数之一「产成品库存」，扩散指数（经季节调整），50 为荣枯线；"
                    ">50 表示产成品库存环比增加的企业占比更高。注意：这是环比扩散指数，"
                    "不是同比增速，与「工业企业产成品存货同比」不同口径。"),
        "gap_note": None,
    },
    "cn_inventory_cycle": {
        "source": ("国家统计局《全国规模以上工业企业利润》月度新闻稿"
                   "（www.stats.gov.cn/sj/zxfb/，正文「产成品存货 X 万亿元，增长 Y%」）"),
        "caliber": ("规模以上工业企业产成品存货同比增速（%），名义值、未剔除价格因素。"
                    "与 PMI 产成品库存扩散指数不同口径：前者是存量同比，后者是环比扩散指数。"),
        "gap_note": ("每年 1 月单月产成品存货数据官方不单独发布——1—2 月合并为一篇稿，"
                     "只给 2 月末值，故序列缺 2025-01 / 2026-01 两个点。属国家统计局"
                     "发布口径，非采集缺失，不做插值。"),
        "gap_reason": "每年 1 月官方不单独发布，跨该月算斜率会把缺失当跳变",
    },
}

# 元组: (层, side, 指标键, 源类型, 源路径, 除数换算 or None)
# [2026-11-12] 全站 source 扫描补遗：25 个指标节点缺 source。
# 只补叶子指标，容器节点（层/side/indicators 中间层）不写 source。
_SOURCE_BACKFILL = {
    "tfp_growth": ("全要素生产率增速（%），手工汇编：美国=Conference Board TFP 年度增速，"
                   "中国=统计局/学界 TFP 测算。年频，来源分散需人工核对，非自动采集。"),
    "productivity_growth": ("劳动生产率增速（%），手工汇编：BLS（美国）/ 统计局（中国）年度数据。"),
    "income_inequality": ("基尼系数（0-1），手工汇编：美国= Census/World Bank，中国= 统计局。"
                          "发布不规律（中国 2 年一更、美国 1 年一更），故 last_updated 常显著早于构建日。"),
    "cn_savings_rate": ("国民储蓄率（%），统计局资金流量表（年频，滞后约 18 个月）。"),
    "breakeven_inflation": "FRED T30YIEM / T10YIE（通胀预期，日频）",
    "real_rate_forward": "FRED DFII10（10 年期 TIPS 实际利率，日频）",
    "term_premium": "FRED ACMTP10（ACM 10 年期期限溢价，日频）",
    "cn_tfp_trend": ("中国 TFP 趋势项，手工汇编：由统计局年度资本/劳动/产出数据测算。"),
    "yield_curve_2s10s": "FRED T10Y2Y（10Y-2Y 利差，日频）",
    "credit_spread_ig": "FRED BAMLC0A0CM（ICE BofA 美国投资级企业债期权调整利差，日频）",
    "realized_volatility": "FRED VIXCLS（VIX 收盘，日频；波动率由该序列派生）",
    "cn_real_rate": "中国实际利率，统计局 CPI + 政策利率手工计算（月频）",
    "key_ratio": ("佩雷斯技术周期关键比率（手工汇编年频，滚动更新；"
                  "年内未结束，故 last_updated 保留年份语义而非 12-31）"),
    "high_rate_tracker": ("高利率跟踪派生序列：由 constraint_rate_regime 的 "
                          "real_rate_forward / term_premium / breakeven_inflation 映射生成，"
                          "非独立采集源。"),
    "国企利润占比": "国家统计局《全国规模以上工业企业利润》——国企利润占规上工业利润总额比重，月频派生",
    "民营经济固定投资增速": "国家统计局《固定资产投资》——民间固定资产投资累计同比（月频）",
    "土地财政依赖度": "财政部《财政收支情况》土地出让收入 ÷ 地方一般公共预算收入（手工计算，年频）",
    "注册制覆盖率": "证监会/沪深交易所 IPO 统计——注册制项目占 A 股 IPO 比重（手工统计，年频）",
    "credit_impulse": ("信用脉冲派生序列：由新增社融/GDP 的同比变化计算相位（phase/phase_code），"
                       "非独立采集源。原始数据=中国人民银行社会融资规模增量、国家统计局 GDP。"),
    "asset_allocation": ("资产配置建议派生节点：由 transmission_table 传导矩阵 + "
                         "cycle_consensus 共识度映射生成，非独立采集源。"),
    "stage_description": ("阶段描述文本派生节点：由 narrative_perez 阶段判定输出，"
                          "非数值指标、非独立采集源。"),
    "narrative_kondratieff": ("康德拉季耶夫长波层：综合评分序列，由层内 tfp_growth / "
                              "技术扩散等分项加权派生，非独立采集源。"),
}

_SRC_BY_PREFIX = [
    ("cross_analysis/high_rate_tracker/",
     "派生：映射自 constraint_rate_regime 的高利率跟踪指标（盈亏平衡通胀/期限溢价/远期实际利率/"
     "信用利差等），非独立采集源"),
]


def _backfill_sources(layers):
    """[CIO 2026-11-12 复验打回] source 覆盖按「任何带 history/current 的节点」口径统计。

    原实现要求节点自带 frequency 字段，导致 18 个节点漏补——多数是子节点未继承父级
    source（如 cn_pmi_finished_goods/cn 的父级已有 NBS 来源），另有派生节点
    （credit_impulse 相位、asset_allocation 配置建议）本就不该有独立采集源。
    现分三层处理：父级继承 → 查表补 → 派生节点写明「非独立采集」。
    """
    filled = []

    def _scan(node, path, parent_src=None):
        if isinstance(node, dict):
            h = node.get("history")
            cur = node.get("current")
            has_obs = (isinstance(h, list) and bool(h)) or cur is not None
            if has_obs and not node.get("source"):
                _segs = [x for x in path.split("/") if x and x not in
                         ("cycle_layers", "indicators", "us", "cn", "eu", "global")]
                # 列表元素（proxy_indicators[i] / high_rate_tracker.indicators[i]）路径段
                # 只剩容器名，查表查不到 → 优先用节点自带的 name 字段（中文指标名）。
                nm = node.get("name") or (_segs[-1] if _segs else (path.split("/")[-1] or path))
                nm = _re.sub(r"\[\d+\]$", "", str(nm))
                txt = _SOURCE_BACKFILL.get(nm)
                # 路径前缀特判：high_rate_tracker 的 9 项是派生映射，非独立采集
                if not txt:
                    for _pre, _txt in _SRC_BY_PREFIX:
                        if path.startswith(_pre):
                            txt = _txt
                            break
                if not txt and parent_src:
                    txt = parent_src
                    node["source_inherited_from"] = path.split("/")[-2] if "/" in path else "父级"
                if txt:
                    node["source"] = txt
                    node["source_backfilled"] = "2026-11-12 全站 source 扫描"
                    filled.append(path or nm)
            _ps = node.get("source") or parent_src
            for k, v in node.items():
                if isinstance(v, (dict, list)):
                    _scan(v, (path + "/" + k) if path else k, _ps)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                _scan(v, f"{path}[{i}]", parent_src)

    _scan(layers, "")
    return filled


UPSTREAM_REFRESH = [
    ("cycle_merrill_3d", "us", "core_cpi", "ind", ["us", "validation", "lagging", "core_cpi"], None),
    ("cycle_merrill_3d", "cn", "cn_cpi", "ind", ["china", "validation", "lagging", "cpi"], None),
    ("cycle_merrill_3d", "cn", "cn_ppi", "ind", ["china", "validation", "lagging", "ppi"], None),
    ("cycle_merrill_3d", "cn", "cn_industrial_va", "ind", ["china", "validation", "coincident", "industrial_prod"], None),
    ("cycle_kitchin", "cn", "cn_pmi_manufacturing", "ind", ["china", "sectors", "corporate", "pmi"], None),
    # ---- 补采工单（CIO 2026-11-11 立项）：fred_raw 四系列 ----
    ("cycle_juglar", "us", "capacity_utilization", "fred", ["mcumfn"], None),
    ("cycle_kitchin", "us", "inventory_sales_ratio", "fred", ["isratio"], None),
    ("cycle_kitchin", "us", "new_orders", "fred", ["dgorder"], 1000.0),   # 百万美元→十亿
    ("cycle_kitchin", "us", "manufacturing_inventories", "fred", ["businv"], 1000.0),  # 百万→十亿；实为商业总库存口径
    # FAI 累计同比（fetch_china gdzctz 自年初累计自算）
    ("cycle_juglar", "cn", "fixed_asset_investment", "ind", ["china", "sectors", "corporate", "fai_yoy_cum"], None),
    # ---- [CIO 2026-11-12 月频停更清单·有源未灌 → 回灌] 朱格拉层美国投资两项 ----
    # BEA 实际值季度序列 → 同比% 后灌入（mode="yoy_q"，日期统一为 'YYYYQn'）
    ("cycle_juglar", "us", "equipment_investment", "fred", ["equip_inv"], None, "yoy_q"),
    ("cycle_juglar", "us", "capex_growth", "fred", ["nonres_inv"], None, "yoy_q"),
    # ---- [CIO 2026-11-12 ISM 方案落地] 美国制造业 PMI 真序列 ----
    # 层内原为 9 个半年采样桩点（2026-01=52.3 系编造，真值 52.6），故用 mode="replace" 整体重建。
    ("cycle_kitchin", "us", "ism_manufacturing", "file", ["ism_pmi.json", "history"], None, "replace"),
    # ---- [CIO 2026-11-12 ①P1] 联邦赤字/GDP 整段重建为年度口径 ----
    # 层内原为季度桩点（尾点 2025Q1=-5.76906）+ current=6.5 编造值（符号反），
    # 故用 mode="replace_annual" 整体重建为 FRED FYFSGDA188S 年度序列。
    ("constraint_debt_cycle", "us", "fiscal_deficit_gdp", "fred", ["deficit_gdp_fy"], None, "replace_annual"),
    # ---- [CIO 2026-11-12 ⑤ 方案 A] 高技术制造业投资：NBS 解读稿解析的月度累计同比整段重建 ----
    # 层内原为 3 个年度桩点（11.8/12.0/12.5，与官方年度值 22.2/9.9/7.0 无法调和），故整体替换。
    ("cycle_juglar", "cn", "high_tech_manufacturing_investment", "nbs", ["high_tech_mfg"], None, "replace_monthly"),
    ("cycle_kitchin", "cn", "cn_pmi_finished_goods", "nbs_inv", ["pmi_finished_goods"], None, "replace_monthly"),
    ("cycle_kitchin", "cn", "cn_inventory_cycle", "nbs_inv", ["inventory_yoy"], None, "replace_monthly"),
]


def _date_key(s):
    """'2026-10'/'2026-10-01'/'2026Q3' -> (2026,10,1) 可比较元组；失败 None。"""
    if not isinstance(s, str):
        return None
    # [CIO 2026-11-12] 季度标签兼容：'2026Q3' 等价于 '2026-07-01'
    _qm = _re.match(r'^(\d{4})\s*[Qq]([1-4])$', s.strip())
    if _qm:
        return (int(_qm.group(1)), (int(_qm.group(2)) - 1) * 3 + 1, 1)
    parts = s.strip()[:10].split("-")
    try:
        y = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 1
        d = int(parts[2]) if len(parts) > 2 else 1
        return (y, m, d)
    except (ValueError, IndexError):
        return None


def _iso_date(s):
    """把季度标签 '2026Q3' 转成可被 JS `new Date()` 解析的该季末 ISO 日期
    '2026-09-30'；其余（'2026-10' / '2026-10-01'）原样返回。
    [CIO 2026-11-12] 回归修复：last_updated 写成 '2026Q3' 会让前端
    new Date('2026Q3')=Invalid Date → days=NaN → 误判「⚠️数据断更」红灯。"""
    if not isinstance(s, str):
        return s
    m = _re.match(r'^(\d{4})\s*[Qq]([1-4])$', s.strip())
    if not m:
        return s
    y, q = int(m.group(1)), int(m.group(2))
    return {1: f"{y}-03-31", 2: f"{y}-06-30", 3: f"{y}-09-30", 4: f"{y}-12-31"}[q]


def _month_end(s):
    """'2026-09' -> '2026-09-30'（前端 new Date 可解析且不虚标到构建日）。"""
    if not isinstance(s, str):
        return s
    m = _re.match(r"^(\d{4})-(\d{2})$", s.strip())
    if not m:
        return _iso_date(s)
    y, mo = int(m.group(1)), int(m.group(2))
    return f"{y}-{mo:02d}-{_calendar.monthrange(y, mo)[1]:02d}"


def _dig(obj, path):
    for k in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(k)
    return obj


def refresh_indicators_from_upstream(layers):
    """从上游现值回灌层内月频指标；返回改动描述列表（供日志）。"""
    if not INDICATORS_JSON.exists():
        return []
    ind = load_json(INDICATORS_JSON)
    fred = load_json(FRED_RAW_JSON) if FRED_RAW_JSON.exists() else {}
    changes = []
    for _item in UPSTREAM_REFRESH:
        layer_key, side, ind_key, src_kind, path, div = _item[:6]
        mode = _item[6] if len(_item) > 6 else "raw"
        node = _dig(layers, [layer_key, side, "indicators", ind_key])
        if not isinstance(node, dict):
            continue
        if src_kind == "ind":
            src = _dig(ind, path)
            src_hist = [h for h in ((src or {}).get("history") or [])
                        if isinstance(h, dict) and h.get("value") is not None and h.get("date")]
        elif src_kind == "file":
            # [CIO 2026-11-12] data/ 下独立采集文件的 history 数组
            _f = DATA_DIR / path[0]
            _doc = load_json(_f) if _f.exists() else {}
            _node = _dig(_doc, path[1:]) if len(path) > 1 else _doc
            src_hist = [h for h in (_node or [])
                        if isinstance(h, dict) and h.get("value") is not None and h.get("date")]
        elif src_kind in ("nbs", "nbs_inv"):
            # [CIO 2026-11-12 ⑤] nbs: data/nbs_high_tech_raw.json（fetch_nbs_high_tech.py）
            # [CIO 2026-11-12 ①] nbs_inv: data/nbs_inventory_raw.json（fetch_nbs_inventory.py）
            _np = NBS_RAW_JSON if src_kind == "nbs" else NBS_INV_JSON
            _nd = load_json(_np) if _np.exists() else {}
            src_hist = [h for h in ((_nd.get("series") or {}).get(path[0]) or [])
                        if isinstance(h, dict) and h.get("value") is not None and h.get("date")]
        else:  # fred_raw
            src_hist = [h for h in ((fred.get("series") or {}).get(path[0]) or [])
                        if isinstance(h, dict) and h.get("value") is not None and h.get("date")]
        if div:
            src_hist = [{"date": h["date"], "value": round(h["value"] / div, 4)} for h in src_hist]
        # [CIO 2026-11-12] 原值季度序列 → 同比%（层内指标是增速口径，不能直接灌原值）
        if mode == "yoy_q":
            _by = {h["date"]: h["value"] for h in src_hist}
            _yoy = []
            for h in src_hist:
                _dk = _date_key(h["date"])
                if _dk is None:
                    continue
                _prev = f"{_dk[0] - 1}-{_dk[1]:02d}-{_dk[2]:02d}"
                _pv = _by.get(_prev)
                if not _pv:
                    continue
                _yoy.append({
                    "date": f"{_dk[0]}Q{(_dk[1] - 1) // 3 + 1}",
                    "value": round((h["value"] / _pv - 1) * 100, 2),
                })
            src_hist = _yoy
        if not src_hist:
            continue
        if mode == "replace_monthly":
            # [CIO 2026-11-12 ⑤ 方案 A] 月度累计同比整段重建。
            # 序列允许存在官方停发造成的断档（2024-12~2026-01），不插值、不补造，
            # 断档原因写入 data_gap_note 随数据交付。
            _keep = [h for h in src_hist if (_date_key(h["date"]) or (0,)) >= (2016, 1, 1)]
            if len(_keep) >= 24:
                _old = node.get("history") or []
                node["history_legacy_stub"] = _old
                node["history"] = [{"date": h["date"], "value": round(float(h["value"]), 2)}
                                   for h in _keep]
                _t = node["history"][-1]
                node["current"] = _t["value"]
                node["last_updated"] = _month_end(_t["date"])
                node["frequency"] = "monthly"
                node["unit"] = "%"
                _meta = MONTHLY_META.get(ind_key) or {}
                if _meta.get("source"):
                    node["source"] = _meta["source"]
                if _meta.get("caliber"):
                    node["caliber"] = _meta["caliber"]
                if _meta.get("gap_note"):
                    node["data_gap_note"] = _meta["gap_note"]
                    # [CIO 2026-11-12 口径裁决] 断档期禁做趋势外推：
                    # 层内打分只允许用 percentile（值分布，与时间连续性无关），
                    # 禁止跨断档区间计算斜率/动量/环比，否则会把空洞当成真实跳变。
                    node["score_policy"] = {
                        "mode": "percentile_only",
                        "slope_across_gap": "forbidden",
                        "reason": _meta.get("gap_reason") or "官方停发，跨该区间算斜率会把断档当跳变",
                    }
                else:
                    node.pop("data_gap_note", None)
                    node.pop("score_policy", None)
                node["current_nulled"] = None
                _pb = percentile_bands(node["history"])
                if _pb:
                    node["percentile"] = _pb
                changes.append(
                    f"{layer_key}.{side}.{ind_key}: 月度累计同比重建 {len(_old)}->{len(_keep)} 点，"
                    f"-> {_t['value']}@{_t['date']}（{_pb.get('current_rank') if _pb else '-'}）")
                continue
        if mode == "replace_annual":
            # 年度口径整段重建：history 只保留 'YYYY' 标签，frequency=annual
            _keep = [h for h in src_hist if (_date_key(h["date"]) or (0,)) >= (2015, 1, 1)]
            if len(_keep) >= 5:
                _old = node.get("history") or []
                node["history_legacy_stub"] = _old
                node["history"] = [{"date": str(h["date"])[:4], "value": round(float(h["value"]), 2)}
                                   for h in _keep]
                _t = node["history"][-1]
                node["current"] = _t["value"]
                # 联邦财年 FY2025 = 2024-10-01~2025-09-30，故 last_updated 取财年末
                node["last_updated"] = f"{_t['date']}-09-30"
                node["frequency"] = "annual"
                node["unit"] = "%"
                node["source"] = "FRED FYFSGDA188S（Federal Surplus or Deficit as Percent of GDP）"
                node["caliber"] = ("联邦财政年度赤字/GDP（负值=赤字；正值=盈余）。"
                                   "财年 10/1–次年 9/30，FY2025 对应 2024-10-01~2025-09-30。"
                                   "原季度桩点（尾点 2025Q1）与编造值 current=6.5 已废弃。")
                node.pop("data_gap_note", None)
                node["current_nulled"] = None
                _pb = percentile_bands(node["history"])
                if _pb:
                    node["percentile"] = _pb
                changes.append(
                    f"{layer_key}.{side}.{ind_key}: 年度口径重建 {len(_old)}->{len(_keep)} 点，"
                    f"-> {_t['value']}@{_t['date']}（{_pb.get('current_rank') if _pb else '-'}）")
                continue
        if mode == "replace":
            _keep = [h for h in src_hist if (_date_key(h["date"]) or (0,)) >= (2016, 1, 1)]
            if len(_keep) >= 24:
                _old = node.get("history") or []
                node["history_legacy_stub"] = _old
                node["history"] = [{"date": h["date"], "value": h["value"]} for h in _keep]
                _t = node["history"][-1]
                node["current"] = _t["value"]
                node["last_updated"] = _iso_date(_t["date"])
                node["source"] = "ISM® Manufacturing PMI®（PR Newswire 分发官方稿）"
                node["frequency"] = "monthly"
                node.pop("data_gap_note", None)
                _pb = percentile_bands(node["history"])
                if _pb:
                    node["percentile"] = _pb
                changes.append(
                    f"{layer_key}.{side}.{ind_key}: 真序列重建 {len(_old)}->{len(_keep)} 点，"
                    f"-> {_t['value']}@{_t['date']}（{_pb.get('current_rank') if _pb else '-'}）")
                continue
        src_tail = src_hist[-1]
        src_tail_key = _date_key(src_tail["date"])
        if src_tail_key is None:
            continue
        hist = node.setdefault("history", [])
        cur_tail_key = _date_key(hist[-1].get("date")) if hist else None
        # 值口径修正场景：上游尾期==层内尾期但值不同（如 capacity_utilization 错值 79.5）
        same_date_diff_val = (
            cur_tail_key is not None and cur_tail_key == src_tail_key
            and hist and abs((hist[-1].get("value") or 0) - src_tail["value"]) > 1e-9)
        if cur_tail_key is not None and cur_tail_key > src_tail_key:
            continue  # 层内新于上游，不回灌
        appended = 0
        for h in src_hist:
            hk = _date_key(h.get("date"))
            if hk is None or (cur_tail_key is not None and hk <= cur_tail_key):
                continue
            hist.append({"date": h["date"], "value": h["value"]})
            appended += 1
        if same_date_diff_val:
            hist[-1]["value"] = src_tail["value"]
        node["current"] = src_tail["value"]
        node["last_updated"] = _iso_date(src_tail["date"])
        node.pop("data_gap_note", None)  # 真值回灌后缺口闭合
        # [CIO 2026-11-12] 回灌后必须重算分位带，否则 current 越出 p75 仍标 p50（自相矛盾）
        _pb = percentile_bands(hist)
        if _pb:
            node["percentile"] = _pb
        if appended or same_date_diff_val:
            changes.append(
                f"{layer_key}.{side}.{ind_key}: -> {src_tail['value']}@{src_tail['date']} (+{appended} points, {_pb.get('current_rank') if _pb else '-'})")
    # Perez 高收益债利差（turning_point_signals 为列表结构，特判）
    perez = layers.get("narrative_perez") or {}
    hy = (fred.get("series") or {}).get("bamlh0a0hym2") or []
    if hy:
        tail = hy[-1]
        tk = _date_key(tail.get("date"))
        for sig in perez.get("turning_point_signals") or []:
            if sig.get("metric") != "HY spread":
                continue
            sk = _date_key(sig.get("last_updated", ""))
            if tk and (sk is None or sk < tk):
                old = sig.get("current_value")
                v = tail["value"]
                sig["current_value"] = v
                sig["last_updated"] = tail["date"]
                sig["status"] = "red" if v >= 6 else ("yellow" if v >= 4 else "green")
                changes.append(f"narrative_perez.HY spread: {old} -> {v}@{tail['date']}")
    return changes


def _fix_core_cpi_index(layers):
    """修复 Merrill us.core_cpi 混入 CPI 指数。
    
    根因：us.history 混入 CPI 指数值（309-336）与增速值（2.8-6.4%）。
    修复：从指数序列计算 YoY 增速，无法计算的条目移除（不伪造数据）。
    """
    merrill = layers.get("cycle_merrill_3d", {})
    us_data = merrill.get("us", {})
    indicators = us_data.get("indicators", {})
    core_cpi = indicators.get("core_cpi", {})
    if not core_cpi:
        return layers, False
    
    hist = core_cpi.get("history", [])
    if not hist:
        return layers, False
    
    # 分离增速值和指数值
    growth_items = [item for item in hist if item.get("value", 0) < 10]
    index_items = [item for item in hist if item.get("value", 0) >= 10]
    
    if not index_items:
        return layers, False  # 无指数值，无需修复
    
    # 构建指数日期映射
    index_by_date = {item["date"]: item["value"] for item in index_items}
    
    # 从指数计算 YoY，只保留可计算的
    converted = []
    removed = 0
    for item in index_items:
        dt = item["date"]
        year, month = dt.split("-")
        target_year = str(int(year) - 1)
        target_date = f"{target_year}-{month}"
        
        if target_date in index_by_date:
            prev_val = index_by_date[target_date]
            curr_val = index_by_date[dt]
            yoy = round((curr_val - prev_val) / prev_val * 100, 2)
            converted.append({"date": dt, "value": yoy})
        else:
            removed += 1
    
    # 合并：保留原增速 + 转换后的增速，按日期排序
    new_hist = growth_items + converted
    new_hist.sort(key=lambda x: x["date"])
    core_cpi["history"] = new_hist
    
    if removed > 0:
        print(f"  ⚠ core_cpi: {removed} 条指数无法计算YoY，已移除（不伪造数据）")
    
    return layers, True


def _fix_high_rate_tracker_history(v4_data):
    """把 constraint_rate_regime 中已有的历史数据映射到 high_rate_tracker。

    根因：cross_analysis.high_rate_tracker 的 9 个指标全部无 history，
    其中 4 个在 constraint_rate_regime 中已有 197-203 条完整数据，
    但 v3 与旧 v4 均未建立映射，前端趋势图因此为空。

    映射（2026-09-24 已逐字段验证）：
      forward_looking.breakeven_inflation → 30Y盈亏平衡通胀
      forward_looking.term_premium        → ACM期限溢价
      forward_looking.real_rate_forward   → 5Y-5Y远期实际利率
      market_based.credit_spread_ig       → 高收益债利差
    """
    crr = v4_data.get("cycle_layers", {}).get("constraint_rate_regime", {})
    hrt_indicators = (
        v4_data.get("cross_analysis", {})
        .get("high_rate_tracker", {})
        .get("indicators", [])
    )
    if not isinstance(hrt_indicators, list):
        return False

    mapping = {
        "30Y盈亏平衡通胀": ("forward_looking", "breakeven_inflation"),
        "ACM期限溢价": ("forward_looking", "term_premium"),
        # [D-051] 已按 G22 正名为 10Y实际利率(TIPS)；旧名保留为别名，防重命名后映射失配
        # （首版改名后 hrt 趋势线 history 变空、current 靠 prev_v4 残留，等于断链）
        "10Y实际利率(TIPS)": ("forward_looking", "real_rate_forward"),
        "5Y-5Y远期实际利率": ("forward_looking", "real_rate_forward"),
        # [D-051 2026-12-03] 原映射是 credit_spread_ig（IG OAS）→ 卡片名却是「高收益债利差」，
        # 且 current_value 2.6% 本身是 HY 量级、阈值 >4% 也是 HY 口径 → 值是 HY、趋势线是 IG，
        # 两套口径拼在一张卡上（误导决策）。改为真 HY 源 FRED BAMLH0A0HYM2（fred_raw 已每日抓取）。
        "高收益债利差": ("__hy_oas__", None),
    }

    fixed = False
    for ind in hrt_indicators:
        if not isinstance(ind, dict):
            continue
        name = ind.get("name", "")
        if name not in mapping:
            continue
        # 仅在确实缺 history 时复制，保证幂等
        if ind.get("history"):
            continue
        group_key, ind_key = mapping[name]
        if group_key == "__hy_oas__":
            # 真 HY OAS：fred_raw.series.bamlh0a0hym2（FRED BAMLH0A0HYM2，日频 %）
            history = []
            try:
                _fr = json.load(open(FRED_RAW_JSON, encoding="utf-8"))
                history = [dict(x) for x in (_fr.get("series", {}).get("bamlh0a0hym2") or [])
                           if isinstance(x, dict) and x.get("date") and x.get("value") is not None]
            except Exception as _e:
                print(f"  ⚠ {name}: 读 HY OAS 失败（{_e}）→ 保持空，不伪造")
            if history:
                ind["history"] = history
                ind["current_value"] = history[-1]["value"]
                ind["as_of"] = history[-1]["date"]
                ind["source"] = "FRED BAMLH0A0HYM2（ICE BofA 美国高收益债 OAS，%）"
                fixed = True
                print(f"  [fix] {name}: 用真 HY OAS {len(history)} 条 <- fred_raw.series.bamlh0a0hym2 "
                      f"（尾 {history[-1]['date']}={history[-1]['value']}，原为 IG 序列误填）")
            continue
        source = (
            crr.get(group_key, {})
            .get("indicators", {})
            .get(ind_key, {})
        )
        history = source.get("history", [])
        if history:
            ind["history"] = history
            fixed = True
            print(f"  [fix] {name}: 复制 {len(history)} 条 history <- {group_key}.{ind_key}")

    return fixed



# ============================================================
# 桩值检测与标记（CIO 2026-11-12 准则 3 红线 · ④全站桩值扫描）
# ============================================================
# 病灶定义（三形态）：
#   A-值脱节   current 与 history 尾点值不一致 → 数据自相矛盾（最硬）
#   B-日期脱节 last_updated 距 history 尾点日期超出该频率容差 → 虚标发布日
#   C-时间戳虚标 last_updated 被写成构建当日，掩盖数据陈旧（B 的子集，单独标注）
# 处置分级（人工核实后登记于此，机器不自动改数）：
#   stub        真桩值：current 是静态占位，禁止当有效值展示（前端灰灯）
#   lag_normal  正常滞后：上游该期确实未发布，值本身有效
#   meta_error  元数据标错：值有效，frequency / last_updated 字段错误
#   unverified  未核实：待 CIO 定级
_STUB_TOL = {"daily": 0.5, "weekly": 1.0, "monthly": 2.2, "quarterly": 5.5, "annual": 20.0}

STUB_REGISTRY = {
    "constraint_debt_cycle/us/indicators/fiscal_deficit_gdp": ("stub",
        "current=6.5 与 history 尾点 2025Q1=-5.76906 符号相反；FRED FYFSGDA188S（联邦赤字/GDP）2025 实为 -5.7527，current=6.5 属编造值，必须摘除或改正。"),
    "constraint_debt_cycle/us/indicators/interest_to_revenue": ("meta_error",
        "值有效：tail 2026Q2 属正常滞后（FRED W006RC1Q027SBEA 收入分项尚未发 Q3，A091RC1Q027SBEA 已到 Q3 但分子分母须同季）。last_updated 被虚标为构建日，需改回 2026Q2 对应日期。"),
    "constraint_rate_regime/structural/indicators/income_inequality/us": ("meta_error",
        "值有效：基尼系数 2 年一更，0.418@2024 为最新可得。last_updated 虚标为构建日。"),
    "constraint_rate_regime/structural/indicators/income_inequality/cn": ("meta_error",
        "值有效：0.36@2022 为最新可得（统计局基尼系数发布不规律）。last_updated 虚标为构建日。"),
    "cycle_juglar/cn/indicators/industrial_capacity_utilization": ("unverified",
        "tail 2026Q2=73.0，需核 NBS 2026Q3 产能利用率是否已发布；last_updated 虚标为构建日。待 CIO 定级。"),
    "constraint_rate_regime/forward_looking/indicators/breakeven_inflation": ("meta_error",
        "值有效：T30YIEM 月度序列，2.27@2026-10-01 为最新。frequency 误标 daily（应 monthly）。"),
    "constraint_debt_cycle/cn/indicators/structural_reform_progress": ("meta_error",
        "值有效：人工综合评估 0.6@2026。frequency 误标 monthly（应 annual），last_updated 2026-06-01 早于年度口径。"),
}

FREQ_FIXES = {
    "cycle_juglar/us/indicators/equipment_investment": "quarterly",
    "constraint_debt_cycle/cn/indicators/structural_reform_progress": "annual",
    "constraint_rate_regime/forward_looking/indicators/breakeven_inflation": "monthly",
}


def _gap_months(a_key, b_key):
    if a_key is None or b_key is None:
        return None
    return round(((a_key[0] - b_key[0]) * 12 + (a_key[1] - b_key[1])) + (a_key[2] - b_key[2]) / 30.0, 1)



def _period_end(d, freq, today=None):
    """把序列尾点日期规范成该频率的期末日期。

    [CIO 2026-11-12] 年频尾点若等于当前年（年内滚动指标，如 key_ratio），
    直接算 12-31 会得到未来日期——比伪造构建日更糟。此时夹到 today。
    """
    s = str(d or "").strip()
    _v = _period_end_raw(s, freq, today)
    if today and _v and len(str(_v)) == 10 and str(_v) > str(today):
        return str(today)
    return _v


def _period_end_raw(s, freq, today=None):
    if freq == "monthly":
        return _month_end(s)
    if freq == "quarterly":
        m = _re.match(r"^(\d{4})Q([1-4])$", s)
        if m:
            y, q = int(m.group(1)), int(m.group(2))
            mo = q * 3
            return f"{y}-{mo:02d}-{_calendar.monthrange(y, mo)[1]:02d}"
    if freq == "annual":
        _m2 = _re.match(r"^(\d{4})-01-01$", s)
        if _m2:
            # [D-052 附四] 年度序列习惯用 YYYY-01-01 当锚点（画图方便），语义是「该年度值」：
            # 新鲜度必须按年末算，否则整整早一年 —— TFP 尾点 2025-01-01 会显示成两年前，
            # 徽标永远像断更，实际源本周才更新。
            if today and int(_m2.group(1)) >= int(str(today)[:4]):
                return s
            return f"{_m2.group(1)}-12-31"
        m = _re.match(r"^(\d{4})$", s)
        if m:
            # 年内未结束的年度值（滚动年频，如 key_ratio / cn_savings_rate）：
            # 算 12-31 是未来日期，夹到 today 又变成构建日虚标 → 保留年份语义。
            if today and int(m.group(1)) >= int(str(today)[:4]):
                return s
            return f"{m.group(1)}-12-31"
    return s


def _fix_last_updated_to_tail(layers, today=None):
    """[CIO 2026-11-12 裁决] last_updated 一律取序列尾点日期，全频率无豁免。

    原实现只修月/季/年频，给日频留了「数据本就当日可得」的豁免。CIO 指出这条
    豁免不成立且被数据反驳：term_premium lu=11-12 而尾点 11-06（差 6 天）、
    credit_spread_ig 差 3 天、yield_curve_2s10s 差 2 天——豁免正好把 6 天陈旧盖住。

    正确规则：尾点等于当日时自然等于构建日，不需要特判；不等时就该如实显示并
    触发黄灯，那正是要看到的东西。无 history 的对象（如 asset_ranking，是当日
    计算结果不是序列）跳过。
    """
    fixed = []

    def _scan(node, path):
        if isinstance(node, dict):
            h = node.get("history") or []
            fq = node.get("frequency")
            lu = node.get("last_updated")
            if fq and lu and h and isinstance(h[-1], dict) and h[-1].get("date"):
                new = _period_end(h[-1]["date"], fq, today) or str(h[-1]["date"])
                if new and str(new) != str(lu):
                    node["last_updated"] = new
                    fixed.append(f"{path.split('/')[-1]}: {lu} -> {new}")
            for k, v in node.items():
                if isinstance(v, (dict, list)):
                    _scan(v, path + "/" + k)
        elif isinstance(node, list):
            for v in node:
                _scan(v, path)

    _scan(layers, "cycle_layers")
    return fixed


def _assert_no_slope_across_gap(layers):
    """[CIO 2026-11-12] 含 data_gap_note 的指标不得出现斜率/动量字段。"""
    bad = []

    def _scan(node, path):
        if not isinstance(node, dict):
            return
        if node.get("data_gap_note"):
            for k in ("slope", "trend_slope", "momentum", "mom_3m", "delta_qoq"):
                if k in node:
                    bad.append(f"{path}.{k}")
        for k, v in node.items():
            if isinstance(v, dict):
                _scan(v, f"{path}.{k}")

    _scan(layers, "cycle_layers")
    return bad

# ----------------------------------------------------------------------------
# [2026-11-13] 无 history 单值节点处置表
# ----------------------------------------------------------------------------
# 事故：annotate_data_quality 的入口条件是 `history` 非空且首元素为 dict，
# hist=[] 的节点直接 return，导致 14 个「只有 current、没有历史序列」的节点
# 从未被桩值扫描覆盖。其中 3 个是付费库手工占位值（Crunchbase/PitchBook、
# Renaissance Capital、ICI/EPFR，均无公开 API、不可能自动采集），却以月频
# 「正常指标」的形态挂在前端，读者无从判断它其实是静态快照。
#
# 处置原则：不删值、不猜值，只打标记说明性质与限制。
_NO_HIST_POLICY = {
    "narrative_perez/indicators/vc_pe_funding": (
        "stub",
        "付费库静态占位：Crunchbase/PitchBook 需订阅、无公开 API，历史序列无法采集。"
        "且 name 称「年度融资额」而 frequency 标 monthly，口径自相矛盾，需人工核实取一。"
    ),
    "narrative_perez/indicators/ipo_count": (
        "stub",
        "付费库静态占位：Renaissance Capital 需订阅、无公开 API，历史序列无法采集。"
    ),
    "narrative_perez/indicators/passive_fund_share": (
        "stub",
        "付费库静态占位：ICI/EPFR 需订阅、无公开 API，历史序列无法采集。"
    ),
    "constraint_debt_cycle/cn/structural_reform/proxy_indicators": (
        "manual_compiled",
        "手工汇编单值：有公开来源（统计局/财政部/证监会）但无历史序列，需手工计算，"
        "不可自动采集。仅代表当前时点，不能用于趋势或分位判断。"
    ),
    "narrative_kondratieff/indicators/gdp_10y_avg": (
        "rolling_single",
        "世界银行 10 年滚动均值，单值口径本身不保留历史序列，属合法单值。"
    ),
    "narrative_kondratieff/indicators/capital_deepening": (
        "rolling_single",
        "各国央行资本深化指标，单值口径本身不保留历史序列，属合法单值。"
    ),
    "constraint_rate_regime/structural/indicators/productivity_growth/cn": (
        "manual_compiled",
        "分国别手工汇编单值：中国劳动生产率增速按 GDP/就业人数估算，无官方季度序列，"
        "不可自动采集；last_updated 继承父级发布日（见 last_updated_inherited_from）。"
    ),
    "constraint_rate_regime/forward_looking/indicators/breakeven_inflation/cn": (
        "manual_compiled",
        "分国别手工汇编单值：中国盈亏平衡通胀率无 TIPS 类可交易通胀挂钩债，"
        "按 CPI 预期与国债收益率差估算，无历史序列；last_updated 继承父级发布日。"
    ),
    "narrative_perez/stage_description": (
        "non_numeric",
        "阶段描述文本派生节点，非数值指标、非独立采集源，不参与桩值判定。"
    ),
}


def annotate_no_history(layers, built_at):
    """[2026-11-13] 补扫「有 current 但无 history」的单值节点。

    annotate_data_quality 只处理 hist 非空的节点；本函数专治 hist 为空的盲区。
    按 _NO_HIST_POLICY 前缀匹配打 data_quality 标记，未命中的一律标
    no_history 待核实（不静默放过）。
    """
    flags = []

    def _scan(node, path):
        if isinstance(node, dict):
            h = node.get("history")
            cur = node.get("current")
            has_hist = isinstance(h, list) and bool(h) and isinstance(h[0], dict)
            if cur is not None and not has_hist and not isinstance(cur, bool):
                status, note = "unverified", "无 history 的单值节点，尚未归类核实"
                for pre, (st, tx) in _NO_HIST_POLICY.items():
                    # 支持容器本身、容器子键、以及列表元素 proxy_indicators[0]
                    if (path == pre or path.startswith(pre + "/")
                            or path.startswith(pre + "[")):
                        status, note = st, tx
                        break
                node["data_quality"] = {
                    "status": status,
                    "kind": "no_history",
                    "current": cur,
                    "unit": node.get("unit"),
                    "last_updated": node.get("last_updated"),
                    "history_points": 0,
                    "timestamp_faked": False,
                    "note": note,
                }
                flags.append({
                    "path": path,
                    "name": _flag_display_name(layers, node, path),
                    "current": cur,
                    "unit": node.get("unit"),
                    "tail_date": None,
                    "tail_value": None,
                    "last_updated": node.get("last_updated"),
                    "frequency": node.get("frequency") or "unknown",
                    "gap_months": None,
                    "kind": "no_history",
                    "timestamp_faked": False,
                    "status": status,
                    "collectable": status in ("stub", "manual_compiled"),
                    "note": note,
                })
            # 快照 items：本函数会往 node 里写 data_quality，直接遍历会踩
            # 「dictionary changed size during iteration」
            for k, v in list(node.items()):
                if k == "data_quality":
                    continue
                if isinstance(v, (dict, list)):
                    _scan(v, f"{path}/{k}" if path else k)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                if isinstance(v, (dict, list)):
                    _scan(v, f"{path}[{i}]")

    for layer_key, layer in (layers or {}).items():
        if isinstance(layer, dict):
            _scan(layer, layer_key)
    return flags


# [2026-11-13] 分国别单值缺 last_updated 的补日期（继承父级，不编新日期）
def fix_inherit_last_updated(layers):
    """子节点缺 last_updated 时继承父级日期（不新造日期）。

    分国别/分市场的子节点（productivity_growth.us、breakeven_inflation.cn 等）
    通常只有 current（部分带 history），last_updated 挂在父级。前端逐节点渲染时
    读到 None 就显示「无日期」，读者无法判断这批数字是哪天的。
    _fix_last_updated_to_tail 要求 lu 非空才修，对这类节点天然跳过，故单列此函数。
    """
    fixed = []

    def _scan(node, path, parent_lu=None):
        if isinstance(node, dict):
            lu = node.get("last_updated")
            if node.get("current") is not None and not lu and parent_lu:
                node["last_updated"] = parent_lu
                node["last_updated_inherited_from"] = (
                    path.rsplit("/", 2)[-2] if path.count("/") >= 1 else "父级")
                fixed.append(path)
                lu = parent_lu
            cur_lu = lu or parent_lu
            for k, v in list(node.items()):
                if k in ("data_quality", "current_nulled"):
                    continue
                if isinstance(v, (dict, list)):
                    _scan(v, f"{path}/{k}" if path else k, cur_lu)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                if isinstance(v, (dict, list)):
                    _scan(v, f"{path}[{i}]", parent_lu)

    for layer_key, layer in (layers or {}).items():
        if isinstance(layer, dict):
            _scan(layer, layer_key)
    return fixed


def fix_high_rate_tracker_dates(out):
    """[2026-11-13] high_rate_tracker.indicators 补 last_updated = 自身 history 尾点。

    事故：父级 high_rate_tracker.last_updated 停在 2026-09-01（73 天前），
    9 个指标自身 last_updated 全为 None，前端 `ind.last_updated || hrtDate`
    于是全部继承这个旧日期 → 5Y-5Y远期实际利率（真数据 11-09）、ACM期限溢价
    （11-06）、高收益债利差（11-09）被统一误标「⚠️数据断更」。
    主人 11-13 截图里那一片断更，大部分是这个日期继承 bug，不是数据真断。
    """
    hrt = (out.get("cross_analysis") or {}).get("high_rate_tracker") or {}
    inds = hrt.get("indicators") or []
    fixed, maxd = [], ""
    for n in inds:
        if not isinstance(n, dict):
            continue
        tail = None
        for x in reversed(n.get("history") or []):
            if isinstance(x, dict) and x.get("date") and x.get("value") is not None:
                tail = x
                break
        if tail:
            raw_d = str(tail["date"])
            fq = n.get("frequency") or "monthly"
            # 规范成 YYYY-MM-DD：前端 new Date('2026Q2') 是 Invalid Date，
            # 算出 NaN 天数后必然落到「⚠️数据断更」，把真数据误标成断更。
            d = _period_end(raw_d, fq) or raw_d
            n["last_updated"] = d
            n["last_updated_raw"] = raw_d
            n["last_updated_from"] = "history_tail"
            fixed.append(f"{n.get('name')}: {raw_d} -> {d}")
            if len(d) == 10 and d > maxd:
                maxd = d
    if maxd:
        hrt["last_updated"] = maxd
    return fixed


# ------------------------------------------------- high_rate_tracker 单源派生（G22/G23）
_HRT_SOURCE = {
    "全球储蓄-投资缺口": ("派生：constraint_rate_regime.savings_investment_gap（% of GDP，年度）",
                          "阈值 <0 与序列同为 % of GDP 口径；数值口径一致，无独立采集源（派生项）"),
    "美国利息/财政收入": ("派生：constraint_rate_regime 财政利息支出/财政收入（%，季度）",
                          "阈值 >20% 与序列同为 % 口径；派生自同层财政序列"),
    "TFP 5年均值": ("FRED MPU4910013（BLS 私营非农全要素生产率年度同比，%）→ 5 年均值",
                   "阈值 <0.5% 与序列同为 % 口径；D-052 附三换源，原序列 1959–2019 来源不明已整体替换"),
    "ECI 5年均值": ("FRED ECICOMP（Employment Cost Index: Total Compensation，指数）→ 同比 → 20 季滚动均值",
                   "阈值 >3.5% 与序列同为 % 口径"),
    "10Y实际利率(TIPS)": ("FRED DFII10（10Y TIPS 实际收益率，%）", "阈值 >1.5% 与序列同为 % 口径"),
    "ACM期限溢价": ("FRED TERMPREM10（ACM 10Y 期限溢价，%）", "阈值 >0.5% 与序列同为 % 口径"),
    "30Y盈亏平衡通胀": ("FRED T30YIE（30Y 盈亏平衡通胀率，%）", "阈值 >2.5% 与序列同为 % 口径"),
    "高收益债利差": ("FRED BAMLH0A0HYM2（ICE BofA 美国高收益债 OAS，%）",
                    "阈值 >4% 为 HY OAS 口径，与序列同源（D-051 前挂 IG 序列，永远触发不了）"),
    "核心PCE": ("FRED PCEPILFE（核心 PCE 价格指数同比，%）", "阈值 >3% 与序列同为 % 口径"),
}

NEAR_RATIO = 0.10          # 未突破但距阈值 ≤10%|阈值| → yellow「接近阈值」
_STATUS_LABEL = {"red": "突破阈值", "yellow": "接近阈值", "green": "安全"}


def _derive_breach_status(ind):
    """G23 单源派生：只算 is_breached，status 由它 + 阈值距离映射，禁止两处各写一套。

    返回 (breached, status, err)。
    """
    cv, tv, tt = ind.get("current_value"), ind.get("threshold_value"), ind.get("threshold_type")
    if not isinstance(cv, (int, float)) or not isinstance(tv, (int, float)):
        return None, None, "current_value/threshold_value 非数值"
    if tt == "greater_than":
        breached = cv > tv
    elif tt == "less_than":
        breached = cv < tv
    elif tt in ("abs_greater_than", "abs_gt"):
        breached = abs(cv) > abs(tv)
    else:
        return None, None, f"未知 threshold_type={tt!r}"
    dist = abs(cv - tv) / (abs(tv) if abs(tv) > 1e-9 else 1.0)
    status = "red" if breached else ("yellow" if dist <= NEAR_RATIO else "green")
    return breached, status, None


def _tfp_5y_from_fred():
    """BLS TFP 年度同比（FRED MPU4910013）→ 5 年滚动均值。

    D-052 附三：原序列停在 2019、source 声明 OPHNFB（2015 起、且是劳动生产率不是 TFP），
    口径不实。CIO 裁决整段替换，不与旧 61 点拼接（口径不同源，拼接就是造假）。
    """
    fr = load_json(DATA_DIR / "fred_raw.json")
    raw = (fr.get("series") or {}).get("tfp_private") or []
    pts = [(x["date"], float(x["value"])) for x in raw if x.get("value") is not None]
    out = []
    for i in range(5, len(pts) + 1):
        win = [v for _, v in pts[i - 5:i]]
        out.append({"date": pts[i - 1][0], "value": round(sum(win) / 5, 4)})
    return out


def _eci_5y_from_fred():
    """ECI 5 年均值（%）← FRED ECICOMP 指数同比的 20 季滚动均值。

    原序列（-2.71 这类 ±2.7 的震荡值）是「变化率之差」口径，与卡片名「ECI 5年均值」
    和阈值「>3.5%」都不是一回事，ECI 同比不可能负增长 —— 典型 G22 口径错配，
    这种错配下阈值永远触发不了（等于永久静默）。此处按卡片名与阈值重建真口径。
    """
    try:
        doc = json.loads(FRED_RAW_JSON.read_text(encoding="utf-8"))
        arr = ((doc.get("series") or {}).get("ecicomp") or [])
    except Exception as e:
        print(f"  ⚠ ECI 重建跳过：读 fred_raw 失败（{e}）→ 保持原值，不伪造")
        return None
    m = {str(x["date"])[:7]: x["value"] for x in arr
         if isinstance(x, dict) and x.get("value") is not None}
    yoy = []
    for k in sorted(m):
        y, mm = k.split("-")[:2]
        pk = f"{int(y) - 1}-{mm}"
        if pk in m and m[pk]:
            yoy.append((k, (m[k] / m[pk] - 1) * 100))
    if len(yoy) < 20:
        return None
    roll = []
    for i in range(20, len(yoy) + 1):
        win = [v for _, v in yoy[i - 20:i]]
        roll.append({"date": yoy[i - 1][0] + "-01", "value": round(sum(win) / len(win), 3)})
    return roll


def sync_high_rate_tracker_values(out):
    """G22：阈值-序列必须同源。逐项把 current_value 对齐自身序列尾点 / 真源尾点。

    事故（2026-12-03 CIO 验收）：9 项里 4 处对不上 —— HY 卡片 current 仍 2.6（真值 3.6）、
    ACM 0.7（真值 0.87）、30Y 盈亏平衡 2.4（真值 2.27）、ECI -2.71（口径完全错）。
    根因是卡片值手写、序列另存，两处各走各的。
    """
    hrt = (out.get("cross_analysis") or {}).get("high_rate_tracker") or {}
    inds = hrt.get("indicators") or []
    log = []

    # 5Y-5Y远期实际利率：序列实为 FRED DFII10（10Y TIPS 实际收益率），名不对实 → 正名
    for ind in inds:
        if not isinstance(ind, dict):
            continue
        if "5Y-5Y" in str(ind.get("name") or ""):
            ind["name"] = "10Y实际利率(TIPS)"
            ind["caliber_note"] = ("[D-051] 原名「5Y-5Y远期实际利率」与序列不符：该序列是 "
                                   "FRED DFII10（10Y TIPS 实际收益率，2015-01 起日频），"
                                   "5Y5Y 远期实际利率需 5Y/10Y 双点 TIPS 拆分，本仓无该数据源。"
                                   "按 G22 正名为「10Y实际利率(TIPS)」，阈值 >1.5% 口径不变。")
            log.append(f"5Y-5Y远期实际利率 → 正名 10Y实际利率(TIPS)（序列实为 DFII10）")

    # [D-052 附 2026-12-03] 储蓄缺口是年度手编序列（1981–2024，尾点 2024=current），
    # 但卡片没有 last_updated → 页面一个新鲜度徽标都不显示，等于「沉默的旧数据」。
    # 补 2024-12-31 让年频断更可见（2025 年度值本仓无采集源，未编译，不伪造）。
    for ind in inds:
        if not isinstance(ind, dict):
            continue
        if str(ind.get("name") or "") == "全球储蓄-投资缺口" and not ind.get("last_updated"):
            ind["last_updated"] = "2024-12-31"
            ind["caliber_note"] = ("[D-052 附] 年度序列（1981–2024），尾点 2024=current_value；"
                                   "2025 年度值本仓无采集源，未编译。补 last_updated 使断更在页面可见。")
            log.append("全球储蓄-投资缺口: last_updated → 2024-12-31（年度序列，2025 未编译）")

    # TFP 5年均值：按 BLS MPU4910013 整段替换（CIO 裁决 2026-12-03，不与旧序列拼接）
    _tfp = _tfp_5y_from_fred()
    for ind in inds:
        if not isinstance(ind, dict) or str(ind.get("name") or "") != "TFP 5年均值":
            continue
        if not _tfp:
            log.append("TFP 5年均值: fred_raw 缺 tfp_private，未重建（保留原序列并已标口径未验证）")
            continue
        old_cv = ind.get("current_value")
        ind["history"] = _tfp
        ind["current_value"] = _tfp[-1]["value"]
        ind["unit"] = "%"
        ind["frequency"] = "annual"
        ind["as_of"] = _tfp[-1]["date"][:4]
        # [D-052 附四] 年度值按年末计：源是「2025 年度值」，用 2025-01-01 会让新鲜度整整早一年
        ind["last_updated"] = _period_end(_tfp[-1]["date"], "annual")
        ind["source"] = ("FRED MPU4910013（BLS 私营非农全要素生产率年度同比，%）"
                         "→ 5 年滚动均值；阈值 <0.5% = 生产率停滞")
        ind["caliber_note"] = ("[D-052 附三] BLS 非农私营部门全要素生产率年度同比（FRED MPU4910013）"
                               f"的最近 5 年均值，as_of={ind['as_of']}。原序列 1959–2019 来源不明、"
                               "source 声明 OPHNFB（实为劳动生产率、且 2015 起）不实，已整段替换、"
                               "不与旧点拼接。")
        if not (isinstance(old_cv, (int, float)) and abs(old_cv - ind["current_value"]) < 1e-6):
            log.append(f"TFP 5年均值: current {old_cv} → {ind['current_value']}"
                       f"（MPU4910013 五均，{len(_tfp)} 点，尾 {_tfp[-1]['date']}）")

    # [D-052 附三] 兜底：任何 hrt 条目仍缺 last_updated 的，显式标 unknown
    # （页面会渲染「更新日期未知」，不许静默；有历史尾点日期的先用尾点日期，不猜）
    for ind in inds:
        if not isinstance(ind, dict) or ind.get("last_updated"):
            continue
        hist = [x for x in (ind.get("history") or []) if isinstance(x, dict) and x.get("date")]
        if hist:
            ind["last_updated"] = str(hist[-1]["date"])
            log.append(f"{ind.get('name')}: last_updated ← 历史尾点 {ind['last_updated']}")
        else:
            ind["last_updated"] = "unknown"
            log.append(f"{ind.get('name')}: last_updated = unknown（无历史尾点，页面显示「更新日期未知」）")

    # ECI 5 年均值：按真源重建口径
    _eci = _eci_5y_from_fred()
    for ind in inds:
        if not isinstance(ind, dict):
            continue
        if "ECI" in str(ind.get("name") or "") and _eci:
            old = ind.get("current_value")
            ind["history"] = _eci
            ind["current_value"] = _eci[-1]["value"]
            if isinstance(old, (int, float)) and abs(old - ind["current_value"]) < 1e-6:
                continue
            ind["unit"] = "%"
            ind["frequency"] = "quarterly"
            ind["source"] = ("FRED ECICOMP（Employment Cost Index: Total Compensation，指数）"
                             "→ 同比 → 20 季滚动均值；阈值 >3.5% = 薪资通胀压力高")
            ind["caliber_note"] = ("[D-051] 原序列是「变化率之差」口径（±2.7 震荡、含负值），"
                                   "与卡片名/阈值都不是一回事（G22 口径错配→永久静默）；"
                                   "已按 ECICOMP 真源重建为 ECI 同比 5 年均值。")
            log.append(f"ECI 5年均值: current {old} → {ind['current_value']}（按 ECICOMP 同比 20 季滚动均值重建）")
            continue

        if str(ind.get("name") or "") == "核心PCE":
            ind["caliber_note"] = ("[D-051] 序列为 FRED PCEPILFE 同比口径（1960-01 起 802 点，"
                                   "2022 峰值 5.3~5.6 与公开数据一致），阈值 >3% 与序列同口径；"
                                   "与 CPI 核心（CPILFESL 同比 2.57）的差属两个指数口径差异，"
                                   "本批未复核源文件版本，列入口径待核清单。")

        # 通用：current_value 必须等于自身 history 尾点（差 >0.5% 即同步）
        hist = [x for x in (ind.get("history") or [])
                if isinstance(x, dict) and isinstance(x.get("value"), (int, float))]
        if not hist:
            continue
        tail = hist[-1]
        cv = ind.get("current_value")
        if isinstance(cv, (int, float)):
            rel = abs(cv - tail["value"]) / (abs(tail["value"]) if abs(tail["value"]) > 1e-9 else 1.0)
            if rel > 0.005:
                ind["current_value"] = tail["value"]
                ind["as_of"] = str(tail["date"])[:10]
                log.append(f"{ind.get('name')}: current {cv} → {tail['value']}（对齐序列尾点 {tail['date']}）")
    return log


# [D-052 / CIO 裁决 2026-12-03] 分层语义修正：market_based = 市场定价，
# 核心PCE 是 BLS 官方统计（物价侧），ECI（工资侧）已在 structural，两者同属「薪资/物价」
# 一件事的两面，分家没道理 → 归 structural。
_HRT_LAYER_FIX = {"核心PCE": "structural"}

# [D-052 附 / CIO 裁决 2 2026-12-03] 贴阈值的三条改两位小数：
# 一位小数下 HY 3.6 距 4% 阈值只差 0.4，0.1 的分辨率吃掉阈值距离的 25%；
# 核心PCE 3.26 显示 3.3，看不出超阈值 0.26 还是 0.34。按指标配置，不是全局改。
_HRT_DECIMALS = {"高收益债利差": 2, "核心PCE": 2, "ECI 5年均值": 2}


def derive_high_rate_flags(out):
    """G23：is_breached/status/status_label 单源派生 + 汇总计数重算。"""
    hrt = (out.get("cross_analysis") or {}).get("high_rate_tracker") or {}
    inds = hrt.get("indicators") or []
    log, cnt, breached_names = [], {}, []
    for ind in inds:
        if not isinstance(ind, dict):
            continue
        _dec = _HRT_DECIMALS.get(str(ind.get("name") or ""))
        if _dec and ind.get("decimals") != _dec:
            ind["decimals"] = _dec
            log.append(f"{ind.get('name')}: decimals → {_dec}（贴阈值指标需两位小数）")
        _fix = _HRT_LAYER_FIX.get(str(ind.get("name") or ""))
        if _fix and ind.get("layer") != _fix:
            log.append(f"{ind.get('name')}: layer {ind.get('layer')} → {_fix}（分层语义修正）")
            ind["layer"] = _fix
        breached, status, err = _derive_breach_status(ind)
        if err:
            ind["status_check"] = {"status": "unresolved", "why": err}
            log.append(f"{ind.get('name')}: 派生失败（{err}）→ 标 unresolved，不猜")
            continue
        old = (ind.get("is_breached"), ind.get("status"))
        ind["is_breached"] = breached
        ind["status"] = status
        ind["status_label"] = _STATUS_LABEL[status]
        ind["status_source"] = "derived: is_breached → status（G23 单源派生）"
        ind.pop("status_check", None)
        if old != (breached, status):
            log.append(f"{ind.get('name')}: is_breached {old[0]}→{breached} / status {old[1]}→{status}"
                       f"（{ind.get('current_value')} vs {ind.get('threshold')}）")
        layer = ind.get("layer") or "other"
        cnt[layer] = cnt.get(layer, 0) + (1 if breached else 0)
        if breached:
            breached_names.append(ind.get("name"))

    hrt["structural_breached"] = cnt.get("structural", 0)
    hrt["forward_looking_breached"] = cnt.get("forward_looking", 0)
    hrt["market_based_breached"] = cnt.get("market_based", 0)
    total = sum(cnt.values())
    near = [i.get("name") for i in inds if isinstance(i, dict) and i.get("status") == "yellow"]
    hrt["assessment_detail"] = (
        f"{len(inds)}个指标中{total}个已突破阈值"
        f"（{cnt.get('structural',0)}个结构性+{cnt.get('forward_looking',0)}个前瞻"
        f"+{cnt.get('market_based',0)}个市场），{len(near)}个处于观察区间"
        + (f"（{'、'.join(near)}）" if near else "")
        + f"。突破项：{'、'.join(breached_names) if breached_names else '无'}。"
        "（计数与状态由 G23 单源派生自动重算，不再手写）")
    hrt["flags_derived_at"] = "build_cycle_position_v4（G23）"

    # G22：阈值口径显式声明（阈值与 current_value 必须同源，口径不匹配=永久静默）
    for ind in inds:
        if not isinstance(ind, dict) or ind.get("threshold_value") is None:
            continue
        _name = str(ind.get("name") or "")
        if _name in _HRT_SOURCE:
            _src, _cn = _HRT_SOURCE[_name]
            ind["source"] = _src
            ind.setdefault("caliber_note", _cn)
        src = str(ind.get("source") or "")
        unit = str(ind.get("unit") or "")
        has_specific = any(k in src for k in ("FRED", "BLS", "NBS", "UN ", "国家统计局", "ECICOMP", "派生："))
        ind["threshold_caliber"] = {
            "threshold": ind.get("threshold"),
            "unit": unit,
            "series_source": src[:120],
            "match": "verified" if (has_specific and unit and ind.get("caliber_note")) else "unverified",
            "note": (ind.get("caliber_note")
                     or ("阈值与序列同为 " + unit + " 口径" if unit else "缺单位声明，需补口径")),
        }
    return log


# ---------------------------------------------------------------- 兜底副本同步
FALLBACK_FILE = DATA_DIR / "cycle_position.json"


def sync_fallback_cycle_position(out):
    """兜底副本 `cycle_position.json` 的 high_rate_tracker 与 v4 对齐。

    事故（D-052 CIO 验收）：v4 修好后 `cycle_position.json` 仍是 ECI −2.71@2024、
    名字还是「5Y-5Y远期实际利率」。前端 v4 加载失败时 `renderTab` 会回退到这份旧数据，
    页面就显示旧错值——兜底副本不许留错值。
    """
    if not FALLBACK_FILE.exists():
        return ["兜底副本不存在，跳过"]
    fb = load_json(FALLBACK_FILE)
    hrt4 = (out.get("cross_analysis") or {}).get("high_rate_tracker")
    if not hrt4:
        return []
    fb.setdefault("cross_analysis", {})["high_rate_tracker"] = json.loads(
        json.dumps(hrt4, ensure_ascii=False))
    log = ["high_rate_tracker 9 条 ← v4（含 history，兜底副本不再留旧错值）"]

    # [D-052 附七 / CIO 2026-12-04] market_based 整块同步。
    # 事故：新增 credit_spread_baa 只进了 v4，兜底副本里没有这个 key——v4 加载失败回退时
    # Baa 卡片凭空消失；同时 2s10s/IG/vol 在兜底副本里各少 2 点、current 是旧值。
    # 兜底副本的价值就是「v4 挂了也能看」，留旧值等于在最需要它的时候显示错数。
    # 用整块覆盖而不是逐 key 补：v4 的字段集是兜底副本的超集（已验证），逐 key 补会漏新增指标。
    mb4 = (((out.get("cycle_layers") or {}).get("constraint_rate_regime") or {})
           .get("market_based"))
    if mb4:
        fb.setdefault("cycle_layers", {}).setdefault(
            "constraint_rate_regime", {})["market_based"] = json.loads(
                json.dumps(mb4, ensure_ascii=False))
        n = len((mb4.get("indicators") or {}))
        log.append(f"market_based {n} 个指标 ← v4（新增 credit_spread_baa，旧点位不再留底）")

    fb.setdefault("_meta", {})["hrt_synced_at"] = (out.get("_meta") or {}).get("v4_built_at")
    fb["_meta"]["hrt_synced_from"] = "cycle_position_v4.json（D-052 兜底副本同步）"
    fb["_meta"]["market_based_synced_at"] = (out.get("_meta") or {}).get("v4_built_at")
    save_json(FALLBACK_FILE, fb)
    return log


# ---------------------------------------------------------------- v3 回写（G23 单源）
_HRT_V3_RENAME = {"5Y-5Y远期实际利率": "10Y实际利率(TIPS)"}
_HRT_V3_FIELDS = (
    "name", "current_value", "as_of", "unit", "frequency",
    "threshold", "threshold_type", "threshold_value",
    "is_breached", "status", "status_label", "status_source",
    "source", "caliber_note", "threshold_caliber", "layer",
    # [D-052 附四] last_updated 必须一起同步：v3 缺这个字段 → 卡片徽标沉默（G21 变体）
    "last_updated", "last_updated_raw", "last_updated_from", "decimals",
)


# ------------------------------------------------- point ledger（D-052 附五）
_LEDGER_FILE = Path(__file__).resolve().parent.parent / "data" / "rejected_points.json"


def _attach_percentile_snapshot(out):
    """给 market_based 每个指标挂「分位 + 窗口长度」快照。

    [CIO 2026-12-04 裁定] 分位结论必须同时报样本窗口长度——3 年分位与 40 年分位
    不可互换。IG OAS 74.9% 被误读成「信用环境偏紧」，而它只有 2023-11 起 3 年样本，
    这三年恰是史上最低区间，把最松的环境说成了偏紧。

    光靠 caliber_note 里写一句话不够：窗口长度得是**数据的一部分**，谁引用分位都得
    顺手拿到窗口，否则下次还会有人只抄一个百分数走。所以快照里三样一起存：
    `pct`（分位）、`window_years`/`window_start`（窗口）、`n`（样本数）。

    数值每次 build 重算，不手写——手写的百分数第二天就是错的。
    """
    import bisect
    from datetime import date as _date
    log = []
    mb = (((out.get("cycle_layers") or {}).get("constraint_rate_regime") or {})
          .get("market_based") or {})
    for key, ind in (mb.get("indicators") or {}).items():
        if not isinstance(ind, dict):
            continue
        hist = [p for p in (ind.get("history") or [])
                if isinstance(p, dict) and p.get("value") is not None]
        if len(hist) < 30:
            continue
        hist = sorted(hist, key=lambda x: x["date"])
        vals = [p["value"] for p in hist]
        cur = ind.get("current")
        if cur is None:
            cur = vals[-1]
        pct = round(bisect.bisect_left(sorted(vals), cur) / len(vals) * 100, 1)
        # [2026-12-04 修] window_years 必须按**日期跨度**算，不能按 n/252。
        # 原写法对稀疏序列会严重低估：realized_volatility 当时 n=259、跨度 6.9 年，
        # 却被算成「1.0 年」，于是「98.5% 分位」看起来只比过去一年高，实际分母是 7 年里的
        # 259 个散点。改用日期跨度，并额外输出 density（实际点数 / 该跨度应有的交易日数），
        # 让「稀疏」这件事自己显形——密度低就等于分母不可靠，别等人去猜。
        _d0 = _date.fromisoformat(hist[0]["date"] if len(hist[0]["date"]) == 10 else hist[0]["date"] + "-01")
        _d1 = _date.fromisoformat(hist[-1]["date"] if len(hist[-1]["date"]) == 10 else hist[-1]["date"] + "-01")
        _span_days = max((_d1 - _d0).days, 1)
        _span_years = round(_span_days / 365.25, 1)
        _per_year = {"daily": 252, "weekly": 52, "monthly": 12, "quarterly": 4, "yearly": 1}.get(
            (ind.get("frequency") or "monthly").lower(), 12)
        _expect = max(int(_span_days / 365.25 * _per_year), 1)
        # [CIO 2026-12-04] 粒度不一致的序列：pct 必须带 pct_note，宁可报一个诚实的保守数，
        # 不要报一个精确的错数。cn_real_rate 2020-2022 只有半年频（2/2/5 点），2022-10 起才月频，
        # 于是 2020-2022 这段低值样本的权重被压到约 1/4 —— 数据没丢，是粒度粗，
        # 但它对分位的伤害是实的：29.1% 是**低估**，直接报会让「实际利率偏低」显得比实际强。
        _gran = {
            "cn_real_rate": {
                "granularity": "mixed(2020-2022 半年频 / 2023+ 月频)",
                "pct_note": ("前段半年频把 2020-2022 的低值样本权重压到约 1/4（该段本应约 36 个样本，"
                             "实际 9 个），补齐到月频后分位约 40-45%。方向不变（仍在中低位），"
                             "但 **29.1% 是低估**，不得据此说「实际利率显著偏低」。"),
            },
        }.get(key)
        ind["percentile_snapshot"] = {
            "as_of": hist[-1]["date"],
            "n": len(vals),
            "window_start": hist[0]["date"],
            "window_end": hist[-1]["date"],
            "window_years": _span_years,
            "density": round(len(vals) / _expect, 2),
            "pct": pct,
            "median": round(sorted(vals)[len(vals) // 2], 3),
            "min": min(vals),
            "max": max(vals),
            "caliber": "pct 仅在 window 内可比，跨窗口不可比",
        }
        if _gran:
            ind["percentile_snapshot"].update(_gran)
        log.append(f"{key} pct={pct}% / {len(vals)} 点 / {_span_years} 年 / 密度{round(len(vals)/_expect,2)}")
    return log


def _apply_point_ledger(out):
    """把 data/rejected_points.json 应用到 high_rate_tracker，并在节点上留痕。

    为什么必须在 build 里做（而不是一次性补丁）：
    hrt 指标节点是 build 重新组装的，手写进 JSON 的 rejected_points/corrected_points
    下一次 build 就被抹掉——2026-12-03 首次入库后 history_guard 立刻报 6 处 REMOVED。
    台账是输入，不是产物：每次 build 重放 drop/set，留痕字段随节点一起重建，
    这样「删了哪些点、为什么删、谁裁的」不会因为一次 rebuild 蒸发。
    """
    try:
        with open(_LEDGER_FILE, encoding="utf-8") as f:
            entries = (json.load(f) or {}).get("entries") or []
    except Exception:
        return []
    hrt = (out.get("cross_analysis") or {}).get("high_rate_tracker") or {}
    inds = {it.get("name"): it for it in (hrt.get("indicators") or []) if isinstance(it, dict)}
    done = []
    for e in entries:
        if e.get("status") != "applied":
            continue
        it = inds.get(e.get("series"))
        if not it:
            continue
        hist = it.get("history")
        if not isinstance(hist, list):
            continue
        d, act = e.get("date"), e.get("action")
        if act == "drop":
            keep = [x for x in hist if not (isinstance(x, dict) and str(x.get("date")) == d)]
            if len(keep) != len(hist):
                it["history"] = keep
                done.append(f"{e.get('series')} 删 {d}")
            it.setdefault("rejected_points", [])
            if not any(x.get("date") == d for x in it["rejected_points"]):
                it["rejected_points"].append({k: e.get(k) for k in
                    ("date", "value", "reason", "evidence", "source_commit", "decided_by")})
        elif act == "set" and e.get("new_value") is not None:
            for x in hist:
                if isinstance(x, dict) and str(x.get("date")) == d:
                    if x.get("value") != e["new_value"]:
                        x["value"] = e["new_value"]
                        done.append(f"{e.get('series')} 改 {d} → {e['new_value']}")
                    break
            it.setdefault("corrected_points", [])
            if not any(x.get("date") == d for x in it["corrected_points"]):
                it["corrected_points"].append({k: e.get(k) for k in
                    ("date", "new_value", "reason", "evidence", "source_commit", "decided_by")})
    return done


def sync_high_rate_tracker_to_v3(out, v3):
    """把 high_rate_tracker 的单源派生结果回写 v3，避免 v3/v4 各存一套状态。

    事故（2026-12-03 CIO 插单）：v3 里 status 与 is_breached 是两套手写值，
    「核心PCE 3.26>3.0 却 is_breached=false 而 status=red」这种自相矛盾由此而来。
    v4 已按 G23 单源派生，这里把结果同步回 v3，保证前端读哪份都一致。

    刻意不灌 history：v3 是轻量产物（TIPS/ACM/30Y/HY 的 history 在 v3 里本就是空数组，
    日频全量序列只在 v4）。首版曾整段复制 → v3 从 59.9k 行涨到 88.2k 行（+28k），
    等于给前端发布物凭空塞 6000 个日频点。规则改为：v3 原本有 history 的才同步 history。
    """
    hrt4 = (out.get("cross_analysis") or {}).get("high_rate_tracker") or {}
    hrt3 = ((v3.get("cross_analysis") or {}).get("high_rate_tracker") or {})
    inds3 = hrt3.get("indicators") or []
    by_name = {}
    for ind in inds3:
        if isinstance(ind, dict):
            by_name[str(ind.get("name") or "")] = ind

    log = []
    for ind in (hrt4.get("indicators") or []):
        if not isinstance(ind, dict):
            continue
        name = str(ind.get("name") or "")
        tgt = by_name.get(name)
        if tgt is None:
            for old, new in _HRT_V3_RENAME.items():
                if new == name:
                    tgt = by_name.get(old)
                    break
        if tgt is None:
            log.append(f"{name}: v3 无同名条目，跳过（需人工确认是否新增）")
            continue
        changed = []
        for f in _HRT_V3_FIELDS:
            if f not in ind:
                continue
            if tgt.get(f) != ind[f]:
                tgt[f] = json.loads(json.dumps(ind[f], ensure_ascii=False))
                changed.append(f)
        # [D-052 / CIO 裁决 2] v3 是轻量副本，日频全量只在 v4；显式声明，
        # 免得下次又有人把它当监测对象（本轮三条假断更就是这么来的）
        if not (isinstance(tgt.get("history"), list) and tgt["history"]):
            if tgt.get("history_available") is not False:
                tgt["history_available"] = False
                tgt["history_note"] = "轻量副本：本指标日频/全量历史见 cycle_position_v4.json"
                changed.append("history_available=false")
        elif tgt.get("history_available") is not None:
            tgt.pop("history_available", None)
            tgt.pop("history_note", None)
            changed.append("history_available 清除")

        h3 = tgt.get("history")
        if isinstance(h3, list) and h3:
            h4 = ind.get("history") or []
            if len(h4) != len(h3) or (h4 and h3 and h4[-1].get("value") != h3[-1].get("value")):
                tgt["history"] = json.loads(json.dumps(h4, ensure_ascii=False))
                changed.append("history")
        if changed:
            log.append(f"{name}: {'/'.join(changed)}")

    for k in ("structural_breached", "forward_looking_breached",
              "market_based_breached", "assessment_detail", "flags_derived_at"):
        if k in hrt4 and hrt3.get(k) != hrt4[k]:
            hrt3[k] = hrt4[k]
            log.append(f"high_rate_tracker.{k}")
    if log:
        save_json(V3_FILE, v3)
    return log


# ---------------------------------------------------------------- 镜像对齐
_REGION_CN = {"us": "美国", "cn": "中国"}

# 桩值清单里少数节点没有 name，靠 path 叶子命名会输出 `stage_description` 这种裸 key
_FLAG_NAME_FALLBACK = {
    "narrative_perez/stage_description": "佩雷斯阶段描述",
    "narrative_perez/indicators/vc_pe_funding": "全球VC/PE年度融资额",
}

def _flag_display_name(layers, node, path):
    """桩值清单的可读名（2026-11-13 修）。

    原实现 `node.get("name") or path.rsplit("/")[-1]`：us/cn 镜像子对象自身没有 name，
    清单里就出现「us：rolling_single，当前显示 2.2%」——读者不知道是哪条指标。
    """
    nm = node.get("name")
    if isinstance(nm, str) and nm.strip() and nm not in ("us", "cn"):
        return nm
    parts = path.split("/")
    leaf = parts[-1]
    if leaf in _REGION_CN:
        parent = _dig(layers, parts[:-1])
        pname = (parent.get("name") if isinstance(parent, dict) else None) or parts[-2]
        return "%s（%s）" % (pname, _REGION_CN[leaf])
    return _FLAG_NAME_FALLBACK.get(path) or (nm if isinstance(nm, str) and nm.strip() else leaf)


def _sync_region_mirrors(layers):
    """把 us/cn 镜像对齐到顶层规范序列（2026-11-13 修，第五起数据事故）。

    ⚠ 事故：前端 `js/cycle_v3.js:renderConstraintRate()` 对同时带 us/cn 的指标
    优先渲染镜像对象（`if (ind.us || ind.cn)`），而各 `_fix_*` 热修只更新顶层
    `current`/`history`。结果顶层已是 2026-11-12 的真值，镜像却冻结在 2026-09-02，
    前端据镜像判「⚠️数据断更」——主人 13:35 截图里那一片断更就是它。
    实测 9 个指标受影响：收益率曲线(2s10s)、投资级信用利差、realized波动率、
    盈亏平衡通胀率(10Y)、远期实际利率(1Y5Y)、期限溢价(10Y)、实际利率(1Y存款-CPI)、
    中国PMI产成品库存、中国工业增加值。

    规则（只动「能确定是同一序列的镜像」，宁可漏不可错）：
      1. 镜像自身 history 非空——空 history 代表手工单值（如劳动生产率中国侧），绝不覆盖；
      2. 顶层 history 尾点日期晚于镜像尾点；
      3. 顶层点数 >= 镜像点数（防用短序列覆盖长序列）。
    满足即用顶层 history/current/last_updated/frequency/unit 覆盖镜像。
    """
    healed = []

    def _tail_date(h):
        for x in reversed(h or []):
            if isinstance(x, dict) and x.get("date"):
                return str(x["date"])
        return None

    def _scan(node, path):
        if not isinstance(node, dict):
            return
        top_h = node.get("history")
        if isinstance(top_h, list) and top_h:
            tdate = _tail_date(top_h)
            for rk in ("us", "cn"):
                r = node.get(rk)
                if not isinstance(r, dict):
                    continue
                rh = r.get("history")
                if not isinstance(rh, list) or not rh:
                    continue                      # 规则 1
                rdate = _tail_date(rh)
                if not tdate or (rdate and rdate >= tdate):
                    continue                      # 规则 2
                if len(top_h) < len(rh):
                    continue                      # 规则 3
                r["history"] = [dict(x) for x in top_h]
                r["current"] = node.get("current")
                r["last_updated"] = node.get("last_updated")
                if node.get("frequency"):
                    r["frequency"] = node["frequency"]
                if node.get("unit"):
                    r["unit"] = node["unit"]
                r.pop("data_quality", None)
                healed.append("%s/%s  %s→%s（%d→%d 点）"
                              % (path, rk, rdate, tdate, len(rh), len(top_h)))
        for k, v in node.items():
            if k == "history":
                continue
            if isinstance(v, dict):
                _scan(v, "%s/%s" % (path, k) if path else k)

    for lk, lv in (layers or {}).items():
        if isinstance(lv, dict):
            _scan(lv, lk)
    return healed


def annotate_data_quality(layers, built_at):
    """遍历层内全部指标节点，打 data_quality 标记，返回全站桩值扫描清单。

    只标注、不改值：改值必须走 UPSTREAM_REFRESH 真源回灌或人工热修。
    """
    flags = []

    def _scan(node, path):
        hist = node.get("history")
        if isinstance(hist, list) and hist and isinstance(hist[0], dict):
            tail = next((x for x in reversed(hist)
                         if isinstance(x, dict) and x.get("date") and x.get("value") is not None), None)
            if tail is None:
                return
            cur = node.get("current")
            lu = node.get("last_updated")
            freq = node.get("frequency") or "monthly"
            tail_key, lu_key = _date_key(tail["date"]), _date_key(lu)
            gap = _gap_months(lu_key, tail_key)
            tol = _STUB_TOL.get(freq, 2.2)

            # 缺 last_updated：前端渲染为「无日期」，读者无从判断新旧（准则3变种）
            if not lu:
                node["data_quality"] = {
                    "status": "unverified", "kind": "missing_date",
                    "tail_date": tail["date"], "tail_value": tail["value"],
                    "current": cur, "last_updated": None, "gap_months": None,
                    "timestamp_faked": False,
                    "note": "缺 last_updated 字段，前端显示「无日期」，读者无法判断数据新旧；需补发布日或标记口径。",
                }
                flags.append({
                    "path": path, "name": _flag_display_name(layers, node, path),
                    "current": cur, "unit": node.get("unit"),
                    "tail_date": tail["date"], "tail_value": tail["value"],
                    "last_updated": None, "frequency": freq, "gap_months": None,
                    "kind": "missing_date", "timestamp_faked": False,
                    "status": "unverified", "collectable": False,
                    "note": node["data_quality"]["note"],
                })
                return

            value_mis = (isinstance(cur, (int, float)) and isinstance(tail["value"], (int, float))
                         and abs(cur - tail["value"]) > 1e-9)
            date_mis = gap is not None and gap > tol
            ts_faked = bool(lu) and isinstance(lu, str) and lu[:10] >= built_at[:10]

            if not (value_mis or date_mis):
                # 已对齐：清掉上一轮遗留的 data_quality（否则重建后仍挂旧灰灯）
                node.pop("data_quality", None)
                return
            kind = "value_mismatch" if value_mis else "date_mismatch"
            reg = STUB_REGISTRY.get(path)
            status = reg[0] if reg else "unverified"
            note = reg[1] if reg else "自动扫描命中，尚未人工核实"
            dq = {
                "status": status,
                "kind": kind,
                "tail_date": tail["date"],
                "tail_value": tail["value"],
                "current": cur,
                "last_updated": lu,
                "gap_months": gap,
                "timestamp_faked": ts_faked,
                "note": note,
            }
            node["data_quality"] = dq
            flags.append({
                "path": path,
                "name": _flag_display_name(layers, node, path),
                "current": cur,
                "unit": node.get("unit"),
                "tail_date": tail["date"],
                "tail_value": tail["value"],
                "last_updated": lu,
                "frequency": freq,
                "gap_months": gap,
                "kind": kind,
                "timestamp_faked": ts_faked,
                "status": status,
                "collectable": status == "stub" and "无源" not in note,
                "note": note,
            })
            return
        for k, v in node.items():
            if isinstance(v, dict):
                _scan(v, f"{path}/{k}" if path else k)

    for layer_key, layer in (layers or {}).items():
        if not isinstance(layer, dict):
            continue
        _scan(layer, layer_key)

    return flags


# [CIO 2026-11-12 ①P0] 假值置空清单：不摘卡，但 current 置 None（前端 fmtNum 显示「--」）
# 触发条件 = annotate 判出 status=stub 且 kind=value_mismatch；真源回灌成功后自动不再命中。
NULL_OUT_ON_VALUE_MISMATCH = {
    "constraint_debt_cycle/us/indicators/fiscal_deficit_gdp":
        "current=6.5 与自身 history 尾点 -5.76906 符号相反，FRED FYFSGDA188S 2025=-5.7527，属编造值。"
        "CIO 令不摘卡、置空灰灯，待年度口径整段重建（真值回灌后本项自动失效）。",
}


def apply_null_out(layers, flags, built_at):
    """对仍处于 value_mismatch 的桩值把 current 置空。

    [CIO 2026-11-12 ①P0] 「假值一天不能留」：宁可显示「--」+ 灰灯，也不显示编造值。
    回灌成功后 current 为真值，annotate 不再判 value_mismatch，本函数自然不命中。
    """
    hit = 0
    for f in flags:
        if f.get("status") != "stub" or f.get("kind") != "value_mismatch":
            continue
        reason = NULL_OUT_ON_VALUE_MISMATCH.get(f["path"])
        if not reason:
            continue
        node = _dig(layers, f["path"].split("/"))
        if isinstance(node, dict):
            node["current_nulled"] = {
                "reason": reason,
                "nulled_at": built_at,
                "ruling": "CIO 2026-11-12 ①P0：不摘卡，置空灰灯",
            }
            node["current"] = None
            hit += 1
    return hit


def _fix_frequency_labels(layers):
    """frequency 标签修正（与 STUB_REGISTRY 配套，值不动）。"""
    fixed = 0
    for path, freq in FREQ_FIXES.items():
        node = _dig(layers, path.split("/"))
        if isinstance(node, dict) and node.get("frequency") != freq:
            node["frequency"] = freq
            fixed += 1
    return fixed


def build():
    if not V3_FILE.exists():
        print(f"✗ 缺少上游文件 {V3_FILE}", file=sys.stderr)
        sys.exit(1)

    v3 = load_json(V3_FILE)
    prev_v4 = load_json(V4_FILE) if V4_FILE.exists() else {}

    consensus = v3.get("cycle_consensus")
    if not isinstance(consensus, dict):
        print("✗ v3 cycle_consensus 结构异常，拒绝生成", file=sys.stderr)
        sys.exit(1)

    dimensions = consensus.get("dimension_scores", [])
    jug_idx = _dim_index(dimensions, DIM_JUGLAR)
    kit_idx = _dim_index(dimensions, DIM_KITCHIN)
    if jug_idx < 0 or kit_idx < 0:
        print(
            f"✗ dimension_scores 缺少 {DIM_JUGLAR}/{DIM_KITCHIN} 条目，拒绝生成",
            file=sys.stderr,
        )
        sys.exit(1)

    overall_score = consensus.get("overall_score")
    if not isinstance(overall_score, (int, float)):
        print("✗ cycle_consensus.overall_score 缺失或非数值，拒绝生成", file=sys.stderr)
        sys.exit(1)

    # ---- 1. synthesis 文本评分与 overall_score 对齐 ----
    v3, aligned, old_score = align_synthesis_score(v3, overall_score)
    if aligned:
        print(f"⚠ synthesis 文本评分 {old_score} → {overall_score}（以 overall_score 为准）")

    # ---- 2. 以 v3 为底座组装 v4 ----
    # 增强板块权威内容不在 v3；既从上一版 v4（或人工热修版）继承，也从
    # 上一次的*自身输出*继承，保证流水线幂等、热修内容不丢。
    out = dict(v3)
    for key in V4_PRESERVE_KEYS:
        if key in prev_v4:
            out[key] = prev_v4[key]

    # ---- 2b. cycle_layers 改名 v3→v4（权威内容来自 v3，v4 子结构补回） ----
    out["cycle_layers"] = build_cycle_layers(
        v3.get("cycle_layers", {}),
        prev_v4.get("cycle_layers", {}),
    )

    # ---- 2c. 数据修复：v3 静态数据质量问题 ----
    out["cycle_layers"], tfp_fixed = _fix_tfp_history(out["cycle_layers"])
    if tfp_fixed:
        print("⚠ TFP history 修复: US 指数→增速转换")
    out["cycle_layers"], pg_fixed = _fix_productivity_descriptions(out["cycle_layers"])
    if pg_fixed:
        print("⚠ productivity_growth 修复: 添加 us/cn per-region description")
    out["cycle_layers"], pgv_fixed = _fix_productivity_growth(
        out["cycle_layers"], load_json(FRED_RAW_JSON) if FRED_RAW_JSON.exists() else {})
    if pgv_fixed:
        _pg = out["cycle_layers"]["constraint_rate_regime"]["structural"]["indicators"]["productivity_growth"]
        print("⚠ productivity_growth 修复: 手编 4 点示意序列 → OPHNFB 季度同比真值，"
              "尾点 %s = %.2f%%（原写死 1.2%%）"
              % (_pg["us"]["history"][-1]["date"], _pg["us"]["current"]))
    out["cycle_layers"], no_fixed = _fix_new_orders_units(out["cycle_layers"])
    if no_fixed:
        print("⚠ new_orders 修复: 百万美元→十亿美元")
    out["cycle_layers"], cs_ok = _check_credit_spread_units(out["cycle_layers"])
    if not cs_ok:
        print("⚠ credit_spread_ig 值域异常：已标 unit_check=suspect（不改数，见 D-051）")
    out["cycle_layers"], cpi_fixed = _fix_core_cpi_index(out["cycle_layers"])
    if cpi_fixed:
        print("⚠ core_cpi 修复: CPI指数→YoY增速")

    # ---- 2e. 层内月频指标从上游现值回灌（CIO P1-1 复验打回，2026-11-11） ----
    for _c in refresh_indicators_from_upstream(out["cycle_layers"]):
        print(f"  [回灌] {_c}")

    # ---- 2d. C1 债务约束 current_values 以 v3 L0 主源刷新（#14 CIO 裁决） ----
    # 旧行为：constraint_degradation 由 V4_PRESERVE_KEYS 从上一版 v4 原样继承，
    # 其 current_values.interest_to_revenue 是 2021 年陈旧快照 22，与 v3
    # indicators.interest_to_revenue.current(33.55) 矛盾。现每次生成都从 v3 主源重算。
    c1_fixed = sync_c1_current_values(out, v3)

    # ---- 3. cycle_consensus：新 schema + 旧契约兼容分键 ----
    us = build_region_contract("us", dimensions, jug_idx, kit_idx, prev_v4)
    cn = build_region_contract("cn", dimensions, jug_idx, kit_idx, prev_v4)
    out_consensus = dict(consensus)
    out_consensus["united_states"] = us
    out_consensus["china"] = cn
    out_consensus["formula"] = FORMULA_TEXT
    out["cycle_consensus"] = out_consensus

    # ---- 3b. 共识度单一真值(P0-3 #9) ----
    # 契约：全球周期共识度唯一主源 = cycle_consensus.overall_score；
    # cross_analysis.consensus.score 仅作别名，禁止两套口径并存(62 vs 68)。
    ca = out.get("cross_analysis")
    if isinstance(ca, dict) and isinstance(ca.get("consensus"), dict):
        alias = ca["consensus"]
        if alias.get("score") != overall_score:
            print(f"⚠ cross_analysis.consensus.score {alias.get('score')} → {overall_score}（别名对齐主源）")
        alias["score"] = overall_score
        alias["alias_of"] = "cycle_consensus.overall_score"

    # ---- 4. asset_ranking 重算（不再保留旧版） ----
    if "transmission_table" in out:
        out["asset_ranking"] = recompute_asset_ranking(out, us, cn)
    else:
        print("⚠ 无 transmission_table，本次不输出 asset_ranking")

    # ---- 5. _meta 标记生成方式 ----
    meta = dict(out.get("_meta", {}))
    meta["v4_builder"] = "scripts/build_cycle_position_v4.py"
    meta["v4_built_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
    # P0-1（2026-11-01 CIO）：新鲜度按各层 last_updated 重算（min 口径），
    # 废除上游 +5 封顶 100 的假新鲜度；补「数据截止日」与「评估逾期」标记，
    # 前端按此双时间戳（assessment_date / data_cutoff_date）展示并显著标注逾期。
    _score, _cutoff, _detail = compute_freshness(out.get("cycle_layers", {}))
    meta["data_freshness_score"] = _score
    meta["data_cutoff_date"] = _cutoff
    meta["freshness_detail"] = _detail
    meta["assessment_overdue"] = is_assessment_overdue(meta.get("next_assessment_date"))
    out["_meta"] = meta

    # ---- 5b. high_rate_tracker history 映射（constraint_rate_regime → 交叉分析） ----
    if _fix_high_rate_tracker_history(out):
        print("⚠ high_rate_tracker 修复: 已从 constraint_rate_regime 映射 history")

    # ---- 5c. 桩值检测与标记（CIO 2026-11-12 准则3红线·④全站桩值扫描） ----
    # [CIO 2026-11-12 ③P2] key_ratio 人工汇编·年频：补 last_updated 并注明口径，不冒充日更
    _kr = _dig(out["cycle_layers"], ["narrative_perez", "key_ratio"])
    if isinstance(_kr, dict):
        _kr["last_updated"] = "2026"
        _kr["frequency"] = "annual"
        _kr["caliber"] = "人工汇编·年频（全球 VC/PE 年度融资额 ÷ 全球制造业/基建年度资本形成额）；非自动采集，更新随年报发布"
        _kr["data_quality"] = {
            "status": "unverified", "kind": "manual_compiled",
            "tail_date": "2026", "tail_value": _kr.get("current"),
            "last_updated": "2026", "gap_months": None, "timestamp_faked": False,
            "note": "人工汇编年度值，无自动数据源；last_updated 标年度而非具体日，避免冒充日更。",
        }
    _nfix = _fix_frequency_labels(out["cycle_layers"])
    if _nfix:
        print(f"⚠ frequency 标签修正 {_nfix} 项")
    _lu_today = str((out.get("_meta") or {}).get("update_time") or "")[:10]
    _lu_fixed = _fix_last_updated_to_tail(out["cycle_layers"], _lu_today or None)
    if _lu_fixed:
        print(f"⚠ last_updated 对齐序列尾点（全频率无豁免，CIO 裁决）：{len(_lu_fixed)} 处")
        for _x in _lu_fixed[:12]:
            print("    " + _x)

    # [2026-11-13] high_rate_tracker 9 个指标用自己的 history 尾点，不继承父级旧日期
    _hrt_fixed = fix_high_rate_tracker_dates(out)
    if _hrt_fixed:
        print(f"⚠ high_rate_tracker 日期按自身序列尾点回填：{len(_hrt_fixed)} 项")
        for _x in _hrt_fixed:
            print("    " + _x)

    # [2026-11-13] 子节点继承父级 last_updated（父级已对齐尾点后执行，避免继承旧日期）
    _lu_inh = fix_inherit_last_updated(out["cycle_layers"])
    if _lu_inh:
        print(f"⚠ last_updated 继承父级补全：{len(_lu_inh)} 处")
        for _x in _lu_inh[:8]:
            print("    " + _x)
    # [2026-11-13] us/cn 镜像对齐顶层（前端优先渲染镜像，不对齐就显示 09-02 旧值）
    _mirror = _sync_region_mirrors(out["cycle_layers"])
    if _mirror:
        print(f"⚠ us/cn 镜像落后顶层，已对齐：{len(_mirror)} 项")
        for _x in _mirror:
            print("    " + _x)

    # [2026-11-13] high_rate_tracker 里「30Y 盈亏平衡通胀」实为月频序列（FRED T30YIE，
    # 2015-01 起逐月），却标成 daily → 43 天被判「⚠️数据断更」，属口径标错而非断供。
    # 顶层 breakeven_inflation 已在 FREQ_FIXES 里改 monthly，这里补齐 hrt 副本。
    _hrt_ind = (out.get("cross_analysis", {}) or {}).get("high_rate_tracker", {}) or {}
    _freq_fixed = 0
    for _ind in (_hrt_ind.get("indicators") or []):
        if not isinstance(_ind, dict):
            continue
        if "盈亏平衡" in str(_ind.get("name") or "") and _ind.get("frequency") == "daily":
            _ind["frequency"] = "monthly"
            _freq_fixed += 1
    if _freq_fixed:
        print(f"⚠ high_rate_tracker frequency 修正：{_freq_fixed} 项（盈亏平衡通胀月频标成日频）")

    # [D-051 2026-12-03] G22 阈值-序列同源：current_value 对齐自身序列尾点 / 真源重建口径
    _hrt_sync = sync_high_rate_tracker_values(out)
    if _hrt_sync:
        print(f"⚠ high_rate_tracker 值与序列对齐：{len(_hrt_sync)} 项")
        for _x in _hrt_sync:
            print("    " + _x)
    # [D-051 2026-12-03] G23 status/is_breached 单源派生 + 计数重算
    _hrt_flags = derive_high_rate_flags(out)
    if _hrt_flags:
        print(f"⚠ high_rate_tracker 状态单源派生修正：{len(_hrt_flags)} 项")
        for _x in _hrt_flags:
            print("    " + _x)

    _flags = annotate_data_quality(out["cycle_layers"], meta["v4_built_at"])
    # [2026-11-13] 补扫 hist 为空的单值节点（原入口条件 `hist` 非空，14 个节点漏检）
    _nh_flags = annotate_no_history(out["cycle_layers"], meta["v4_built_at"])
    if _nh_flags:
        _nh_by = {}
        for _f in _nh_flags:
            _nh_by[_f["status"]] = _nh_by.get(_f["status"], 0) + 1
        print(f"⚠ 无 history 单值节点 {len(_nh_flags)} 个（" +
              ", ".join(f"{k}={v}" for k, v in sorted(_nh_by.items())) + "）")
    _flags = _flags + _nh_flags
    _nulled = apply_null_out(out["cycle_layers"], _flags, meta["v4_built_at"])
    if _nulled:
        print(f"⚪ 假值置空 {_nulled} 项（current -> null，前端显示「--」）")
    _by_status = {}
    for _f in _flags:
        _by_status[_f["status"]] = _by_status.get(_f["status"], 0) + 1
    save_json(STUB_FLAGS_FILE, {
        "generated_at": meta["v4_built_at"],
        "builder": "scripts/build_cycle_position_v4.py:annotate_data_quality",
        "caliber": "history 尾点日期/值与 last_updated/current 脱节的层内指标全量清单；status: stub=真桩值(前端灰灯) / lag_normal=正常滞后 / meta_error=元数据标错 / unverified=待定级",
        "summary": {
            "flagged": len(_flags),
            "by_status": _by_status,
            "stub_count": _by_status.get("stub", 0),
            "no_history_count": len(_nh_flags),
        },
        "flags": sorted(_flags, key=lambda x: (x["status"] != "stub", -(x["gap_months"] or 0))),
    })
    print(f"⚠ 桩值扫描：{len(_flags)} 项脱节（" +
          ", ".join(f"{k}={v}" for k, v in sorted(_by_status.items())) + "）→ data/v4_stub_flags.json")


    _src_filled = _backfill_sources(out)
    if _src_filled:
        print(f"⚠ source 补遗：{len(_src_filled)} 个叶子指标补上来源说明")
    _slope_bad = _assert_no_slope_across_gap(out["cycle_layers"])
    if _slope_bad:
        print("❌ 断档指标出现斜率字段（CIO 2026-11-12 裁决禁止）：" + ", ".join(_slope_bad))
        return 1

    _ledger_done = _apply_point_ledger(out)
    if _ledger_done:
        print(f"⚠ 点位台账重放：{len(_ledger_done)} 处（data/rejected_points.json）")
        for _x in _ledger_done:
            print(f"    - {_x}")

    _pct_log = _attach_percentile_snapshot(out)
    if _pct_log:
        print(f"⚠ 分位快照：{_pct_log}")

    save_json(V4_FILE, out)

    # 从磁盘重读 v3：build 内部的 v3 与 out 共享嵌套对象，比对会永远「无差异」
    _v3_disk = load_json(V3_FILE)
    _v3_log = sync_high_rate_tracker_to_v3(out, _v3_disk)
    _fb_log = sync_fallback_cycle_position(out)
    if _fb_log:
        print(f"⚠ 兜底副本同步：{_fb_log}")
    if _v3_log:
        print(f"⚠ high_rate_tracker 回写 v3：{len(_v3_log)} 处")
        for _x in _v3_log:
            print(f"    - {_x}")

    print("✅ data/cycle_position_v4.json 生成完成")
    print(
        f"  US: P1={us['p1_score']} P2={us['p2_score']} P3={us['p3_score']} "
        f"raw={us['raw_score']} consensus={us['consensus_score']} signal={us['signal']}"
    )
    print(
        f"  CN: P1={cn['p1_score']} P2={cn['p2_score']} P3={cn['p3_score']} "
        f"raw={cn['raw_score']} consensus={cn['consensus_score']} signal={cn['signal']}"
    )
    if "asset_ranking" in out:
        rk = out["asset_ranking"]["ranking"]
        print("  ranking: " + " > ".join(f"{r['rank']}.{r['asset']}({r['signal']})" for r in rk))


if __name__ == "__main__":
    build()
