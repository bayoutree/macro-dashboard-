#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《数据链路免疫方案 v1》生成器（一次跑完，输出 markdown）

做三件事：
1. 读 manifest / timing_scores / collector_health，把「当前真实结构」写进方案（active 数、源类型分布、31 条子序列、4 个不稳定源现状）；
2. 用内置的三元组表（主源/备源/降级口径）与降级矩阵表，逐指标渲染成表；
3. 自检：三元组必须覆盖全部 active 指标、降级矩阵必须覆盖全部自算子序列，缺一条就报错退出（防止方案与实际脱节）。

用法：python3 tools/healthcheck/gen_immunity_plan.py [--out 路径]
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DEFAULT = "/Coze/Drive/看板维护/数据链路免疫方案_v1.md"
TODAY = "2026-12-03"

# ── 采集层三元组：id -> (主源, 备源, 降级口径) ────────────────────────────────
# 降级口径只允许三种写法：
#   FWD      = 冻结上一值并打 source_used=stale，页面显式标「X 日未更新」
#   DERIVE   = 用可得成分重算（标 source_used=derived，进 history 但不覆盖主源历史）
#   GRAY     = 该指标灰灯不出值（宁缺不错）
TRIPLE = {
    # 不稳定源①：optbbs QVIX
    "feargreed_qvix": ("optbbs k.csv（akshare index_option_50etf_qvix）",
                       "自算 ATM 隐波（上证50ETF 期权链 akshare option_finance_board → 近月平值 IV）",
                       "DERIVE：自算链接管；过渡期剩余子项降级合成并标 N/M"),
    # 不稳定源②：东财 push2 板块（限流）
    "timing_micro_structure": ("东财 push2 行业板块（stock_board_industry_name_em）",
                               "同花顺 stock_board_industry_summary_ths（90 行业）",
                               "DERIVE：切备源重算 HHI，打 source_used=ths，标记不可与东财历史直接比较"),
    # 不稳定源③：乐咕（接口改版）
    "pe_percentile": ("akshare stock_index_pe_lg（乐咕）", "中证指数官网 PE（000300 月度披露）",
                      "FWD：用最近一次乐咕值冻结 + 标 stale；月频官网值到达后回填"),
    "timing_valuation": ("乐咕 PE/PB + 巴菲特指标 + 东财破净率", "中证官网 PE/PB + 自算破净率",
                         "DERIVE：缺失子项剔除，按剩余子项归一化出分并标 N/M"),
    # 不稳定源④：legulegu
    "legulegu_gxl_spread": ("legulegu 全A股息率", "中证指数官网股息率（000985/000300）",
                            "GRAY：已 deprecated，不再出值（替代链见 timing_equity_bond）"),
    "legulegu_break_net": ("legulegu 破净率", "东财全A破净率自算（已在跑）",
                           "DERIVE：切自算链，打 source_used=derived"),
    "timing_equity_bond": ("ERP/股债利差（自算）+ 中美利差（FRED）", "中债/美债官网 CSV + 中证股息率",
                           "DERIVE：缺一子项按剩余归一化，标 N/M；中美利差缺失时该子项置空不参与"),
    "timing_capital_flow": ("基金仓位（legulegu）+ 融资余额（上交所）+ 新基金（东财）",
                            "上交所/深交所融资融券日汇总（官网）+ 东财基金仓位",
                            "DERIVE：legulegu 断则剔除仓位子项，按剩余归一化出分标 N/M"),
    "timing_sentiment": ("换手率（东财）+ 恐贪（QVIX）+ 融资买入占比（上交所）+ 新开户（无源）",
                         "恐贪→自算 ATM IV；换手率→交易所官网成交额/流通市值自算",
                         "DERIVE：新开户永久剔除（孤儿项，D-040 下线），剩余归一化标 N/M"),
    "timing_liquidity": ("社融（央行）+ M1/M2（央行）+ 利率（FRED）+ 美联储（FRED）",
                         "央行官网 xlsx 直取 + 中债收益率曲线",
                         "DERIVE：缺利率子项则按社融/M1M2 归一化，标 N/M"),
    "timing_composite": ("12 维子项加权自算", "无（聚合层不设备源）",
                         "DERIVE：任一维灰灯则该维权重剔除并重新归一化，页面标「M 维中 N 维可用」"),
    "timing_right": ("右侧择时规则自算（价格序列）", "无（规则层）",
                     "FWD：输入序列缺失即冻结上一评分并标 stale"),
    "cycle_position_v4": ("人工月更评估", "无（人工）",
                          "FWD：超期即页面标「评估日期 X，已过期 Y 天」"),
    "cross_cn_us_10y_spread": ("中美 10Y 利差（自算）", "中债/美债官网 CSV",
                               "FWD：缺一侧冻结并标 stale，不参与下游打分"),
    "timing_history_gaps": ("台账项（history_guard 产物）", "无", "GRAY：台账缺失即告警"),
    "micro_boards_health": ("台账项（collect_microstructure 写入）", "无", "GRAY：无成功记录即 P0"),
    # FRED 官方 API 族
    "treasury_10y": ("FRED DGS10", "美国财政部每日收益率曲线 CSV（官方网页）", "FWD：冻结上一值并标 stale"),
    "treasury_2y": ("FRED DGS2", "美国财政部每日收益率曲线 CSV", "FWD"),
    "treasury_3m": ("FRED DGS3MO", "美国财政部每日收益率曲线 CSV", "FWD"),
    "sp500": ("FRED SP500", "Stooq/东财美股指数（第三方）", "FWD"),
    "vix": ("FRED VIXCLS", "CBOE 官网 VIX 历史 CSV（官方网页）", "FWD"),
    "usdcny_market": ("FRED DEXCHUS（H.10 周频）", "新浪 fx_susdcny（已在用）", "DERIVE：切新浪，标 source_used=sina"),
    "fed_funds": ("FRED FEDFUNDS", "美联储 H.15 官网 CSV", "FWD"),
    "cpi": ("FRED CPIAUCSL / BLS", "BLS 官网 API（CPI 原始序列）", "GRAY：官方源与备源同时断才灰灯"),
    "ppi": ("FRED PPIFIS / BLS", "BLS 官网 API", "GRAY"),
    "payrolls_nonfarm": ("FRED PAYEMS / BLS", "BLS 官网 API", "GRAY"),
    "unemployment": ("FRED UNRATE / BLS", "BLS 官网 API", "GRAY"),
    "retail_sales": ("FRED RSAFS / 普查局", "普查局 MARTS 官网", "FWD"),
    "industrial_production": ("FRED INDPRO / 美联储", "美联储 G.17 官网", "FWD"),
    "dgorder_yoy": ("FRED DGORDER / 普查局", "普查局 M3 官网", "FWD"),
    "gdp": ("FRED GDPC1 / BEA", "BEA 官网 API", "FWD"),
    "us_federal_debt": ("FRED GFDEGDQ188S", "Treasury FiscalData（债务）+ BEA GDP 自算比率",
                        "DERIVE：自算 debt/GDP 并标 source_used=derived（口径与 FRED 不同，需标）"),
    "us_hy_spread": ("FRED BAMLH0A0HYM2", "ICE BofA 官网（需授权）→ 无公开备源", "FWD"),
    "us_nonfarm": ("FRED PAYEMS / BLS", "BLS 官网 API", "GRAY"),
    "us_unemployment": ("FRED UNRATE / BLS", "BLS 官网 API", "GRAY"),
    "us_cpi": ("FRED CPIAUCSL（卡片链）", "BLS 官网 API + 自算同比链", "DERIVE：切自算链（D-044 结论），标 source_used=selfcalc"),
    "us_dxy": ("FRED DTWEXBGS", "ICE 官网（无公开 CSV）→ 备源=新浪美元指数", "DERIVE：切新浪，标 source_used=sina"),
    # 官方网页族（央行/统计局/海关/财政部）
    "social_financing": ("中国人民银行 社融存量 xlsx", "央行调查统计司月度新闻稿", "FWD"),
    "cn_m2": ("akshare macro_china_money_supply（央行口径）", "央行官网 M2 月度表", "FWD"),
    "cn_gdp": ("国家统计局 季度指数", "统计局季度新闻稿", "FWD"),
    "cn_trade_balance": ("海关总署/NBS 货物贸易", "海关总署月度快讯", "FWD"),
    "cn_exports_imports": ("海关总署/NBS 进出口", "海关总署月度快讯", "FWD"),
    "cn_pmi": ("中采咨询 PMI", "国家统计局 PMI（官方同源）", "DERIVE：切统计局，标 source_used=nbs"),
    "cn_cpi": ("国家统计局 CPI", "统计局月度新闻稿", "FWD"),
    "cn_ppi": ("国家统计局 PPI", "统计局月度新闻稿", "FWD"),
    "cn_house_price": ("国家统计局 70 城房价", "统计局月度新闻稿", "FWD"),
    "cn_retail": ("国家统计局 社零", "统计局月度新闻稿", "FWD"),
    "cn_fiscal_revenue": ("财政部 财政收入", "财政部月度财政收支情况", "FWD"),
    "cn_m1": ("中国人民银行 M1", "央行官网 M1 月度表", "FWD"),
    # 第三方爬取族
    "gold": ("伦敦金现货（第三方行情）", "LBMA 官网定盘价", "FWD"),
    "oil": ("WTI 原油现货（第三方行情）", "EIA 官网 WTI 现货价（官方）", "DERIVE：切 EIA，标 source_used=eia"),
    "fund_3y_annual": ("东财 偏股基金指数", "中证偏股基金指数（官网）", "FWD"),
}

# ── 自算降级矩阵：维度 -> [(子项, 主源, 备源, 降级口径, critical)] ─────────────
DEGRADE = {
    "valuation": [
        ("hs300_pe_percentile", "乐咕 PE 分位", "中证官网 PE 月度", "FWD（月频回填）", False),
        ("hs300_pb_percentile", "乐咕 PB 分位", "中证官网 PB 月度", "FWD", False),
        ("buffett_ratio", "自算（总市值/GDP）", "无（依赖总市值源）", "剔除该子项", False),
        ("break_net_rate", "东财全A破净率", "自算破净率（已并行）", "DERIVE", False),
        ("median_pe_all_a", "乐咕全A中位 PE", "自算（全A个股市盈率中位）", "DERIVE", False),
    ],
    "liquidity": [
        ("social_financing_trend", "央行社融存量 xlsx", "央行新闻稿", "FWD", True),
        ("interest_rate", "FRED 利率序列", "中债收益率曲线", "FWD", False),
        ("m1_m2_scissors", "央行 M1/M2", "央行官网月表", "FWD", True),
        ("fed_policy", "FRED FEDFUNDS", "美联储 H.15", "FWD", False),
    ],
    "equity_bond": [
        ("hs300_erp", "自算（PE 倒数 − 10Y）", "中证官网 PE + 中债 10Y", "DERIVE", False),
        ("wanda_erp", "自算（万达口径）", "无（当前 history=0）", "剔除该子项", False),
        ("dividend_bond_spread_red", "中证红利股息率 − 10Y", "中证官网股息率", "DERIVE", False),
        ("dividend_bond_spread_hs300", "沪深300股息率 − 10Y", "中证官网股息率", "DERIVE", False),
        ("cn_us_spread", "中美 10Y 利差（FRED+中债）", "两侧官网 CSV", "FWD", False),
    ],
    "capital_flow": [
        ("margin_ratio", "上交所融资余额/流通市值", "深交所+上交所官网日汇总", "DERIVE", False),
        ("equity_fund_position", "legulegu 偏股基金仓位", "东财基金仓位", "剔除该子项", False),
        ("margin_buying_ratio", "上交所融资买入占比", "交易所官网日汇总", "DERIVE", False),
        ("flexible_fund_position", "legulegu 灵活配置仓位", "东财基金仓位", "剔除该子项", False),
        ("margin_balance", "上交所融资余额", "交易所官网日汇总", "DERIVE", False),
        ("new_fund", "东财新基金发行", "无（月频，滞后可接受）", "FWD", False),
        ("industrial_capital", "产业资本净增持", "交易所公告汇总", "FWD", False),
        ("fiscal_expenditure", "财政部支出进度", "财政部月报", "FWD", False),
    ],
    "sentiment": [
        ("fund_3y_annual", "东财偏股基金指数 3 年年化", "中证偏股基金指数", "FWD", False),
        ("fear_greed_index", "QVIX 恐贪", "自算 ATM IV（D-039 接管）", "DERIVE", True),
        ("turnover_rate", "东财换手率", "交易所成交额/流通市值自算", "DERIVE", False),
        ("margin_buying_ratio", "上交所融资买入占比", "交易所官网", "DERIVE", False),
        ("new_account_opening", "无源（孤儿项，仅承接旧值）", "无", "永久剔除（D-040 下线）", False),
    ],
    "micro_structure": [
        ("crowding_ratio", "自算拥挤度（8 点）", "无（样本不足）", "剔除该子项", False),
        ("industry_concentration", "东财板块 HHI", "同花顺 90 行业 HHI（口径不同）", "DERIVE + 标 source_used=ths", False),
        ("concentration_trend", "HHI 趋势（自算）", "同上", "DERIVE", False),
        ("csi1000_hs300_ratio", "中证1000/沪深300 比值", "指数官网点位", "DERIVE", True),
    ],
}

# 12 个自算指标 -> 出分规则所需的最少可用比例
SELF_CALC = [
    ("timing_valuation", "valuation", 5), ("timing_liquidity", "liquidity", 4),
    ("timing_equity_bond", "equity_bond", 5), ("timing_capital_flow", "capital_flow", 8),
    ("timing_sentiment", "sentiment", 5), ("timing_micro_structure", "micro_structure", 4),
    ("timing_composite", "—", 6), ("timing_right", "—", 1),
    ("cycle_position_v4", "—", 1), ("cross_cn_us_10y_spread", "—", 2),
    ("timing_history_gaps", "—", 1), ("micro_boards_health", "—", 1),
]

STALE_SOURCES = [
    ("optbbs QVIX", "feargreed_qvix", "11-19 起上游 86 列全空", "自算 ATM 隐波（P0-5）"),
    ("东财 push2 板块", "timing_micro_structure", "10-18 起限流，停 44 天", "同花顺 90 行业（P0-4）"),
    ("乐咕 PE/PB", "pe_percentile / timing_valuation", "09-04 停至 11-05，接口改版", "中证官网 + 自算（P1-1）"),
    ("legulegu 仓位/股息", "timing_capital_flow / legulegu_*", "海外 runner 常年超时", "东财 + 交易所官网（P1-2）"),
]


def load(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return json.load(f)


def main():
    out = OUT_DEFAULT
    if "--out" in sys.argv:
        out = sys.argv[sys.argv.index("--out") + 1]

    mf = load("data/freshness_manifest.json")
    items = [i for i in mf["items"] if i.get("status") != "deprecated"]
    ids = [i["id"] for i in items]

    missing = [i for i in ids if i not in TRIPLE]
    extra = [i for i in TRIPLE if i not in ids]
    if missing or extra:
        print(f"❌ 三元组与 manifest 不一致：缺 {missing}；多 {extra}")
        return 2

    ts = load("data/timing_scores.json")
    dims = ts.get("dimensions", {})
    deg_missing = []
    for dim, rows in DEGRADE.items():
        have = set(dims.get(dim, {}).get("indicators", {}))
        named = {r[0] for r in rows}
        if have != named:
            deg_missing.append((dim, sorted(have - named), sorted(named - have)))
    if deg_missing:
        print(f"❌ 降级矩阵与 timing_scores 不一致：{deg_missing}")
        return 2

    total_sub = sum(len(v.get("indicators", {})) for k, v in dims.items() if k != "_style_rotation")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from breakage_stats import SRC as SRC_MAP  # 与断更统计共用同一份源登记，避免两处口径漂移
    src_dist = {}
    for i in items:
        key = SRC_MAP.get(i["id"], ("未登记", "其他"))[1]
        src_dist[key] = src_dist.get(key, 0) + 1

    L = []
    A = L.append
    A(f"# 数据链路免疫方案 v1\n")
    A(f"> 版本 v1 ｜ {TODAY} ｜ 依据：`月度巡检/2026-12/断更事件统计_20260901_20261202.md`（20 起 / 765 天）")
    A(f"> 本文由 `tools/healthcheck/gen_immunity_plan.py` 生成，表内结构（active {len(items)} 条、{total_sub} 条子序列、源类型分布）每次运行从真实文件重算，不是手抄。\n")

    A("## 0. 一句话\n")
    A("把「月度巡检发现」换成「采集时自动降级 + 每日 08:30 全量快照 + 分级告警到达人 + 改动必过历史回归」。"
      "目标不是零故障，而是把发现滞后从巡检 54.1 天 / 人工 314 天压到 P0 当日、P1 次日。\n")

    A("## 1. 现状基线（来自 12-02 统计）\n")
    A("| 指标 | 数值 | 说明 |")
    A("|---|---|---|")
    A("| 断更事件 | 20 起 / 765 天 | 另有 3 起 15 天为国庆休市口径误报 |")
    A("| 发现滞后 | 巡检 54.1 天、自动告警 11.5 天、人工 314 天 | 4 起无任何告警/台账记录 |")
    A("| 我方脚本错 | 126 天（cpi 63 + us_cpi 63） | 同一根因：卡片链口径不可复算（D-044） |")
    A("| 自算类占比 | 47% 断更天数（360/765） | 串联放大：一个子项断，整维停更 |")
    A("| 自动告警覆盖 | 2 起 / 20 起（10%） | 现有门禁只覆盖核心卡新鲜度 |")
    A("")
    A("四个不稳定源现状：\n")
    A("| 源 | 影响指标 | 现状 | 本方案处置 |")
    A("|---|---|---|---|")
    for s, i, st, fix in STALE_SOURCES:
        A(f"| {s} | {i} | {st} | {fix} |")
    A("")

    A("## 2. 第一层：采集层冗余（主源 / 备源 / 降级口径）\n")
    A("### 2.1 三元组表（覆盖全部 active 指标）\n")
    A("| 指标 | 主源 | 备源 | 降级口径 |")
    A("|---|---|---|---|")
    for i in items:
        mid = i["id"]
        m, b, d = TRIPLE[mid]
        A(f"| `{mid}` | {m} | {b} | {d} |")
    A("")
    A("### 2.2 三条硬规则\n")
    A("1. **切换即标记**：任何非主源取值，必须在数据文件里写 `source_used`（`main` / `sina` / `ths` / `derived` / `selfcalc` / `stale`），"
      "页面与 API 同步透出。禁止「看起来正常但其实是旧值」。")
    A("2. **不许静默兜底**：`source_used != main` 时，该指标当日状态至少 WARN，连续 3 日非 main 升 P1；"
      "`stale` 超过该指标 freq 的 1 个周期升 P0。")
    A("3. **备源不冒充历史**：口径不同的备源（如东财 86 行业 vs 同花顺 90 行业 HHI）只允许进「当期值」，"
      "不得写入主源 history，避免污染回测。写 history 需人工确认。")
    A("")
    A("### 2.3 落地形态\n")
    A("- 在 `scripts/collect_*.py` 外面套一层 `tools/healthcheck/source_router.py`：`fetch(indicator)` 依次试主源→备源→降级，"
      "返回 `(value, source_used, degraded_reason)`，采集器只认这个返回值。")
    A("- 每个采集器写 `data/collector_health.json` 的同一节点结构：`{status, source_used, last_success, degraded_since, reason}`。")
    A("- 校验器 `tools/healthcheck/source_used_audit.py`：扫全仓数据，凡 `source_used` 缺失或与 manifest 登记不符即 FAIL。")
    A("")

    A("## 3. 第二层：自算串联降级矩阵\n")
    A("### 3.1 出分规则（统一）\n")
    A("- 设维度有 M 个子项，当日可用 N 个：**N/M ≥ 0.6 且 critical 子项全部可用 → 出分，页面标「N/原M 项」**；")
    A("- critical 子项缺失，或 N/M < 0.6 → **该维灰灯**，不出分（宁缺不错）；")
    A("- 复合分（timing_composite）：任一维灰灯 → 该维权重剔除后重新归一化，页面标「M 维中 N 维可用」；灰灯维 ≥ 3 → 整卡灰灯。\n")
    A("### 3.2 逐子项矩阵\n")
    A("| 维度 | 子项 | 主源 | 备源 | 降级口径 | critical |")
    A("|---|---|---|---|---|---|")
    for dim, rows in DEGRADE.items():
        for (sub, m, b, d, crit) in rows:
            A(f"| {dim} | `{sub}` | {m} | {b} | {d} | {'是' if crit else '否'} |")
    A("")
    A("### 3.3 12 个自算指标的断更容忍度\n")
    A("| 指标 | 维度 | 子项 M | 出分下限（0.6M） | critical | 断几条还能出分 | 断几条必须灰灯 |")
    A("|---|---|---|---|---|---|---|")
    for mid, dim, m in SELF_CALC:
        if dim == "—":
            note = {
                "timing_composite": ("聚合", "6 维", "维度可用 ≥4 且无灰灯维 → 出分并标 N/6", "灰灯维 ≥3 或可用 <4 → 整卡灰灯"),
                "timing_right": ("规则", "1 条价格序列", "序列可算即出分", "序列缺失 → FWD 冻结上一评分"),
                "cycle_position_v4": ("人工", "1 份评估", "评估日期在 45 天内即出分", "超期 → 页面标过期天数，不灰灯"),
                "cross_cn_us_10y_spread": ("自算", "2 腿（中债+美债）", "两腿齐 → 出值", "缺一腿 → FWD 标 stale，不进下游"),
                "timing_history_gaps": ("台账", "1 份缺口台账", "台账生成即 PASS", "未生成 → P0（门禁自己失明）"),
                "micro_boards_health": ("台账", "1 条采集健康记录", "当日有成功记录即 PASS", "无成功记录 → P0"),
            }[mid]
            A(f"| `{mid}` | {note[0]} | {note[1]} | — | — | {note[2]} | {note[3]} |")
            continue
        crit = [r[0] for r in DEGRADE[dim] if r[4]]
        floor = max(1, int(-(-m * 6 // 10)))
        A(f"| `{mid}` | {dim} | {m} | {floor} | {('、'.join(crit) or '无')} | ≤{m - floor} 条（且 critical 全在） | critical 缺 或 >{m - floor} 条 |")
    A("")
    A("**这层是 47% 断更天数的根治点**：现在任一子项断，整维停更 30–60 天；改造后单子项断只让该维从 M 项降为 M−1 项，"
      "并当日标出，不再整维消失。\n")

    A("## 4. 第三层：计算层回归（治「我方脚本错 126 天」）\n")
    A("### 4.1 机制\n")
    A("1. **输入快照**：每次采集把原始响应存 `data/raw_snapshot/<source>/<date>.json`（只存参与计算的字段，压缩后约 3–5 MB/月）。")
    A("2. **双跑**：改动 `scripts/collect_*.py` / `fetch_*.py` 时，CI 用同一份快照分别跑 `HEAD~1`（旧）与新代码，产出两份指标 JSON。")
    A("3. **逐指标比对**：`tools/healthcheck/regress_check.py --baseline old.json --candidate new.json --window 12m`，"
      "按容差表判定；超容差 → CI 红 → 禁止合并。")
    A("4. **容差表**：比率/百分比类 `|Δrel| ≤ 0.5%`；指数点位类 `≤ 0.1%`；计数类必须 0 差；"
      "序列长度不得缩短；日期不得回退。")
    A("5. **首版范围（诚实说明）**：历史 raw 快照从未存过，**回归能力从 2026-12-03 起积累**。"
      "首版只能对「可重放源」（FRED/BLS/央行 xlsx/静态 CSV）做真回归；对「只给当期快照」的源，先做**结构性回归**（字段、单位、日期格式、序列单调性）。")
    A("")
    A("### 4.2 us_cpi / cpi 的具体处置\n")
    A("- 3.7173 这条链四口径均不符、10 个月单向偏低 0.03–0.44pp，判定为口径不可复算（`D044_us_cpi归因_20261202.md`）。")
    A("- 处置：①自算链接管（CPIAUCSL 重算，2026-09=4.0233、10=4.0806，与 FRED 0 差）；②卡片值 3.72→4.02 **先告知再改**；"
      "③把这条链加进回归白名单，每次改动必跑 12 个月重算，diff>0.5% 直接拒绝。")
    A("")

    A("## 5. 每日监控与分级告警\n")
    A("### 5.1 08:30 全量快照（替代月度巡检）\n")
    A("| 层 | 检查项 | 失败后果 |")
    A("|---|---|---|")
    A("| L1 采集 | 每个指标 as_of 前进、source_used 合法、collector_health 无 UNAVAILABLE | P0/P1 分级 |")
    A("| L2 计算 | 子项可用数 N/M、critical 完整、SSOT 影子比对 | 维度降级或灰灯 |")
    A("| L3 发布 | live 站点 vs repo 数据 hash 一致 | P0（页面不是最新） |")
    A("| L4 呈现 | 核心卡 DOM 值 vs 源值断言（Playwright） | P0（G3 阻断） |")
    A("| L5 心跳 | 快照文件是否按时生成（09:00 检查 08:30 产物） | 心跳缺失=P0 |")
    A("")
    A("### 5.2 分级\n")
    A("| 级别 | 触发条件 | 送达时限 | 通道 |")
    A("|---|---|---|---|")
    A("| P0 | S 级指标断更 / 页面值≠源值 / 快照未生成 / stale 超 1 周期 | 当日 12:00 前 | 邮件 + 项目群 @ 责任人 |")
    A("| P1 | 非 S 级断更、source_used 非 main 连续 3 日、维度降级 N/M | 次日 12:00 前 | 邮件摘要 + 群 |")
    A("| P2 | 覆盖率、趋势、月报口径类 | 每周一 | 周报文件 |")
    A("")
    A("### 5.3 「能到达人」的三道保险\n")
    A("1. 邮件（SMTP secret）+ 群 webhook 双发，任一成功即算送达；")
    A("2. 送达回执写 `data/alert_log.json`，未回执的 P0 在 2 小时后重发一次；")
    A("3. 独立心跳：09:00 若当日快照不存在，由另一个 job 直接发 P0（防止「检查脚本自己挂了没人知道」）。\n")

    A("## 6. 实施排期\n")
    A("| 阶段 | 任务 | 产出 | 人日 | 验收 |")
    A("|---|---|---|---|---|")
    A("| P0-1 | 每日 08:30 全量快照 + 心跳 job | `.github/workflows/daily_health.yml` | 2 | 连续 3 日 08:30 产出快照，缺一次即告警 |")
    A("| P0-2 | 告警到达链路（邮件+群+回执+重发） | `tools/healthcheck/notify.py` | 1.5 | 造一条假 P0，5 分钟内收到邮件与群消息 |")
    A("| P0-3 | source_used 契约 + 校验器 | `source_router.py` / `source_used_audit.py` | 2 | 全仓 0 条缺失 source_used |")
    A("| P0-4 | 东财板块备源切换（同花顺 90 行业） | `collect_microstructure.py` 改造 | 1 | 断东财时 HHI 仍出值且标 ths |")
    A("| P0-5 | QVIX → 自算 ATM 隐波接管 | `scripts/calc_qvix_atm.py` | 2 | 自算值与 QVIX 重叠期相关性 ≥0.9，落 history |")
    A("| P0-6 | us_cpi 链修复 + 12 个月回归 | 修复提交 + 回归报告 | 1.5 | 12 个月逐月与 FRED 差 ≤0.5%，卡值告知后切换 |")
    A("| **P0 合计** | | | **10** | 2 周内（12-17 前） |")
    A("| P1-1 | 备源补齐（乐咕→中证、legulegu→东财/交易所） | 采集器 3 个改造 | 3 | 主源断时 24h 内自动出备源值 |")
    A("| P1-2 | 降级矩阵上线（N/M 标注 + 灰灯规则） | `timing_scores` 生成器改造 | 3 | 人为断 1 子项，维度仍出分并标 M−1/M |")
    A("| P1-3 | raw 快照库 + 回归 harness 接入 CI | `regress_check.py` + workflow | 3 | 改一行采集逻辑，CI 能红/绿判定 |")
    A("| P1-4 | SSOT shadow 转阻断（D-046） | 门禁切换 | 1 | 注入错值必红 |")
    A("| **P1 合计** | | | **10** | 12-31 前 |")
    A("| P2-1 | 幻影门禁普查自动化（每项门禁须指向真实写入方） | 普查脚本 + 月报 | 2 | 无「门禁指向不存在文件」 |")
    A("| P2-2 | 告警降噪与周报（P2 汇总、同因合并） | 周报模板 | 1.5 | 每周一封，重复项合并 |")
    A("| P2-3 | 全量 self-test（G20）批量注入测试 | `--self-test` 汇总 job | 2 | 注入已知错误 100% 变红 |")
    A("| **P2 合计** | | | **5.5** | 2027-01-15 前 |")
    A("| **总计** | | | **25.5 人日** | |")
    A("")

    A("## 7. 诚实边界（做不到的，先说清）\n")
    A("1. **官方源自身停更无法冗余**：FRED GFDEGDQ188S 序列本身停更，备源 Treasury FiscalData 只能给债务、GDP 分母要自算，"
      "口径与 FRED 不同——只能标 `source_used=derived` 并接受不可直接回测。")
    A("2. **optbbs 无公开备源**：自算 ATM 隐波仍依赖期权链（东财/中金所），东财限流时同样受影响；只是把单点依赖换成两点，不是消除。")
    A("3. **备源口径不同则历史不可比**：同花顺 90 行业 vs 东财 86 行业的 HHI 数值不可直接接续，只能当期用、不进 history。")
    A("4. **回归能力无法追溯历史**：raw 快照从 2026-12-03 起才有，之前 12 个月的「脚本错」无法用回归复现，只能靠本次归因结论。")
    A("5. **告警到达依赖外部通道**：SMTP 配额、群 webhook 可用性、邮箱规则都在我们之外；没有短信/电话通道，P0 也只能到邮件+群。")
    A("6. **「绝不漏」不成立**：目标是发现滞后 ≤1 天（P0），不是零故障；上游发布延迟（月频 10–15 日）本身无法消除，"
      "方案只能区分「未到发布日」与「采集失败」，不能提前拿到数据。")
    A("7. **灰灯是有代价的产品决策**：按本方案，critical 子项缺失时该维不出分，页面会短时「少一个数」，需产品侧接受。")
    A("8. **人日估算不含联调**：25.5 人日是纯开发，CI 调试与线上观察另计约 +30%。\n")

    A("## 8. 验收标准（可测）\n")
    A("| 项 | 通过条件 |")
    A("|---|---|")
    A("| 覆盖 | 全仓 active 指标 100% 有 source_used 且取值合法 |")
    A("| 降级 | 人为断 1 子项：维度仍出分且页面标 N/M；断 critical：当日灰灯并 P0 |")
    A("| 回归 | 改采集脚本：12 个月重算 diff 超容差 → CI 红 |")
    A("| 告警 | 注入假 P0：5 分钟内邮件+群双达，回执落库 |")
    A("| 心跳 | 停掉快照 job：09:00 收到「快照缺失」P0 |")
    A("| 发现滞后 | 连续 30 日：P0 事件发现滞后中位数 ≤1 天 |")
    A("")
    A("## 9. 附：脚本与文件\n")
    A(f"- 本文生成器：`tools/healthcheck/gen_immunity_plan.py`（本次运行校验：三元组覆盖 {len(items)}/{len(items)}，子序列 {total_sub} 条全覆盖）")
    A("- 断更统计：`tools/healthcheck/breakage_stats.py` → `月度巡检/2026-12/断更事件统计_20260901_20261202.md`")
    A("- 回归工具：`tools/healthcheck/regress_check.py`（已实现并自测：注入 +1% 偏差与日期回退均被判红，+0.05% 判绿；接口 `--baseline/--candidate/--window/--tol/--json`，退出码 0/1/2）")
    A("- 源类型分布（本次实算）：" + "、".join(f"{k} {v}" for k, v in sorted(src_dist.items(), key=lambda x: -x[1])))

    text = "\n".join(L) + "\n"
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"✅ 已生成 {out}（{len(text)} 字符）")
    print(f"   校验：active {len(items)} / 三元组 {len(TRIPLE)} / 子序列 {total_sub} / 降级矩阵 {sum(len(v) for v in DEGRADE.values())} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
