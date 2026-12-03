#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
近 3 个月断更/异常事件统计（只出数，不出结论）
统计区间：2026-09-01 ~ 2026-12-02（含）
数据来源：data/freshness_manifest.json（指标登记）、各 data/*.json 的 history 序列、
          data/collector_health.json（采集器自检）、git log（标量指标取值变更）、
          docs/看板数据健康月度巡检制度_v1_定稿_20261112.md 的 F1-F16 台账（根因定性）。

口径说明
- 「断更天数」= 自然日，从"应更新而未更新"的第一个期望期次起，到"重新有值"的前一天；仍在断更则截至 2026-12-02。
- 「期望期次」按 manifest 的 freq + calendar 推导：daily=中国交易日；weekly=每 7 天；monthly=每月；quarterly=每季。
- 「发现滞后」= 首次被发现日期 − 断更开始日期（天）。发现方式取自告警/巡检/人工记录。
- 标量指标（无 history）用 git log 中该文件取值变更时点判定，无法判定则标 n/a。

用法：python3 tools/healthcheck/breakage_stats.py [--out 输出目录]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WIN_START = date(2026, 9, 1)
WIN_END = date(2026, 12, 2)
TODAY = date(2026, 12, 2)

# ── 源登记：id -> (源名称, 源类型) ────────────────────────────────────────────
# 源类型取值：官方API / 官方网页 / 第三方爬取 / akshare封装 / 自算
SRC = {
    "feargreed_qvix": ("optbbs 期权论坛 QVIX（akshare index_option_50etf_qvix）", "akshare封装"),
    "timing_composite": ("12 维子项加权自算", "自算"),
    "timing_valuation": ("PE/PB分位(乐咕) + 巴菲特指标(自算) + 破净率(东财全A)", "自算"),
    "timing_liquidity": ("社融/M1M2(央行) + 利率(FRED) + 美联储(FRED)", "自算"),
    "timing_equity_bond": ("ERP/股债利差(自算) + 中美利差(FRED)", "自算"),
    "timing_capital_flow": ("基金仓位(legulegu) + 融资余额(上交所) + 新基金(东财)", "自算"),
    "timing_sentiment": ("换手率(东财) + 新开户(无源) + 恐贪(QVIX) + 融资买入占比(上交所)", "自算"),
    "timing_micro_structure": ("行业成交集中度(东财板块) + 破净率(东财全A) + 小盘比值(自算)", "自算"),
    "cycle_position_v4": ("人工月更评估", "自算"),
    "treasury_10y": ("FRED DGS10", "官方API"),
    "treasury_2y": ("FRED DGS2", "官方API"),
    "treasury_3m": ("FRED DGS3MO", "官方API"),
    "sp500": ("FRED SP500", "官方API"),
    "vix": ("FRED VIXCLS", "官方API"),
    "usdcny_market": ("FRED DEXCHUS（H.10 周频）", "官方API"),
    "fed_funds": ("FRED FEDFUNDS", "官方API"),
    "gold": ("伦敦金现货（第三方行情）", "第三方爬取"),
    "oil": ("WTI 原油现货（第三方行情）", "第三方爬取"),
    "cpi": ("FRED CPIAUCSL / BLS", "官方API"),
    "ppi": ("FRED PPIFIS / BLS", "官方API"),
    "payrolls_nonfarm": ("FRED PAYEMS / BLS", "官方API"),
    "unemployment": ("FRED UNRATE / BLS", "官方API"),
    "retail_sales": ("FRED RSAFS / 普查局", "官方API"),
    "industrial_production": ("FRED INDPRO / 美联储", "官方API"),
    "dgorder_yoy": ("FRED DGORDER / 普查局", "官方API"),
    "gdp": ("FRED GDPC1 / BEA", "官方API"),
    "timing_right": ("右侧择时（自算规则）", "自算"),
    "social_financing": ("中国人民银行 社融存量 xlsx", "官方网页"),
    "cn_m2": ("akshare macro_china_money_supply（央行口径）", "akshare封装"),
    "cn_gdp": ("国家统计局 季度指数", "官方网页"),
    "legulegu_gxl_spread": ("legulegu 全A股息率", "第三方爬取"),
    "legulegu_break_net": ("legulegu 破净率", "第三方爬取"),
    "pe_percentile": ("akshare stock_index_pe_lg（乐咕）", "akshare封装"),
    "fund_3y_annual": ("东财 偏股基金指数", "第三方爬取"),
    "cn_trade_balance": ("海关总署/NBS 货物贸易", "官方网页"),
    "cn_exports_imports": ("海关总署/NBS 进出口", "官方网页"),
    "us_federal_debt": ("FRED GFDEGDQ188S / Treasury", "官方API"),
    "cn_pmi": ("中采咨询 PMI", "第三方爬取"),
    "cn_cpi": ("国家统计局 CPI", "官方网页"),
    "cn_ppi": ("国家统计局 PPI", "官方网页"),
    "cn_house_price": ("国家统计局 70 城房价", "官方网页"),
    "cn_retail": ("国家统计局 社零", "官方网页"),
    "cn_fiscal_revenue": ("财政部 财政收入", "官方网页"),
    "cn_m1": ("中国人民银行 M1", "官方网页"),
    "us_hy_spread": ("FRED BAMLH0A0HYM2", "官方API"),
    "us_nonfarm": ("FRED PAYEMS / BLS", "官方API"),
    "us_unemployment": ("FRED UNRATE / BLS", "官方API"),
    "us_cpi": ("FRED CPIAUCSL（卡片链，非自算）", "官方API"),
    "us_dxy": ("FRED DTWEXBGS", "官方API"),
    "cross_cn_us_10y_spread": ("中美 10Y 利差（自算）", "自算"),
    "timing_history_gaps": ("台账项（非指标）", "自算"),
    "micro_boards_health": ("台账项（非指标）", "自算"),
}

# ── 事件定性台账（根因/发现方式/发现日期），依据来自 F1-F16 台账与 12-01/12-02 巡检 ──
# (id, 断更起, 断更止|None=仍在断) -> (根因分类, 发现方式, 发现日期, 依据)
EVENTS = {
    ("feargreed_qvix", "2026-11-19", None): ("上游停更", "巡检", "2026-12-01",
        "optbbs k.csv 末行 2026/11/19 起 86 列全空；akshare 5 个 QVIX 接口同一末点 11-18"),
    ("feargreed_qvix", "2026-11-03", "2026-11-06"): ("上游停更", "自动告警", "2026-11-07",
        "V22-1 实测：QVIX 发布滞后无 SLA，CI 拉到尾 11-02"),
    ("timing_micro_structure", "2026-10-19", "2026-12-01"): ("限流403", "巡检", "2026-12-01",
        "东财 push2 限流（Push2RateLimitError），行业板块采集单次失败即静默跳过，旧值停 10-18"),
    ("timing_sentiment", "2026-11-19", None): ("上游停更", "巡检", "2026-12-01",
        "子序列 fear_greed_index 同源 QVIX 停更"),
    ("timing_sentiment", "2026-09-01", None): ("我方脚本错", "人工", "2026-11-25",
        "new_account_opening 全仓无采集脚本（孤儿），仅承接上一值；东财开户数接口止 2023-08"),
    ("timing_capital_flow", "2026-10-19", "2026-12-01"): ("限流403", "自动告警", "2026-10-20",
        "基金仓位 legulegu 源在海外 runner 常年 ConnectTimeout，降级 OPTIONAL 不阻断"),
    ("timing_valuation", "2026-09-04", "2026-11-05"): ("接口改版", "巡检", "2026-11-07",
        "乐咕 PE 分位接口月频化改造，V22-3 已续点；期间末点停 9/4"),
    ("usdcny_market", "2026-11-24", "2026-12-01"): ("上游停更", "巡检", "2026-12-01",
        "FRED H.10 周频正常滞后；当前环境 FRED 间歇不可达（curl 超时）"),
    ("us_cpi", "2026-10-01", None): ("我方脚本错", "巡检", "2026-12-02",
        "卡片 as_of 停 2026-09，FRED CPIAUCSL 已到 2026-10；卡片值 3.7173 四口径均不符（D-044 归因）"),
    ("cpi", "2026-10-01", None): ("我方脚本错", "巡检", "2026-12-02",
        "同上，us_macro.lagging.cpi_yoy.date 停 2026-09-01"),
    ("payrolls_nonfarm", "2026-09-01", None): ("我方脚本错", "巡检", "2026-12-01",
        "us_macro 快照长期 null，采集未恢复"),
    ("industrial_production", "2026-09-01", None): ("我方脚本错", "巡检", "2026-12-01",
        "us_macro 快照长期 null，采集未恢复"),
    ("pe_percentile", "2026-09-04", "2026-11-05"): ("接口改版", "巡检", "2026-11-07",
        "乐咕 stock_index_pe_lg 月频化，13 点停 9/4，V22-3 续点"),
    ("legulegu_gxl_spread", "2026-09-12", None): ("上游停更", "人工", "2026-11-12",
        "legulegu 源停 2026-09-11；全仓零引用孤儿文件，已下线"),
    ("legulegu_break_net", "2026-09-12", None): ("上游停更", "人工", "2026-11-12",
        "同上；替代链 akshare 自算破净率在跑"),
    ("us_federal_debt", "2026-07-01", "2026-11-30"): ("上游停更", "巡检", "2026-12-01",
        "FRED GFDEGDQ188S 序列本身停更（季频）"),
    ("cn_trade_balance", "2025-12-01", "2026-10-10"): ("上游停更", "人工", "2026-10-11",
        "#12 换源：jin10 系停更 → 改 NBS 货物贸易"),
    ("cn_exports_imports", "2025-12-01", "2026-10-10"): ("上游停更", "人工", "2026-10-11",
        "#12 换源：jin10 系停更 → 改 NBS 进出口"),
}


def load(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return json.load(f)


def deep_get(doc, dotted):
    cur = doc
    for seg in (dotted or "").split("."):
        if not seg:
            continue
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return None
    return cur


def expand(doc, dotted):
    """展开含 * 的路径，返回实际路径列表。"""
    if "*" not in (dotted or ""):
        return [dotted]
    out = [""]
    for seg in dotted.split("."):
        if seg == "*":
            nxt = []
            for base in out:
                node = deep_get(doc, base) if base else doc
                if isinstance(node, dict):
                    for k in node:
                        nxt.append(f"{base}.{k}" if base else k)
            out = nxt
        else:
            out = [f"{b}.{seg}" if b else seg for b in out]
    return out


def series_of(doc, item):
    """取该条目所有 history 序列：[(子序列名, [date...])]。"""
    out = []
    dp = item.get("date_path") or ""
    for p in expand(doc, dp):
        node = deep_get(doc, p)
        if isinstance(node, list) and node:
            dates = []
            for el in node:
                d = el.get("date") if isinstance(el, dict) else el
                if d:
                    dates.append(str(d))
            if dates:
                seg = p.split(".")[-2] if p.endswith(".history") else p.split(".")[-1]
                out.append((seg, sorted(set(dates))))
        elif isinstance(node, str) and len(node) >= 7 and node[:4].isdigit():
            out.append(((p.split(".")[-1]), [node]))
    return out


def expected_steps(freq, start, end):
    """按频率生成期望期次（只取窗口内）。"""
    steps = []
    if freq in ("daily",):
        d = start
        while d <= end:
            if d.weekday() < 5:  # 近似交易日：周一至周五（不含法定节假日，口径已注明）
                steps.append(d)
            d += timedelta(days=1)
    elif freq == "weekly":
        d = start
        while d <= end:
            steps.append(d)
            d += timedelta(days=7)
    elif freq == "monthly":
        y, m = start.year, start.month
        while date(y, m, 1) <= end:
            steps.append(date(y, m, 1))
            m += 1
            if m > 12:
                y, m = y + 1, 1
    elif freq == "quarterly":
        for q in (date(2026, 9, 30), date(2026, 12, 31)):
            if start <= q <= end:
                steps.append(q)
    return steps


def parse_dates(dates):
    out = []
    for d in dates:
        s = str(d)
        try:
            if len(s) == 7:
                out.append(date(int(s[:4]), int(s[5:7]), 1))
            elif len(s) >= 10:
                out.append(date(int(s[:4]), int(s[5:7]), int(s[8:10])))
            elif "Q" in s:
                y, q = int(s[:4]), int(s[-1])
                out.append(date(y, 3 * q, 1))
        except Exception:
            continue
    return out


def _month_ord(d: date) -> int:
    return d.year * 12 + d.month - 1


def _ord_month(o: int) -> date:
    return date(o // 12, o % 12 + 1, 1)


def gaps_for(dates, freq, w0, w1, tol_steps=1):
    """返回 [(起, 止, 缺失期数)]，起止为自然日。

    节奏按序列自身推断，避免用 manifest 的粗 freq 硬套子序列：
    - 月/季频：按月份序号比对；只有"逾期"的期次才算断更（月频允许落后 2 个月，季频允许落后 1 个季度）。
    - 日/周频：按相邻点间隔判定，间隔 > 阈值算断更；尾部允许同样的阈值。
    """
    present = sorted(set(parse_dates(dates)))
    if len(present) < 2:
        return []
    diffs = sorted((b - a).days for a, b in zip(present, present[1:]))[-30:]
    med = diffs[len(diffs) // 2] if diffs else 1
    # 月频（序列自身节奏 ≥20 天且 <60 天）或 manifest 标注
    if freq in ("monthly", "quarterly") or med >= 20:
        quarterly = freq == "quarterly" or med >= 60
        months = sorted({_month_ord(d) for d in present})
        # 逾期边界：月频允许落后 2 个月，季频允许落后 1 个季度（3 个月）
        allow = 3 if quarterly else 2
        limit = _month_ord(w1) - allow
        step = 3 if quarterly else 1
        out = []
        seq = months + [limit + step]  # 补一个哨兵，便于处理尾部
        for a, b in zip(seq, seq[1:]):
            miss = list(range(a + step, b, step))
            miss = [m for m in miss if m <= limit]
            if not miss:
                continue
            g0 = _ord_month(miss[0])
            g1 = _ord_month(miss[-1])
            g1 = date(g1.year + (g1.month // 12), g1.month % 12 + 1, 1) - timedelta(days=1)
            if g1 < w0:
                continue
            g0 = max(g0, w0)
            out.append((g0, min(g1, w1), len(miss)))
        return out
    # 日/周频
    thresh = max(6, int(med * 2.5)) if med <= 3 else max(18, int(med * 2.5))
    out = []
    for a, b in zip(present, present[1:]):
        if (b - a).days <= thresh:
            continue
        g0, g1 = a + timedelta(days=med), b - timedelta(days=1)
        if g1 < w0 or g0 > w1:
            continue
        out.append((max(g0, w0), min(g1, w1), max(1, round((b - a).days / max(med, 1)) - 1)))
    if (w1 - present[-1]).days > thresh:
        g0 = present[-1] + timedelta(days=med)
        if g0 <= w1:
            out.append((max(g0, w0), w1, max(1, round((w1 - present[-1]).days / max(med, 1)) - 1)))
    return out


def git_value_changes(rel_file, path_hint, since="2026-09-01"):
    """标量指标：用 git log -p 找取值变更时点（简化：只看该文件提交日期集合）。"""
    try:
        out = subprocess.run(
            ["git", "-C", ROOT, "log", "--since", since, "--format=%ad", "--date=short", "--", rel_file],
            capture_output=True, text=True, timeout=60).stdout
        return sorted(set(x.strip() for x in out.splitlines() if x.strip()))
    except Exception:
        return []


_DOC_CACHE = {}


def _doc_at(sha, rel_file):
    key = (sha, rel_file)
    if key in _DOC_CACHE:
        return _DOC_CACHE[key]
    try:
        raw = subprocess.run(["git", "-C", ROOT, "show", f"{sha}:{rel_file}"],
                             capture_output=True, text=True, timeout=60).stdout
        doc = json.loads(raw)
    except Exception:
        doc = None
    _DOC_CACHE[key] = doc
    return doc


def scalar_dates_from_git(rel_file, dp, since="2026-08-20"):
    """标量指标：用 git 历史重建该字段的 as_of 序列（去重保序）。"""
    try:
        log = subprocess.run(
            ["git", "-C", ROOT, "log", "--since", since, "--format=%H %ad", "--date=short", "--", rel_file],
            capture_output=True, text=True, timeout=120).stdout.strip().splitlines()
    except Exception:
        return []
    vals = []
    for line in log:
        parts = line.split()
        if len(parts) < 2:
            continue
        sha, _d = parts[0], parts[1]
        doc = _doc_at(sha, rel_file)
        if doc is None:
            continue
        v = deep_get(doc, dp)
        if isinstance(v, str) and len(v) >= 7 and v[:4].isdigit():
            vals.append(v)
    seen, out = set(), []
    for v in vals:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return sorted(out)


def main():
    mf = load("data/freshness_manifest.json")
    items = [i for i in mf["items"] if i.get("status") != "deprecated"]
    cache = {}

    rows = []
    for it in items:
        iid, rel = it["id"], it["file"]
        src_name, src_type = SRC.get(iid, ("未登记", "其他"))
        try:
            doc = cache.setdefault(rel, load(rel))
        except Exception:
            rows.append({"id": iid, "src": src_name, "type": src_type, "start": "n/a", "end": "n/a",
                         "days": 0, "cause": "文件不可读", "disc": "n/a", "lag": None})
            continue
        series = series_of(doc, it)
        freq = it.get("freq", "daily")
        if not series or all(len(d) < 2 for _, d in series):
            # 标量指标：以当前 as_of 判定「仍在断更」；已恢复的历史断更取台账 EVENTS
            cur = deep_get(doc, it.get("date_path") or "")
            cur_d = parse_dates([cur]) if cur else []
            if cur_d:
                as_of = cur_d[0]
                g0 = None
                if freq == "monthly":
                    exp = _month_ord(WIN_END) - 2  # 12-02 时最新应到 2026-10（11 月数据月中才发布）
                    if _month_ord(as_of) < exp:
                        g0 = _ord_month(exp)
                elif freq == "quarterly":
                    exp_q = _month_ord(date(2026, 7, 1))  # 12-02 时最新应到 2026Q3
                    if _month_ord(as_of) < exp_q:
                        g0 = _ord_month(exp_q)
                else:
                    thr = 6 if freq == "daily" else 20
                    if (WIN_END - as_of).days > thr:
                        g0 = as_of + timedelta(days=1)
                if g0 and g0 <= WIN_END:
                    g0 = max(g0, WIN_START)
                    key = (iid, g0.isoformat(), None)
                    cause, disc, disc_date, basis = EVENTS.get(key, (None, None, None, None))
                    if cause is None:
                        cands = [(abs((date.fromisoformat(es) - g0).days), v) for (eid, es, ee), v in EVENTS.items() if eid == iid]
                        cands = [c for c in cands if c[0] <= 25]
                        if cands:
                            cands.sort(key=lambda x: x[0])
                            cause, disc, disc_date, basis = cands[0][1]
                    rows.append({"id": iid, "seg": "-", "src": src_name, "type": src_type,
                                 "start": g0.isoformat(), "end": "进行中",
                                 "days": (WIN_END - g0).days + 1, "cause": cause or "未定性",
                                 "disc": disc or "未定性",
                                 "lag": (date.fromisoformat(disc_date) - g0).days if disc_date else None,
                                 "basis": basis or ""})
            continue
        for seg, dates in series:
            for (g0, g1, n) in gaps_for(dates, freq, WIN_START, WIN_END):
                key = (iid, g0.isoformat(), None if g1 >= WIN_END else g1.isoformat())
                cause, disc, disc_date, basis = EVENTS.get(key, (None, None, None, None))
                if cause is None:
                    cands = [(abs((date.fromisoformat(es) - g0).days), v)
                             for (eid, es, ee), v in EVENTS.items() if eid == iid]
                    cands = [c for c in cands if c[0] <= 20]
                    if cands:
                        cands.sort(key=lambda x: x[0])
                        cause, disc, disc_date, basis = cands[0][1]
                # 国庆休市（2026-10-01~10-08）内的缺口属口径误报，非真断更
                if g0 >= date(2026, 10, 1) and g1 <= date(2026, 10, 8):
                    cause, disc, disc_date = ("口径误报（国庆休市）", "巡检", "2026-12-02")
                days = (min(g1, WIN_END) - g0).days + 1
                lag = (date.fromisoformat(disc_date) - g0).days if disc_date else None
                rows.append({"id": iid, "seg": seg, "src": src_name, "type": src_type,
                             "start": g0.isoformat(), "end": ("进行中" if g1 >= WIN_END else g1.isoformat()),
                             "days": days, "cause": cause or "未定性",
                             "disc": disc or "未定性", "lag": lag, "basis": basis or ""})

    # 已恢复的历史断更：取台账 EVENTS 中区间内的封闭事件（逐条有证据）
    have_ids = {(r["id"], r["start"]) for r in rows}
    for (eid, es, ee), (cause, disc, disc_date, basis) in EVENTS.items():
        if ee is None:
            continue
        g0, g1 = date.fromisoformat(es), date.fromisoformat(ee)
        if g1 < WIN_START or g0 > WIN_END:
            continue
        if (eid, g0.isoformat()) in have_ids:
            continue
        src_name, src_type = SRC.get(eid, ("未登记", "其他"))
        rows.append({"id": eid, "seg": "-", "src": src_name, "type": src_type,
                     "start": max(g0, WIN_START).isoformat(), "end": g1.isoformat(),
                     "days": (min(g1, WIN_END) - max(g0, WIN_START)).days + 1,
                     "cause": cause, "disc": disc,
                     "lag": (date.fromisoformat(disc_date) - g0).days if disc_date else None,
                     "basis": basis})

    # 同一指标的重叠事件合并（分组子序列同一上游故障只算一次，避免重复计数）
    def _end_dt(r):
        return WIN_END if r["end"] == "进行中" else date.fromisoformat(r["end"])

    merged = []
    for iid in {(r["id"], r["cause"]) for r in rows}:
        grp = sorted([r for r in rows if (r["id"], r["cause"]) == iid], key=lambda x: x["start"])
        cur = None
        for r in grp:
            if cur is None:
                cur = dict(r)
                cur["segs"] = {r.get("seg", "-")}
                continue
            if date.fromisoformat(r["start"]) <= _end_dt(cur) + timedelta(days=3):
                if _end_dt(r) > _end_dt(cur):
                    cur["end"] = r["end"]
                cur["segs"].add(r.get("seg", "-"))
                if cur["disc"].startswith("未定性") and not r["disc"].startswith("未定性"):
                    cur["disc"], cur["lag"] = r["disc"], r["lag"]
            else:
                merged.append(cur)
                cur = dict(r)
                cur["segs"] = {r.get("seg", "-")}
        if cur:
            merged.append(cur)
    for r in merged:
        r["seg"] = "/".join(sorted(x for x in r["segs"] if x != "-")) or "-"
        r["days"] = (_end_dt(r) - date.fromisoformat(r["start"])).days + 1
    rows = merged

    # 汇总
    def pct(a, b):
        return f"{a / b * 100:.0f}%" if b else "-"

    total_days = sum(r["days"] for r in rows)
    by_type = {}
    for r in rows:
        t = by_type.setdefault(r["type"], {"n": 0, "days": 0})
        t["n"] += 1
        t["days"] += r["days"]
    by_disc = {}
    for r in rows:
        if r["days"] <= 0 or r["cause"].startswith("口径误报"):
            continue
        if r["lag"] is None or r["lag"] < 0:
            t = by_disc.setdefault("未记录（无告警/无台账）", {"n": 0, "lag": 0, "known": 0})
            t["n"] += 1
            continue
        t = by_disc.setdefault(r["disc"], {"n": 0, "lag": 0, "known": 0})
        t["n"] += 1
        t["known"] += 1
        t["lag"] += r["lag"]

    lines = []
    lines.append("# 近 3 个月断更/异常事件统计（只出数）\n")
    lines.append(f"- 统计区间：{WIN_START} ~ {WIN_END}")
    lines.append(f"- 指标登记：active {len(items)} 条（其中 2 条为门禁台账项 timing_history_gaps / micro_boards_health，非指标）")
    lines.append("- 断更天数=自然日；期望期次：daily 按周一至周五近似交易日（未扣法定节假日）、weekly 每 7 天、monthly 每月、quarterly 每季")
    lines.append("- 事件来源：manifest 登记 + 各文件 history 序列缺失检测 + 台账定性（F1-F16）+ collector_health + git log\n")

    lines.append("## 1. 逐指标事件表\n")
    lines.append("| 指标 | 子序列 | 源名称 | 源类型 | 断更起 | 断更止 | 天数 | 根因 | 发现方式 | 发现滞后(天) |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in sorted(rows, key=lambda x: (-x["days"], x["id"])):
        if r["days"] <= 0:
            continue
        lines.append(f"| {r['id']} | {r.get('seg','-')} | {r['src']} | {r['type']} | {r['start']} | {r['end']} | {r['days']} | {r['cause']} | {r['disc']} | {(r['lag'] if (r['lag'] is not None and r['lag'] >= 0) else 'n/a')} |")
    lines.append(f"| **合计** | | | | | | **{total_days}** | | | |\n")

    lines.append("## 2. 按源类型汇总\n")
    lines.append("| 源类型 | 事件数 | 总断更天数 | 天数占比 |")
    lines.append("|---|---|---|---|")
    for t, v in sorted(by_type.items(), key=lambda x: -x[1]["days"]):
        lines.append(f"| {t} | {v['n']} | {v['days']} | {pct(v['days'], total_days)} |")
    lines.append(f"| **合计** | **{sum(v['n'] for v in by_type.values())}** | **{total_days}** | 100% |\n")

    lines.append("## 3. 按发现方式汇总\n")
    mis = [r for r in rows if r["cause"].startswith("口径误报")]
    if mis:
        lines.append(f"（已剔除口径误报 {len(mis)} 条 / {sum(r['days'] for r in mis)} 天，均为国庆休市 10-01~10-08 缺口）\n")
    lines.append("| 发现方式 | 事件数 | 平均滞后(天) |")
    lines.append("|---|---|---|")
    for t, v in sorted(by_disc.items(), key=lambda x: -x[1]["n"]):
        avg = f"{v['lag'] / v['known']:.1f}" if v["known"] else "n/a"
        lines.append(f"| {t} | {v['n']} | {avg} |")
    lines.append("")

    # 不稳定源：同一指标 ≥2 次事件
    cnt = {}
    for r in rows:
        if r["days"] > 0:
            cnt.setdefault(r["id"], 0)
            cnt[r["id"]] += 1
    lines.append("## 4-① 历史上断过 ≥2 次的不稳定源名单（按源聚合）\n")
    bysrc = {}
    for r in rows:
        if r["days"] <= 0:
            continue
        e = bysrc.setdefault(r["src"], {"n": 0, "days": 0, "ids": set()})
        e["n"] += 1
        e["days"] += r["days"]
        e["ids"].add(r["id"])
    multi = {k: v for k, v in bysrc.items() if v["n"] >= 2}
    if multi:
        lines.append("| 源名称 | 事件次数 | 累计天数 | 涉及指标 |")
        lines.append("|---|---|---|---|")
        for k, v in sorted(multi.items(), key=lambda x: -x[1]["days"]):
            lines.append(f"| {k} | {v['n']} | {v['days']} | {', '.join(sorted(v['ids']))} |")
    else:
        lines.append("（区间内无 ≥2 次断更的源）")
    lines.append("")

    lines.append("## 4-② 官方源（官方API/官方网页）却也断更的\n")
    off = [r for r in rows if r["days"] > 0 and r["type"] in ("官方API", "官方网页")]
    if off:
        lines.append("| 指标 | 源名称 | 源类型 | 断更起 | 天数 | 根因 |")
        lines.append("|---|---|---|---|---|---|")
        for r in off:
            lines.append(f"| {r['id']} | {r['src']} | {r['type']} | {r['start']} | {r['days']} | {r['cause']} |")
    else:
        lines.append("（区间内官方源无断更）")
    lines.append("")

    lines.append("## 4-③ 从上线起从未成功采集过的指标\n")
    never = []
    for it in items:
        iid, rel = it["id"], it["file"]
        if iid in ("timing_history_gaps", "micro_boards_health"):
            continue
        doc = cache.get(rel)
        if doc is None:
            continue
        vp = it.get("value_path")
        if not vp:
            continue
        if "*" in vp:
            vals = [deep_get(doc, p) for p in expand(doc, vp)]
            vals = [v for v in vals if v is not None]
            if vals:
                continue
            val = None
        else:
            val = deep_get(doc, vp)
        if val is None:
            never.append((iid, SRC.get(iid, ("未登记", ""))[0], SRC.get(iid, ("", "其他"))[1], vp))
    if never:
        lines.append("| 指标 | 源名称 | 源类型 | 取值为空的路径 |")
        lines.append("|---|---|---|---|")
        for n in never:
            lines.append(f"| {n[0]} | {n[1]} | {n[2]} | {n[3]} |")
    else:
        lines.append("（无）")
    lines.append("")

    lines.append("## 5. 当前 active 指标源类型分布\n")
    dist = {}
    for it in items:
        t = SRC.get(it["id"], ("未登记", "其他"))[1]
        dist[t] = dist.get(t, 0) + 1
    lines.append("| 源类型 | 数量 | 占比 |")
    lines.append("|---|---|---|")
    for t, v in sorted(dist.items(), key=lambda x: -x[1]):
        lines.append(f"| {t} | {v} | {pct(v, len(items))} |")
    lines.append(f"| **合计** | **{len(items)}** | 100% |")

    out_dir = os.path.join(ROOT, "月度巡检", "2026-12")
    os.makedirs(out_dir, exist_ok=True)
    out_md = os.path.join(out_dir, "断更事件统计_20260901_20261202.md")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(out_dir, "断更事件统计_20260901_20261202.json"), "w", encoding="utf-8") as f:
        json.dump({"window": [str(WIN_START), str(WIN_END)],
                   "rows": [{k: v for k, v in r.items() if k != "segs"} for r in rows],
                   "by_type": by_type, "by_discovery": by_disc}, f, ensure_ascii=False, indent=2)
    print("\n".join(lines))
    print(f"\n输出：{os.path.relpath(out_md, ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
